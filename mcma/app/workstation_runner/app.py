"""mcma.app.workstation_runner.app -- composition root. Builds real
backends (DPAPI, httpx, Tkinter, and -- Phase 1B-B -- the reviewed
mcma.portal.workstation_sessions functions), acquires the single-instance
mutex, and runs the GUI. The only place in this package that constructs
DpapiCurrentUserBackend / RegistryHttpClient / RunnerApp / BrowserSessionWorker
together, and the ONLY lightweight-layer module allowed to import
mcma.portal (see tests/app/workstation_runner/test_import_isolation.py's
"full" check, and pyproject.toml's allow_indirect_imports=true note)."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from mcma.app.workstation_runner.browser_gate import BrowserOperationGate
from mcma.app.workstation_runner.browser_worker import BrowserSessionWorker
from mcma.app.workstation_runner.config import ConfigError, RunnerConfig, build_config
from mcma.app.workstation_runner.client_certificate import load_workstation_client_certificate
from mcma.app.workstation_runner.controller import RunnerController
from mcma.app.workstation_runner.dry_run_executor import run_dry_run_check
from mcma.app.workstation_runner.execute_executor import run_execute_check
from mcma.app.workstation_runner.execution_permit import ExecutionPermit
from mcma.app.workstation_runner.gui import RunnerApp
from mcma.app.workstation_runner.heartbeat import HeartbeatLifecycle
from mcma.app.workstation_runner.http_client import RegistryHttpClient
from mcma.app.workstation_runner.identity import IdentityStore, default_identity_path, select_production_crypto_backend
from mcma.app.workstation_runner.job_worker import JobPollingLifecycle
from mcma.app.workstation_runner.logging_setup import configure_logging, log_event
from mcma.app.workstation_runner.notification_login import perform_notification_login
from mcma.app.workstation_runner.notification_onboarding import NotificationOnboardingLifecycle
from mcma.app.workstation_runner.session_store import (
    WorkstationSessionStore, default_sessions_dir,
    select_production_crypto_backend as select_session_crypto_backend,
)
from mcma.app.workstation_runner.sessions import VerificationScheduler, WorkstationSessionManager
from mcma.app.workstation_runner.takeover import HumanTakeoverGate, run_with_takeover
from mcma.core.mutex import MutexAcquisitionError, create_single_instance_mutex
from mcma.core.client_certificate import ClientCertificateError
from mcma.app.workstation_runner.protocol import EXECUTION_PROFILE_MODE_NORMAL_GOLDEN_CANARY
from mcma.planning.canary import mode_normal_canary_refusal
from mcma.planning.registry import default_registry
from mcma.portal.browser import client_certificate_scope
from mcma.portal.capabilities import SearchIdentifiers
from mcma.portal.identity import ExpectedIdentity as PortalExpectedIdentity
from mcma.portal.pilot_contracts import DEFAULT_PILOT_HOST, pilot_allowed_host
from mcma.portal.pilot_contracts import write_contracts as pilot_write_contracts
from mcma.portal.sinauto_contracts import DEFAULT_SINAUTO_HOST, identity_read_contracts
from mcma.portal.mode_normal_canary import run_mode_normal_golden_canary
from mcma.portal.workstation_execute import run_workstation_execute_write
from mcma.portal.workstation_sessions import (
    perform_dry_run_identity_check, perform_manual_login, verify_saved_session,
)
from mcma.portal.writer import PortalRowIntent, WriterPlanData, require_mcma_writer_account

_MUTEX_BASE_NAME = "MCMA_WorkstationRunner"

_SINGLE_INSTANCE_MESSAGE = "Une autre instance du poste agent MCMA est déjà en cours d'exécution."
_FATAL_STARTUP_MESSAGE = "Le poste agent MCMA n'a pas pu démarrer."
_APP_TITLE = "MCMA — Poste agent"

_SAFE_MUTEX_NAME_RE = re.compile(r"[^A-Za-z0-9_-]")
_SID_FALLBACK_NAME = "sid_unavailable"

_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1  # TOKEN_INFORMATION_CLASS.TokenUser


def _current_windows_user_sid() -> str | None:
    """Real Win32 SID query via ctypes -- no pywin32 dependency, matching
    mcma.core.mutex's own pattern. Returns the authenticated user's SID
    (e.g. "S-1-5-21-...") for the CURRENT process's own security token, or
    None off Windows or if the query fails for any reason. Deliberately
    NOT the USERNAME/USER environment variables: any process can set those
    to an arbitrary string, which could either force a spurious
    "already running" refusal against a different account or collide two
    different accounts onto the same mutex name. A SID is queried directly
    from the OS and survives an account rename (a display username does
    not)."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]

    token_handle = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token_handle)):
        return None
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token_handle, _TOKEN_USER, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            return None
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token_handle, _TOKEN_USER, buffer, needed, ctypes.byref(needed)):
            return None
        # TOKEN_USER's first (and only) field is a SID_AND_ATTRIBUTES whose
        # first field is a PSID -- a plain pointer at the start of the buffer.
        sid_ptr = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
        if not sid_ptr:
            return None
        string_sid = ctypes.c_wchar_p()
        if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(string_sid)):
            return None
        try:
            return ctypes.wstring_at(string_sid)
        finally:
            kernel32.LocalFree(string_sid)
    except OSError:
        return None
    finally:
        kernel32.CloseHandle(token_handle)


def single_instance_mutex_name(*, _sid_query: Callable[[], str | None] = _current_windows_user_sid) -> str:
    """Per-Windows-user, not machine-wide: mcma.core.mutex's
    WindowsSingleInstanceMutex uses a `Global\\` namespace, which spans
    every session on the machine (including other users via Fast User
    Switching or Remote Desktop). The spec requires "one poste agent per
    Windows user", so the user's own SID -- never USERNAME/USER, see
    _current_windows_user_sid -- is folded into the mutex name itself; the
    reused mutex primitive is not changed, only parameterized. If the SID
    query itself fails, this fails closed to a fixed, shared name (the
    single-instance guarantee still applies, just without per-user
    distinction, exactly as it did before this fix existed) rather than a
    randomized name that would silently disable it."""
    sid = _sid_query() or _SID_FALLBACK_NAME
    return f"{_MUTEX_BASE_NAME}_{_SAFE_MUTEX_NAME_RE.sub('_', sid)}"


_MB_OK = 0x00000000
_MB_ICONERROR = 0x00000010
_MB_SETFOREGROUND = 0x00010000


def _native_message_box(title: str, message: str, *, _user32=None) -> bool:
    """Last-resort Windows-native fallback (ctypes user32.MessageBoxW, no
    pywin32) for when Tk itself cannot even be constructed (e.g. a broken
    or missing Tcl install) -- covers exactly the gap a Tk-only fallback
    chain leaves under pythonw with no working Tk. Off Windows, or on any
    failure, returns False and never raises; `_user32` is an injectable
    seam for tests (never a real modal dialog in automated tests)."""
    if sys.platform != "win32":
        return False
    try:
        if _user32 is None:
            import ctypes

            _user32 = ctypes.windll.user32
        result = _user32.MessageBoxW(None, message, title, _MB_OK | _MB_ICONERROR | _MB_SETFOREGROUND)
        return bool(result)
    except Exception:
        return False


def _print_safely(message: str) -> None:
    """print() is a silent no-op (or can raise, depending on interpreter
    state) under pythonw, where sys.stdout is None -- never call it
    blindly. Only ever prints the fixed message it is given; never raises."""
    try:
        if sys.stdout is None:
            return
        print(message)
    except Exception:
        pass


def _show_message_box(
    title: str, message: str, *, tk_module=None, messagebox_module=None, _native_message_box_fn=_native_message_box,
) -> None:
    """Shows a message with no console required (works under pythonw,
    unlike print()). `tk_module`/`messagebox_module` are injectable seams
    for tests -- they default to the real tkinter modules, imported lazily
    so this module stays importable without a display until this function
    actually runs.

    Fallback chain, each step never raising and never showing anything but
    the fixed `title`/`message` given (never a secret, never raw exception
    text):
      1. Tk's messagebox (the normal path).
      2. A native Win32 MessageBoxW via ctypes, Windows only -- covers a
         broken/missing Tcl install where Tk cannot even be constructed.
      3. print(), but ONLY if sys.stdout is a real, writable stream (never
         under pythonw, where it is None), and only as the last resort.
      4. Return safely with no visible effect if every fallback failed."""
    try:
        if tk_module is None or messagebox_module is None:
            import tkinter as _tk
            from tkinter import messagebox as _messagebox

            tk_module = tk_module or _tk
            messagebox_module = messagebox_module or _messagebox
        root = tk_module.Tk()
        root.withdraw()
        try:
            messagebox_module.showerror(title, message)
        finally:
            root.destroy()
        return
    except Exception:
        pass
    if _native_message_box_fn(title, message):
        return
    _print_safely(message)


def _local_app_data_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise RuntimeError("LOCALAPPDATA is not set")
    return Path(local_app_data) / "MCMA Runner"


def _config_path() -> Path:
    return _local_app_data_dir() / "config.json"


def build_default_config_from_env() -> RunnerConfig | None:
    """Non-secret pairing-form defaults (server origin, CA cert path,
    workstation label) saved on first successful pairing, so a restart does
    not require retyping them -- and, critically, so
    IdentityStore.load(expected_server_origin=...) is given the SAME origin
    the identity was saved under; without this, a restart would always see
    an origin mismatch and treat a perfectly valid saved identity as
    unusable. Never contains a secret or pairing code."""
    path = _config_path()
    if not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return build_config(
            server_origin=obj.get("server_origin"),
            ca_cert_path=obj.get("ca_cert_path"),
            workstation_label=obj.get("workstation_label"),
        )
    except (ConfigError, ValueError, OSError):
        return None


def save_config_defaults(config: RunnerConfig) -> None:
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "server_origin": config.server_origin,
        "ca_cert_path": str(config.ca_cert_path) if config.ca_cert_path else None,
        "workstation_label": config.workstation_label,
    }
    tmp = path.parent / f".{path.name}.tmp"
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)


def run(config: RunnerConfig | None = None) -> int:
    mutex = create_single_instance_mutex(single_instance_mutex_name())
    try:
        mutex.acquire()
    except MutexAcquisitionError:
        _show_message_box(_APP_TITLE, _SINGLE_INSTANCE_MESSAGE)
        return 1

    try:
        try:
            return _run_with_mutex_held(config)
        except Exception:
            # Startup must fail closed and be VISIBLE: under pythonw a
            # raised exception has no console to print to and the process
            # just silently disappears. Never include the exception's text
            # (it could quote a path, a config value, or worse).
            _show_message_box(_APP_TITLE, _FATAL_STARTUP_MESSAGE)
            return 1
    finally:
        mutex.release()


def _with_client_certificate(operation, certificate):
    """Bind local TLS material only around this operation, never globally."""
    if certificate is None:
        return operation

    async def bound(*args, **kwargs):
        with client_certificate_scope(certificate):
            return await operation(*args, **kwargs)

    return bound


def _run_with_mutex_held(config: RunnerConfig | None) -> int:
    logger = configure_logging(_local_app_data_dir() / "logs")
    log_event(logger, "startup")

    try:
        certificate = load_workstation_client_certificate()
    except ClientCertificateError:
        log_event(logger, "sinauto_client_certificate_unavailable")
        _show_message_box(
            _APP_TITLE,
            "Le certificat client SinAuto est invalide, expiré ou inaccessible. "
            "Réinstallez-le avec la commande de configuration du poste.",
        )
        return 1
    if certificate is not None:
        log_event(logger, "sinauto_client_certificate_loaded", expires=certificate.not_after.date().isoformat())

    resolved_config = config or build_default_config_from_env() or RunnerConfig(
        server_origin="", ca_cert_path=None, workstation_label="",
    )
    identity_store = IdentityStore(default_identity_path(), select_production_crypto_backend())

    # Phase 1B-B: the workstation portal-session stack. session_store is a
    # SEPARATE encrypted file per MCMA account under its own subdirectory
    # (never the runner identity file, never the server's notification
    # vault -- see session_store.py's own docstring). perform_manual_login/
    # verify_saved_session are the reviewed mcma.portal functions, used
    # completely unchanged; this composition root injects them into the
    # browser worker as plain callables and never calls Playwright itself.
    session_store = WorkstationSessionStore(default_sessions_dir(), select_session_crypto_backend())
    session_manager = WorkstationSessionManager(has_saved_session=session_store.has_saved_session)
    verification_scheduler = VerificationScheduler()

    def client_factory(config: RunnerConfig) -> RegistryHttpClient:
        return RegistryHttpClient(config.server_origin, ca_cert_path=config.ca_cert_path)

    # Phase 1C-B: the DRY_RUN executor's injected read-only portal
    # operation. Converts the lightweight executor's planning-layer
    # ExpectedIdentity + matricule into the portal-layer types
    # perform_dry_run_identity_check requires -- exactly mirroring
    # mcma.execution.runner's own _to_portal_expected_identity/
    # _search_identifiers_for conversion, performed here instead because
    # this composition root, not the lightweight executor, is the one
    # module in this package allowed to import mcma.portal.
    #
    # Release-blocker correction: PRODUCTION contracts, from
    # mcma.portal.sinauto_contracts.identity_read_contracts -- never
    # mcma.portal.pilot_contracts (permanently mock-only). Only the fixed
    # search-page/search-request routes are named here; the two per-
    # mission routes a real dossier resolves to are constructed and
    # authorized at runtime, per search, by the SinAuto reader (see
    # perform_dry_run_identity_check's own docstring and
    # mcma.portal.sinauto_mission_read) -- no wildcard route, no regex
    # allowlist, and no client/dossier value is ever used directly as a URL.
    _read_contracts = identity_read_contracts(DEFAULT_SINAUTO_HOST)

    async def _check_identity_read_only(account_id, storage_state, expected_identity, matricule):
        portal_identity = PortalExpectedIdentity(
            registration=expected_identity.registration,
            insurer_reference=expected_identity.insurer_reference,
            id_sinistre=expected_identity.id_sinistre,
            mission_reference=expected_identity.mission_reference,
            claim_reference=expected_identity.claim_reference,
        )
        # The reader derives its own search input (the plate's serial
        # number) from the plan identity; `matricule` is not needed here.
        return await perform_dry_run_identity_check(
            account_id, storage_state, portal_identity, _read_contracts,
        )

    _workflow_registry = default_registry()

    async def _run_dry_run_check(claimed_job, plan_hash: str) -> str:
        return await run_dry_run_check(
            claimed_job, expected_plan_hash=plan_hash, session_store=session_store,
            workflow_registry=_workflow_registry, check_identity_read_only=_check_identity_read_only,
        )

    # Phase 1C-C Pass 2A: the EXECUTE write callable now wires the
    # reviewed, structurally-complete visible-browser path
    # (mcma.portal.workstation_execute.run_workstation_execute_write)
    # behind the SAME PerformExecuteWrite shape the Pass 1 placeholder
    # used -- never by weakening what was there before.
    #
    # Both production EXECUTE gates stay False regardless (mcma.app.
    # runners.dispatch.EXECUTE_DISPATCH_ENABLED and mcma.app.
    # central_server's execute_creation_available), so claim_job() still
    # never hands this worker an EXECUTE envelope in production -- this
    # closure exists so the pipeline is structurally complete, not so it
    # is reachable.
    #
    # Route contracts (requirement G): the pilot/loopback write contracts
    # ONLY, at an explicit loopback host -- exactly like mcma.execution.
    # runner's own _open_writer_for_execute, which has used
    # pilot_write_contracts(cfg.allowed_host) for the identical reason
    # since before this pass: mcma.portal.sinauto_contracts deliberately
    # has no write_contracts() at all (no reviewed production row-op
    # contract exists pending G5), so there is no "production write
    # contracts" value to wire here even if this composition root wanted
    # to. Pointing EXECUTE's write contracts at the real production host
    # would also be refused unconditionally by writer.py's own
    # _require_loopback_host, called inside open_verified_writer before
    # any browser context exists -- the live writer construction gate
    # stays refusing in production regardless of this wiring.
    _execute_allowed_host = pilot_allowed_host(DEFAULT_PILOT_HOST)
    _execute_write_contracts = pilot_write_contracts(_execute_allowed_host)

    def _writer_account_for(account_id: str):
        # execute_executor.run_execute_check has already refused any
        # account outside the two fixed MCMA runner accounts before this
        # closure can ever be reached (_MCMA_RUNNER_ACCOUNT_IDS) -- both
        # are, by construction, the same fixed MCMA/active roster
        # mcma.portal.workstation_sessions.WORKSTATION_ENTITY already
        # hardcodes for this package; there is no accounts table on the
        # workstation to query (mcma.persistence is off-limits here).
        return require_mcma_writer_account(account_id, entity="MCMA", active=True)

    async def _perform_execute_write(
        account_id: str, storage_state: dict, plan, permit, on_ready_for_review, on_phase,
    ) -> str:
        # Same conversion mcma.execution.runner's own
        # _to_portal_expected_identity/_writer_plan_from/
        # _search_identifiers_for perform -- duplicated here rather than
        # imported, exactly like _check_identity_read_only above, because
        # mcma.execution (and everything it pulls in) is off-limits to
        # this package (test_import_isolation.py's _FULL_FORBIDDEN list
        # forbids it even for this, the one module allowed to import
        # mcma.portal).
        expected = plan.expected_identity
        expected_identity = PortalExpectedIdentity(
            registration=expected.registration,
            insurer_reference=expected.insurer_reference,
            id_sinistre=expected.id_sinistre,
            mission_reference=expected.mission_reference,
            claim_reference=expected.claim_reference,
        )
        identifiers = SearchIdentifiers(matricule=expected.registration.raw)
        writer_plan = WriterPlanData(
            repair_workflow=plan.repair_workflow,
            row_intents=tuple(
                PortalRowIntent(rubrique_id=step.rubrique_id, ht=step.ht, tva=step.tva, vetuste=step.vetuste)
                for step in plan.steps
            ),
            form_field_intents=tuple(plan.form_field_intents),
        )
        return await run_workstation_execute_write(
            storage_state,
            expected_identity=expected_identity,
            writer_plan=writer_plan,
            identifiers=identifiers,
            contracts=_execute_write_contracts,
            allowed_host=_execute_allowed_host,
            writer_account=_writer_account_for(account_id),
            permit=permit,
            on_ready_for_review=on_ready_for_review,
            on_phase=on_phase,
        )

    # Supervised Mode Normal golden canary. Reached ONLY when the central
    # server -- whose own opt-in (Settings.mode_normal_golden_canary_enabled)
    # is the sole switch -- dispatched an envelope carrying the canary
    # profile. This runner has no setting of its own that could enable it.
    # The canary adapter is a SEPARATE path (mcma.portal.mode_normal_canary):
    # _perform_execute_write above, and the generic writer's loopback/mock
    # protections, are untouched.
    _canary_logger = logging.getLogger("mcma.runner.canary")
    # The runner log records every takeover transition (fixed event names).
    takeover_gate = HumanTakeoverGate(on_log=lambda event: log_event(_canary_logger, event))

    def _canary_evidence_dir() -> Path:
        return default_sessions_dir().parent / "canary_evidence"

    def _record_canary_evidence(evidence: dict) -> None:
        # Safe metadata only (see mcma.portal.canary_network): methods,
        # normalized paths, resource types, decisions, timings, statuses,
        # body field NAMES. Never values, cookies or claimant data.
        try:
            directory = _canary_evidence_dir()
            directory.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            (directory / f"canary-{stamp}.json").write_text(
                json.dumps(evidence, indent=2, sort_keys=True), encoding="utf-8",
            )
        except Exception:
            pass
        log_event(
            _canary_logger, "canary_finished", outcome=evidence.get("outcome"),
            reason=evidence.get("reason"), rows_written=evidence.get("rows_written"),
            records=len(evidence.get("records") or ()), takeover=evidence.get("takeover"),
        )

    async def _perform_canary_write(
        account_id: str, storage_state: dict, plan, permit, on_ready_for_review, on_phase,
    ) -> str:
        # Runner-side re-check of the plan-level rule the server already
        # applied at creation and at start -- never trusted, re-derived.
        refusal = mode_normal_canary_refusal(plan)
        if refusal is not None:
            _record_canary_evidence(
                {"outcome": "WRITE_ABORTED", "reason": f"PRECONDITION_{refusal}", "rows_written": 0, "records": []}
            )
            return "WRITE_ABORTED"
        expected = plan.expected_identity
        expected_identity = PortalExpectedIdentity(
            registration=expected.registration,
            insurer_reference=expected.insurer_reference,
            id_sinistre=expected.id_sinistre,
            mission_reference=expected.mission_reference,
            claim_reference=expected.claim_reference,
        )
        writer_plan = WriterPlanData(
            repair_workflow=plan.repair_workflow,
            row_intents=tuple(
                PortalRowIntent(rubrique_id=step.rubrique_id, ht=step.ht, tva=step.tva, vetuste=step.vetuste)
                for step in plan.steps
            ),
            form_field_intents=tuple(plan.form_field_intents),
        )

        async def _canary(ready, takeover) -> str:
            return await run_mode_normal_golden_canary(
                storage_state,
                expected_identity=expected_identity,
                writer_plan=writer_plan,
                writer_account=_writer_account_for(account_id),
                permit=permit,
                on_ready_for_review=ready,
                on_phase=on_phase,
                on_evidence=_record_canary_evidence,
                takeover=takeover,
            )

        # "Prendre la main": armed only once on_ready_for_review has
        # returned, i.e. once central confirmed READY_FOR_HUMAN_REVIEW.
        return await run_with_takeover(takeover_gate, _canary, on_ready_for_review)

    def _select_execute_write(claimed_job):
        profile = getattr(claimed_job, "execution_profile", None)
        if profile is None:
            return _perform_execute_write
        if profile == EXECUTION_PROFILE_MODE_NORMAL_GOLDEN_CANARY:
            return _perform_canary_write
        raise ValueError("unknown execution profile")  # executor -> INTERNAL_EXECUTION_ERROR

    async def _run_execute_check(claimed_job, plan_hash: str, permit: ExecutionPermit, on_ready_for_review, on_phase) -> str:
        return await run_execute_check(
            claimed_job, expected_plan_hash=plan_hash, session_store=session_store,
            workflow_registry=_workflow_registry, perform_execute_write=_select_execute_write(claimed_job),
            permit=permit, on_ready_for_review=on_ready_for_review, on_phase=on_phase,
        )

    gui_app = RunnerApp()
    takeover_gate.bind(gui_app._enqueue_takeover)
    gui_app.bind_takeover(takeover_gate)
    if resolved_config.server_origin:
        gui_app.prefill_form(resolved_config)

    def on_worker_update() -> None:
        controller._handle_worker_update()

    # ONE runner-wide gate: the saved-session worker, the job worker and
    # notification onboarding each hold it while they own a browser, so
    # two windows can never compete. See browser_gate.py.
    browser_gate = BrowserOperationGate()

    browser_worker = BrowserSessionWorker(
        session_manager=session_manager, session_store=session_store,
        perform_manual_login=_with_client_certificate(perform_manual_login, certificate),
        verify_saved_session=_with_client_certificate(verify_saved_session, certificate),
        on_update=on_worker_update, gate=browser_gate,
    )

    def lifecycle_factory(client):
        return HeartbeatLifecycle(
            client, controller._handle_lifecycle_event,
            sessions_provider=controller._current_sessions,
            on_allowed_accounts=controller._handle_allowed_accounts,
        )

    def job_lifecycle_factory(client):
        return JobPollingLifecycle(
            client, _with_client_certificate(_run_dry_run_check, certificate),
            run_execute_check=_with_client_certificate(_run_execute_check, certificate),
            is_ready=controller._job_worker_is_ready, on_event=controller._handle_job_event,
            gate=browser_gate,
        )

    def onboarding_lifecycle_factory(client):
        # Central notification-session onboarding: the visible login is
        # perform_notification_login (mcma.portal, composition root only);
        # the captured state is uploaded once and discarded -- it never
        # reaches session_store, which is not even a parameter here.
        return NotificationOnboardingLifecycle(
            client, _with_client_certificate(perform_notification_login, certificate),
            gate=browser_gate, is_ready=controller._onboarding_is_ready,
            on_event=controller._handle_onboarding_event,
        )

    controller = RunnerController(
        resolved_config, identity_store, client_factory, lifecycle_factory, gui_app._enqueue_status,
        on_config_saved=save_config_defaults, on_log=lambda event: log_event(logger, event),
        session_manager=session_manager, session_store=session_store, browser_worker=browser_worker,
        verification_scheduler=verification_scheduler, on_accounts_changed=gui_app._enqueue_accounts,
        job_lifecycle_factory=job_lifecycle_factory, on_job_status=gui_app._enqueue_job_status,
        onboarding_lifecycle_factory=onboarding_lifecycle_factory, gate=browser_gate,
    )
    gui_app.bind_controller(controller)
    gui_app.run()
    log_event(logger, "shutdown")
    return 0


if __name__ == "__main__":  # pragma: no cover -- exercised via __main__.py
    sys.exit(run())
