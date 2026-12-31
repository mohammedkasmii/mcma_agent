"""
mcma.portal.mode_normal_canary -- the supervised Mode Normal golden canary
(docs/implementation/execution/MODE_NORMAL_GOLDEN_CANARY.md).

A SEPARATE production adapter. The generic VerifiedMissionWriter
(mcma.portal.writer) keeps every one of its loopback/mock protections
untouched -- _require_loopback_host, http-only URLs, frozen route
contracts -- and remains the path every other EXECUTE uses. This module
is reachable only when the central server's opt-in
(Settings.mode_normal_golden_canary_enabled) has dispatched an EXECUTE
envelope carrying the MODE_NORMAL_GOLDEN_CANARY execution profile.

What it reuses, unchanged:
  - mission lookup & identity: the workstation DRY_RUN reader's
    (mcma.portal.sinauto_mission_read): open_verified_mission() -- the
    captured four-field search, exactly one candidate matching the full
    plate and both report references, the two-ID open whose exact 302 is
    verified and never followed, the index page -- then verify_form() on
    the LIVE page once its own script has loaded the mission form. The
    workflow gate (mcma.portal.mission) must also say Mode Normal;
  - DOM mechanics: mcma.portal.mode_normal_live.ModeNormalLiveDriver's
    golden primitives, called in the golden order of add_rubrique_row()
    (#VehRepareI -> Ajouter -> #IdRubrique/#MontantHT/#Taxe with the event
    cascade -> column-7 checkmark), but with EVERY primitive's result
    checked -- the golden composite discards them, which a supervised
    production canary cannot. The checkmark is clicked ONCE (the column
    click; the golden JS click only if no create was sent), never both;
  - native calculation: the golden TRIGGER_CALCULATIONS_JS, after a
    read-only presence probe of the four golden functions.

Row persistence is the captured live flow (mcma.portal.
mode_normal_row_contracts): the repair table must be EMPTY before the
first row; each row's one createRapportDefDet is bound by the network
policy to the verified mission and the planned rubrique and amounts; its
success answer names the new IdRapportDefDet, and the reloaded table must
then hold exactly that row id for that rubrique with the planned amounts,
every earlier row unchanged. Saved rows are reconciled by IdRubrique and
row id, never by a rendered label: the mission's own listeRapportDefDet
read is the only source.

What it never does: click Enregistrer/Valider/Soumettre/Cloturer/GED
(absent by construction, and final endpoints and final-action paths are
denied by the network policy at every moment); edit or delete a saved row;
write #MontantChargeMutuelle/#MontantChargeSocietaire (only read). The
only requests it issues itself are the DRY_RUN reader's exact reads (the
search and listeRapportDefDet for the one authorized mission); the row
requests are the portal's own, fired by its own Ajouter and checkmark
handlers.

Outcomes: READY_FOR_HUMAN_REVIEW only when every planned row reads back
exactly once with exact amounts, every planned header field reads back,
the native calculation ran, the saved rows' totals equal the plan's, and
two independent summary reads both reconcile TVA and TTC with the plan.
IDENTITY_FAILED when the lookup, the identity or the workflow did not
confirm the mission -- before any mutation, by construction. Every other
path is WRITE_ABORTED. After an abort that follows a mutation, the visible
browser is HELD (network fully denied, no further automation) until the
employee closes it or the hold timeout expires, so the state can be
reviewed.

Takeover: only while a READY_FOR_HUMAN_REVIEW window is held, the runner's
"Prendre la main" (TakeoverSignal, armed by the runner only once central
has confirmed READY_FOR_HUMAN_REVIEW) moves the network policy to MANUAL
-- one way -- and the agent stops acting in the window for good: no read,
no click, no evaluation. The page stays as it is; the employee may edit
what SinAuto lets her edit -- header fields, and the mission's rubriques
(add, correct, remove) -- and click Enregistrer herself; Valider,
Soumettre, Cloturer and GED stay blocked. A failed or aborted run never
consults the signal.
"""

from __future__ import annotations

import asyncio
import re
import time
from decimal import Decimal, InvalidOperation
from typing import Awaitable, Callable, Optional, Protocol

from mcma.domain.enums import FormFieldSelector, RepairWorkflow
from mcma.domain.rubriques import MODE_NORMAL_TVA_RATES
from mcma.portal.browser import launch_browser
from mcma.portal.canary_network import (
    CanaryPolicyError,
    ModeNormalCanaryNetworkPolicy,
    RowCreateExpectation,
    install_canary_guard,
)
from mcma.portal.capabilities import LeaseHandle, portal_origin
from mcma.portal.identity import ExpectedIdentity
from mcma.portal.interception import hardened_context_options
from mcma.portal.mission import (
    WorkflowIndeterminate,
    WorkflowMismatch,
    detect_live_workflow,
    require_workflow_agreement,
)
from mcma.portal.mode_normal_row_contracts import ROW_LABEL_KEYS
from mcma.portal.mode_normal_live import (
    ID_RUBRIQUE_SELECTOR,
    MONTANT_HT_SELECTOR,
    TAXE_SELECTOR,
    WAIT_BEFORE_CHECKMARK_MS,
    ModeNormalLiveDriver,
)
from mcma.portal.sinauto_contracts import DEFAULT_SINAUTO_HOST, identity_read_contracts, sinauto_allowed_host
from mcma.portal.sinauto_mission_read import (
    FORM_FIELDS,
    IdentityNotConfirmed,
    SavedRow,
    SinAutoCandidate,
    fetch_saved_rows,
    open_verified_mission,
    read_live_form,
    require_complete_identity,
    verify_form,
)
from mcma.portal.workstation_execute import (
    PHASE_VERIFYING,
    PHASE_WRITING,
    WRITE_OUTCOME_IDENTITY_FAILED,
    WRITE_OUTCOME_READY_FOR_HUMAN_REVIEW,
    WRITE_OUTCOME_WRITE_ABORTED,
)
from mcma.portal.workstation_sessions import WORKSTATION_ACCOUNT_IDS
from mcma.portal.writer import McmaWriterAccountContext, WriterPlanData

CANARY_ACCOUNT_IDS = frozenset(WORKSTATION_ACCOUNT_IDS)  # MCMA Oujda / MCMA Nador only
CANARY_RUBRIQUE_VALUES = frozenset(r.value for r in MODE_NORMAL_TVA_RATES)
ABORT_HOLD_SECONDS = 30 * 60
READBACK_ATTEMPTS = 8
READBACK_INTERVAL_MS = 500
# How long the column click is given to send the row's create before the
# golden JS click is tried instead (never both when the first one worked).
CHECKMARK_SEND_POLLS = 20
CHECKMARK_SEND_POLL_MS = 100
# The mission page loads its form with its own script after the index
# document; the four identity fields are awaited for at most this many
# polls (READBACK_INTERVAL_MS apart) before the identity check runs.
FORM_WAIT_ATTEMPTS = 20

GOLDEN_CALCULATION_FUNCTIONS = (
    "CalculerMontantDommage", "CalculerMntArrete", "CalculerMontantTTC", "CalculerMontantVetuste",
)
PROBE_CALCULATIONS_JS = (
    "(names) => names.filter((n) => typeof window[n] !== 'function')"
)
EDITING_ROW_COUNT_JS = (
    "() => ({ht: document.querySelectorAll('#MontantHT').length, "
    "rub: document.querySelectorAll('#IdRubrique').length})"
)
READ_EDITING_ROW_JS = """() => {
    const v = (sel) => { const el = document.querySelector(sel); return el ? el.value : null; };
    return {rubrique: v('#IdRubrique'), ht: v('#MontantHT'), taxe: v('#Taxe')};
}"""
# The live page's own summary (captured 2026-12-28): after every saved row
# its ChangeTvaRecup() writes the table totals' Taxe to #MontantTVA and their
# MontantTTC to #MontantReparation. (#MontantTTC is only the editing row's
# disabled input; it does not exist once the rows are saved.)
READ_TOTALS_JS = """() => {
    const read = (sel) => { const el = document.querySelector(sel);
        return el ? (el.value !== undefined ? el.value : el.textContent) : null; };
    return {total_tva: read('#MontantTVA'), total_ttc: read('#MontantReparation')};
}"""
# SinAuto's own charge recalculation (captured 2026-12-28). ChangeTvaRecup()
# -- what the page itself runs after every save and when TVA recuperable or
# the franchise changes -- refreshes the summary from the table totals and
# calls CalculerMontantCharge(), which writes #MontantChargeSocietaire and
# #MontantChargeMutuelle from the mission's responsibility share, TVA
# recuperable, vetuste and remise. The agent only calls it and reads both
# results back; it never writes either field.
NATIVE_RECALCULATION_FUNCTIONS = ("ChangeTvaRecup", "CalculerMontantCharge")
NATIVE_RECALCULATION_JS = "() => { try { ChangeTvaRecup(); return true; } catch (e) { return false; } }"
READ_CHARGES_JS = """() => {
    const read = (sel) => { const all = document.querySelectorAll(sel);
        return all.length === 1 && typeof all[0].value === 'string' ? all[0].value : null; };
    return {mutuelle: read('#MontantChargeMutuelle'), societaire: read('#MontantChargeSocietaire'),
            remise: read('#MontantRemise'), reparation: read('#MontantReparation')};
}"""
# PartResponsabilite (captured 2026-12-28): a <select> of 0 % / 50 % / 100 %
# that SinAuto renders DISABLED on the mission form; CalculerMontantCharge()
# reads it for the charge split. Read before the first click of the fill:
# a locked value is kept as it is (never selected, never typed); a locked
# value the dossier plan contradicts stops the run before any save, with
# both values (PART_RESPONSABILITE_LOCKED_<portal>_PLAN_<plan>).
PART_RESPONSABILITE_VALUES = ("0", "50", "100")
PART_RESPONSABILITE_LOCKED_RESULTS = frozenset(
    f"PART_RESPONSABILITE_LOCKED_{portal}_PLAN_{plan}"
    for portal in PART_RESPONSABILITE_VALUES for plan in PART_RESPONSABILITE_VALUES if portal != plan
)
READ_PART_RESPONSABILITE_JS = """() => {
    const all = document.querySelectorAll('#PartResponsabilite');
    if (all.length !== 1) { return {count: all.length}; }
    const el = all[0];
    return {count: 1, tag: el.tagName.toLowerCase(), locked: el.matches(':disabled') || el.readOnly === true,
            value: typeof el.value === 'string' ? el.value : null};
}"""
# JS-number float noise in the page's own arithmetic, never a business tolerance.
CHARGE_TOLERANCE = Decimal("0.01")
_JS_AMOUNT = re.compile(r"[0-9]+(\.[0-9]*)?|\.[0-9]+")
READ_FIELD_JS = "(sel) => { const el = document.querySelector(sel); return el ? el.value : null; }"
FIELD_TAG_JS = "(sel) => { const el = document.querySelector(sel); return el ? el.tagName.toLowerCase() : null; }"
_MISSION_HEADER_INPUTS = {
    FormFieldSelector.REFERENCE_DOSSIER: "ReferenceDossier__S",
    FormFieldSelector.DATE_MEC_VEH: "DateMECVeh__DA",
    FormFieldSelector.DATE_DEVIS: "DateDevis__DA",
    FormFieldSelector.DATE_VALIDATION_DEVIS: "DateValDevis__DA",
}
EDITABLE_HEADER_INPUT_JS = """([selector, name]) => {
    const matches = document.querySelectorAll(selector);
    if (matches.length !== 1) return false;
    const input = matches[0];
    return input instanceof HTMLInputElement && input.type === 'text' && input.name === name &&
           input.form?.id === 'formExpertMission' && !input.matches(':disabled') && !input.readOnly;
}"""

OnReadyForReview = Callable[[], Awaitable[None]]
OnPhase = Callable[[str], None]
OnEvidence = Callable[[dict], None]
TAKEOVER_POLL_SECONDS = 0.25
TAKEOVER_MANUAL = "MANUAL"


class TakeoverSignal(Protocol):
    """The runner's "Prendre la main" (thread-safe). Consulted only while a
    READY_FOR_HUMAN_REVIEW window is held."""

    def requested(self) -> bool: ...

    def started(self) -> None: ...  # the window is now the employee's


class CanaryAbort(Exception):
    """Internal: carries a FIXED reason code (never a dossier value)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _IdentityRefused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# --------------------------------------------------------------------- #
# Pure helpers (unit-tested directly)
# --------------------------------------------------------------------- #

_AMOUNT_SUFFIX = re.compile(r"(?i)\s*(mad|dhs|dh)\.?$")


def parse_portal_amount(raw: object) -> Optional[Decimal]:
    """Exact parse of an amount as the portal renders it ("5000.00",
    "5 000,00", "5.000,00", "5,000.00", "240", optional DH/MAD suffix).
    Anything ambiguous or unrecognized is None -- never a guess."""
    if raw is None:
        return None
    s = str(raw).replace(" ", " ").replace(" ", " ").strip()
    s = _AMOUNT_SUFFIX.sub("", s).replace(" ", "")
    if not s:
        return None
    try:
        if re.fullmatch(r"\d+", s):
            return Decimal(s)
        if re.fullmatch(r"\d+[.,]\d{1,2}", s):
            return Decimal(s.replace(",", "."))
        if re.fullmatch(r"\d{1,3}(\.\d{3})+,\d{1,2}", s):
            return Decimal(s.replace(".", "").replace(",", "."))
        if re.fullmatch(r"\d{1,3}(,\d{3})+\.\d{1,2}", s):
            return Decimal(s.replace(",", ""))
    except InvalidOperation:
        return None
    return None


def reconcile_saved_rows(rows: object, writer_plan: WriterPlanData) -> dict:
    """Validates EVERY saved row of the mission (listeRapportDefDet) against
    the approved plan, matching on IdRubrique only, and returns
    {rubrique_value: SavedRow} for those present. Raises CanaryAbort on: a
    rubrique the plan does not contain, a rubrique saved twice, or a
    planned rubrique whose saved HT, Taxe or vetuste differ from the plan
    or whose TTC is not HT + Taxe."""
    if not isinstance(rows, tuple) or not all(isinstance(r, SavedRow) for r in rows):
        raise CanaryAbort("SAVED_ROWS_UNREADABLE")
    intents = {i.rubrique_id.value: i for i in writer_plan.row_intents}
    present: dict = {}
    for row in rows:
        intent = intents.get(row.rubrique)
        if intent is None:
            raise CanaryAbort("UNEXPECTED_SAVED_ROW")
        if row.rubrique in present:
            raise CanaryAbort("DUPLICATE_SAVED_ROW")
        if (
            row.ht != intent.ht.amount or row.taxe != intent.tva.amount
            or row.vetuste != intent.vetuste.amount or row.ttc != row.ht + row.taxe
        ):
            raise CanaryAbort("SAVED_ROW_MISMATCH")
        present[row.rubrique] = row
    return present


def saved_totals_refusal(present: dict, writer_plan: WriterPlanData) -> Optional[str]:
    """The complete saved set against the plan: every planned rubrique
    saved, and the saved HT, Taxe and TTC sums equal the plan's."""
    planned = {i.rubrique_id.value for i in writer_plan.row_intents}
    if set(present) != planned:
        return "FINAL_ROW_SET_MISMATCH"
    rows = list(present.values())
    expected_ht = sum((i.ht.amount for i in writer_plan.row_intents), Decimal("0"))
    expected_tva = sum((i.tva.amount for i in writer_plan.row_intents), Decimal("0"))
    if sum((r.ht for r in rows), Decimal("0")) != expected_ht:
        return "SAVED_TOTAL_HT_MISMATCH"
    if sum((r.taxe for r in rows), Decimal("0")) != expected_tva:
        return "SAVED_TOTAL_TVA_MISMATCH"
    if sum((r.ttc for r in rows), Decimal("0")) != expected_ht + expected_tva:
        return "SAVED_TOTAL_TTC_MISMATCH"
    return None


def canary_precondition_refusal(
    writer_plan: object, writer_account: object, permit: object, host: str,
    expected_identity: object = None,
) -> Optional[str]:
    """Portal-layer re-check of the canary preconditions, BEFORE any browser
    exists (the API, the dispatcher and the runner composition each already
    checked their own share). A fixed reason code, or None.

    `host` is DEFAULT_SINAUTO_HOST from the production entry point, which
    takes no host at all; only the isolated browser test reaches this with
    an explicit loopback host (sinauto_allowed_host's reviewed rule)."""
    try:
        sinauto_allowed_host(host)
    except ValueError:
        return "HOST_NOT_PINNED"
    if not isinstance(expected_identity, ExpectedIdentity):
        return "IDENTITY_TYPE"
    try:
        require_complete_identity(expected_identity)
    except IdentityNotConfirmed:
        return "IDENTITY_INCOMPLETE"
    if not isinstance(writer_plan, WriterPlanData):
        return "PLAN_TYPE"
    if writer_plan.repair_workflow is not RepairWorkflow.MODE_NORMAL:
        return "WORKFLOW_NOT_MODE_NORMAL"
    if not writer_plan.row_intents:
        return "PLAN_EMPTY"
    for intent in writer_plan.row_intents:
        if intent.rubrique_id.value not in CANARY_RUBRIQUE_VALUES:
            return "RUBRIQUE_OUTSIDE_TVA_PROFILE"
        if intent.rubrique_id.value not in ROW_LABEL_KEYS:
            return "RUBRIQUE_LABEL_NOT_CAPTURED"
        if intent.ht.is_negative or intent.tva.is_negative or intent.ht.amount <= 0:
            return "ROW_AMOUNT_INVALID"
        rate = next(r for k, r in MODE_NORMAL_TVA_RATES.items() if k.value == intent.rubrique_id.value)
        if rate == 0 and intent.tva.amount != 0:
            return "ZERO_RATE_ROW_HAS_TVA"
        if rate > 0 and intent.tva.amount == 0:
            return "TAXABLE_ROW_HAS_NO_TVA"
        if intent.vetuste.amount != 0:
            # The golden sequence types no vetuste, so a planned one could
            # never be reconciled: refuse before the browser opens.
            return "VETUSTE_NOT_SUPPORTED"
    if not isinstance(writer_account, McmaWriterAccountContext):
        return "ACCOUNT_CONTEXT"
    if writer_account.account_id not in CANARY_ACCOUNT_IDS:
        return "ACCOUNT_NOT_MCMA_CANARY"
    if getattr(permit, "account_id", None) != writer_account.account_id:
        return "ACCOUNT_PERMIT_MISMATCH"
    return None


def part_responsabilite_value(raw: object) -> Optional[str]:
    """"0", "50" or "100" (also "100.0000"); anything else is None."""
    if not isinstance(raw, str):
        return None
    try:
        value = Decimal(raw.strip())
    except InvalidOperation:
        return None
    if value != value.to_integral_value():
        return None
    text = str(int(value))
    return text if text in PART_RESPONSABILITE_VALUES else None


class ResponsibilityLocked(Exception):
    """SinAuto has locked PartResponsabilite at a value the plan
    contradicts. Raised before any click; `result` names both values."""

    def __init__(self, portal: str, planned: str):
        self.result = f"PART_RESPONSABILITE_LOCKED_{portal}_PLAN_{planned}"
        super().__init__(self.result)


def parse_charge_amount(raw: object) -> Optional[Decimal]:
    """A charge field as SinAuto leaves it: the server-rendered ".0000" form,
    the JS number its calculation writes ("1428", "1999.1999999999998"), or
    a rendered amount. Negative or anything else is None."""
    if isinstance(raw, str) and _JS_AMOUNT.fullmatch(raw.strip()):
        try:
            return Decimal(raw.strip())
        except InvalidOperation:
            return None
    return parse_portal_amount(raw)


def charge_split_refusal(charges: object, expected_ttc: Decimal) -> Optional[str]:
    """Pure. Whether SinAuto's own charge split was computed on the verified
    final total. It does not re-derive the split (that is SinAuto's rule):
    it requires CalculerMontantCharge's identity -- mutuelle = reparation -
    societaire - remise, or mutuelle floored at 0 when societaire + remise
    already cover the repair."""
    if not isinstance(charges, dict):
        return "CHARGE_SPLIT_UNREADABLE"
    values = {k: parse_charge_amount(charges.get(k)) for k in ("mutuelle", "societaire", "remise", "reparation")}
    if any(v is None for v in values.values()):
        return "CHARGE_SPLIT_UNREADABLE"
    mutuelle, societaire, remise, reparation = (values[k] for k in ("mutuelle", "societaire", "remise", "reparation"))
    if reparation != expected_ttc:
        return "CHARGE_SPLIT_BASE_MISMATCH"
    if abs(societaire + mutuelle + remise - reparation) <= CHARGE_TOLERANCE:
        return None
    if mutuelle == 0 and societaire + remise >= reparation - CHARGE_TOLERANCE:
        return None
    return "CHARGE_SPLIT_INCONSISTENT"


def _amount_equal(raw: object, expected: Decimal) -> bool:
    parsed = parse_portal_amount(raw)
    return parsed is not None and parsed == expected


# --------------------------------------------------------------------- #
# The run
# --------------------------------------------------------------------- #


class _Run:
    def __init__(self, page, driver, policy, permit, expected_identity, writer_plan, closed: asyncio.Event,
                 *, origin: str, readback_attempts: int, readback_interval_ms: int):
        self.page = page
        self.driver = driver
        self.policy = policy
        self.permit = permit
        self.expected_identity = expected_identity
        self.plan = writer_plan
        self.closed = closed
        self.origin = origin
        self.readback_attempts = readback_attempts
        self.readback_interval_ms = readback_interval_ms
        self.candidate: Optional[SinAutoCandidate] = None
        self.rows_written = 0
        self.mutated = False
        # rubrique -> the IdRapportDefDet the portal named for this run's create
        self.created: dict = {}
        self.part_locked: Optional[str] = None   # SinAuto's locked PartResponsabilite, kept as is

    def guard(self) -> None:
        if self.closed.is_set():
            raise CanaryAbort("BROWSER_CLOSED")
        if self.policy.has_violation:
            raise CanaryAbort("NETWORK_VIOLATION")

    async def lease(self) -> None:
        try:
            await self.permit.assert_valid()
        except Exception:
            raise CanaryAbort("LEASE_INVALID") from None

    async def evaluate(self, script, arg=None, *, reason: str):
        try:
            return await (self.page.evaluate(script) if arg is None else self.page.evaluate(script, arg))
        except Exception:
            raise CanaryAbort(reason) from None

    # -- identity: the DRY_RUN reader's check, on the live page ------------

    async def await_live_form(self) -> object:
        """The page's own script loads the mission form after the index
        document. Poll (bounded) until each identity field is present
        exactly once; whatever is there afterwards goes to verify_form."""
        form: object = None
        for attempt in range(FORM_WAIT_ATTEMPTS):
            self.guard()
            try:
                form = await read_live_form(self.page)
            except Exception:
                form = None
            counts = form.get("counts") if isinstance(form, dict) else None
            if isinstance(counts, dict) and all(counts.get(name) == 1 for name in FORM_FIELDS):
                return form
            if attempt + 1 < FORM_WAIT_ATTEMPTS:
                await self.page.wait_for_timeout(self.readback_interval_ms)
        return form

    async def confirm_identity(self, form: object) -> None:
        """Raises IdentityNotConfirmed (or a workflow error) -- never a
        tie-break, never a guess."""
        assert self.candidate is not None
        verify_form(form, self.candidate, self.expected_identity)
        # The live form's own read-only mode label, confirmed by its table
        # and totals fields -- never one table id (both workflows share it).
        try:
            observed = await detect_live_workflow(self.page)
            require_workflow_agreement(RepairWorkflow.MODE_NORMAL, observed)
        except WorkflowIndeterminate as exc:
            raise IdentityNotConfirmed(f"WORKFLOW_INDETERMINATE_{exc.reason}") from None
        except WorkflowMismatch:
            raise IdentityNotConfirmed("WORKFLOW_NOT_MODE_NORMAL") from None

    async def _read_part_responsabilite(self) -> tuple:
        """(value, locked) of the one PartResponsabilite select, or
        IdentityNotConfirmed -- never a guess."""
        info = await self.evaluate(READ_PART_RESPONSABILITE_JS, reason="PART_RESPONSABILITE_UNREADABLE")
        if not isinstance(info, dict) or info.get("count") != 1 or info.get("tag") != "select":
            raise IdentityNotConfirmed("PART_RESPONSABILITE_UNREADABLE")
        value = part_responsabilite_value(info.get("value"))
        if value is None or not isinstance(info.get("locked"), bool):
            raise IdentityNotConfirmed("PART_RESPONSABILITE_UNREADABLE")
        return value, info["locked"]

    def _planned_part_responsabilite(self) -> Optional[str]:
        planned = [i for i in self.plan.form_field_intents if i.selector is FormFieldSelector.PART_RESPONSABILITE]
        if not planned:
            return None
        if len(planned) != 1 or part_responsabilite_value(planned[0].value) is None:
            raise IdentityNotConfirmed("PART_RESPONSABILITE_PLAN_UNREADABLE")
        return part_responsabilite_value(planned[0].value)

    async def check_part_responsabilite(self) -> None:
        """Before the first click of the fill. A value SinAuto has locked is
        kept; if the plan asks for another one, nothing is saved."""
        value, locked = await self._read_part_responsabilite()
        planned = self._planned_part_responsabilite()
        if not locked:
            return  # an editable field is filled from the plan with the other header fields
        if planned is not None and planned != value:
            raise ResponsibilityLocked(value, planned)
        self.part_locked = value

    async def recheck_part_responsabilite(self) -> None:
        if self.part_locked is None:
            return
        try:
            value, locked = await self._read_part_responsabilite()
        except IdentityNotConfirmed:
            raise CanaryAbort("PART_RESPONSABILITE_CHANGED") from None
        if not locked or value != self.part_locked:
            raise CanaryAbort("PART_RESPONSABILITE_CHANGED")

    async def recheck_identity(self) -> None:
        try:
            await self.confirm_identity(await read_live_form(self.page))
        except Exception:
            raise CanaryAbort("IDENTITY_OR_WORKFLOW_CHANGED") from None

    # -- saved rows, by IdRubrique ---------------------------------------

    async def _raw_saved_rows(self) -> tuple:
        assert self.candidate is not None
        try:
            return await fetch_saved_rows(self.page, self.origin, self.candidate.id_mission)
        except Exception:
            raise CanaryAbort("SAVED_ROWS_UNREADABLE") from None

    async def saved_rows(self) -> dict:
        return reconcile_saved_rows(await self._raw_saved_rows(), self.plan)

    async def require_empty_table(self) -> None:
        """The fill starts from an empty repair table: never on top of rows
        someone (or an earlier attempt) already saved."""
        await self.lease()
        self.guard()
        if await self._raw_saved_rows() != ():
            raise CanaryAbort("REPAIR_TABLE_NOT_EMPTY")

    def _require_only_created(self, rows: dict, reason: str) -> None:
        if {r: row.row_id for r, row in rows.items()} != self.created:
            raise CanaryAbort(reason)

    # -- one row ---------------------------------------------------------

    async def write_row(self, index: int, intent) -> None:
        rubrique = intent.rubrique_id.value
        await self.lease()
        self.guard()
        await self.recheck_identity()
        before = await self.saved_rows()
        # exactly the rows this run created, each under the id the portal named
        self._require_only_created(before, "ROW_SET_CHANGED")
        self.guard()

        # Golden order (ModeNormalLiveDriver.add_rubrique_row), every step checked.
        self.mutated = True
        if not await self.driver.ensure_vehicle_repairable():
            raise CanaryAbort("VEH_REPARE_UNAVAILABLE")
        self.guard()
        self.policy.arm_row(index)
        await self.driver.click_ajouter()
        self.guard()
        counts = await self.evaluate(EDITING_ROW_COUNT_JS, reason="EDITING_ROW_UNREADABLE")
        if not isinstance(counts, dict) or counts.get("ht") != 1 or counts.get("rub") != 1:
            raise CanaryAbort("EDITING_ROW_NOT_UNIQUE")
        if not await self.driver.safe_select_option(ID_RUBRIQUE_SELECTOR, rubrique):
            raise CanaryAbort("RUBRIQUE_SELECT_FAILED")
        if not await self.driver.safe_fill_input(MONTANT_HT_SELECTOR, str(intent.ht.amount)):
            raise CanaryAbort("MONTANT_HT_FILL_FAILED")
        typed_tva = intent.tva.amount != 0  # golden guard: a zero tax is not typed
        if typed_tva and not await self.driver.safe_fill_input(TAXE_SELECTOR, str(intent.tva.amount)):
            raise CanaryAbort("TAXE_FILL_FAILED")
        await self.page.wait_for_timeout(WAIT_BEFORE_CHECKMARK_MS)
        self.guard()
        editing = await self.evaluate(READ_EDITING_ROW_JS, reason="EDITING_ROW_UNREADABLE")
        if not isinstance(editing, dict) or str(editing.get("rubrique") or "").strip() != rubrique:
            raise CanaryAbort("EDITING_RUBRIQUE_MISMATCH")
        if not _amount_equal(editing.get("ht"), intent.ht.amount):
            raise CanaryAbort("EDITING_HT_MISMATCH")
        taxe_raw = editing.get("taxe")
        if typed_tva:
            if not _amount_equal(taxe_raw, intent.tva.amount):
                raise CanaryAbort("EDITING_TAXE_MISMATCH")
        elif taxe_raw not in (None, "") and not _amount_equal(taxe_raw, Decimal("0")):
            raise CanaryAbort("EDITING_TAXE_MISMATCH")

        await self.lease()
        self.guard()
        self.policy.open_row_window(
            index, RowCreateExpectation(rubrique=rubrique, ht=intent.ht.amount, tva=intent.tva.amount))
        try:
            await self._click_checkmark_once()
            row_id = await self._await_exact_readback(intent, before)
        finally:
            self.policy.close_row_window()
        self.guard()
        self.created[rubrique] = row_id
        self.rows_written += 1
        await self.lease()

    async def _click_checkmark_once(self) -> None:
        """The golden column click; the golden JS click only when that one
        sent no create. A second create is never sent: the policy admits
        one per window and a second attempt is a violation."""
        await self.driver.click_checkmark_column()
        for _ in range(CHECKMARK_SEND_POLLS):
            self.guard()
            if self.policy.row_create_outcome().sent:
                return
            await self.page.wait_for_timeout(CHECKMARK_SEND_POLL_MS)
        self.guard()
        await self.driver.click_checkmark_js()

    async def _await_exact_readback(self, intent, before: dict) -> str:
        """The create must have been answered with success and a new row
        id; that row id must then appear exactly once, for this rubrique,
        with exact amounts; every row saved before must be unchanged (same
        row id, same amounts), and nothing else may appear. Returns the
        verified row id."""
        rubrique = intent.rubrique_id.value
        for attempt in range(self.readback_attempts):
            self.guard()
            outcome = self.policy.row_create_outcome()
            if outcome.refusal is not None:
                raise CanaryAbort(f"READBACK_{outcome.refusal}")
            if outcome.status is not None and outcome.status != 200:
                raise CanaryAbort("READBACK_ROW_CREATE_REJECTED")
            if outcome.row_id is None:
                if attempt + 1 < self.readback_attempts:
                    await self.page.wait_for_timeout(self.readback_interval_ms)
                continue
            try:
                after = await self.saved_rows()
            except CanaryAbort as exc:
                if exc.reason in ("UNEXPECTED_SAVED_ROW", "DUPLICATE_SAVED_ROW", "SAVED_ROW_MISMATCH"):
                    raise CanaryAbort(f"READBACK_{exc.reason}") from None
                raise
            if any(after.get(r) != row for r, row in before.items()):
                raise CanaryAbort("READBACK_ROW_SET_CHANGED")
            if rubrique in after:
                if set(after) != set(before) | {rubrique}:
                    raise CanaryAbort("READBACK_ROW_SET_CHANGED")
                if after[rubrique].row_id != outcome.row_id:
                    raise CanaryAbort("READBACK_ROW_ID_MISMATCH")
                counts = await self.evaluate(EDITING_ROW_COUNT_JS, reason="EDITING_ROW_UNREADABLE")
                if isinstance(counts, dict) and counts.get("ht") == 0 and counts.get("rub") == 0:
                    return outcome.row_id
            if attempt + 1 < self.readback_attempts:
                await self.page.wait_for_timeout(self.readback_interval_ms)
        raise CanaryAbort("READBACK_ROW_NOT_PERSISTED")

    # -- header fields, calculation, summary -----------------------------

    def _fields_to_fill(self) -> tuple:
        """The plan's header fields, minus a PartResponsabilite SinAuto has
        locked (already checked equal to the plan, or not planned)."""
        if self.part_locked is None:
            return tuple(self.plan.form_field_intents)
        return tuple(i for i in self.plan.form_field_intents if i.selector is not FormFieldSelector.PART_RESPONSABILITE)

    async def require_editable_header_input(self, selector: FormFieldSelector) -> None:
        name = _MISSION_HEADER_INPUTS.get(selector)
        if name is not None:
            editable = await self.evaluate(EDITABLE_HEADER_INPUT_JS, [f"#{selector.value}", name], reason="FIELD_UNREADABLE")
            if editable is not True:
                raise CanaryAbort("FIELD_NOT_EDITABLE")

    async def check_header_inputs(self) -> None:
        for intent in self._fields_to_fill():
            await self.require_editable_header_input(intent.selector)

    async def fill_and_verify_fields(self) -> None:
        for intent in self._fields_to_fill():
            selector = f"#{intent.selector.value}"
            await self.lease()
            self.guard()
            await self.require_editable_header_input(intent.selector)
            count = await self.evaluate(f"() => document.querySelectorAll('{selector}').length", reason="FIELD_UNREADABLE")
            if count != 1:
                raise CanaryAbort("FIELD_NOT_UNIQUE")
            tag = await self.evaluate(FIELD_TAG_JS, selector, reason="FIELD_UNREADABLE")
            self.mutated = True
            if tag == "select":
                ok = await self.driver.safe_select_option(selector, intent.value)
            else:
                ok = await self.driver.safe_fill_input(selector, intent.value)
            if not ok:
                raise CanaryAbort("FIELD_FILL_FAILED")
            self.guard()
        for intent in self._fields_to_fill():
            selector = f"#{intent.selector.value}"
            observed = await self.evaluate(READ_FIELD_JS, selector, reason="FIELD_UNREADABLE")
            if observed == intent.value:
                continue
            expected_amount = None if intent.selector in _MISSION_HEADER_INPUTS else parse_portal_amount(intent.value)
            if expected_amount is None or not _amount_equal(observed, expected_amount):
                raise CanaryAbort("FIELD_READBACK_MISMATCH")

    async def calculate_and_verify(self) -> None:
        await self.lease()
        self.guard()
        await self.recheck_identity()
        missing = await self.evaluate(PROBE_CALCULATIONS_JS, list(GOLDEN_CALCULATION_FUNCTIONS), reason="CALC_PROBE_FAILED")
        if not isinstance(missing, list) or missing:
            raise CanaryAbort("NATIVE_CALCULATION_MISSING")
        try:
            await self.driver.trigger_native_calculations()
        except Exception:
            raise CanaryAbort("NATIVE_CALCULATION_FAILED") from None
        self.guard()
        await self.recheck_part_responsabilite()
        await self.recalculate_charges()
        await self.page.wait_for_timeout(self.readback_interval_ms)

        expected_ht = sum((i.ht.amount for i in self.plan.row_intents), Decimal("0"))
        expected_tva = sum((i.tva.amount for i in self.plan.row_intents), Decimal("0"))
        expected_ttc = expected_ht + expected_tva
        first = await self.evaluate(READ_TOTALS_JS, reason="SUMMARY_UNREADABLE")
        first_charges = await self.evaluate(READ_CHARGES_JS, reason="CHARGE_SPLIT_UNREADABLE")
        self.guard()
        final_rows = await self.saved_rows()
        self._require_only_created(final_rows, "FINAL_ROW_ID_MISMATCH")
        refusal = saved_totals_refusal(final_rows, self.plan)
        if refusal is not None:
            raise CanaryAbort(refusal)
        second = await self.evaluate(READ_TOTALS_JS, reason="SUMMARY_UNREADABLE")
        second_charges = await self.evaluate(READ_CHARGES_JS, reason="CHARGE_SPLIT_UNREADABLE")
        for summary in (first, second):
            if not isinstance(summary, dict):
                raise CanaryAbort("SUMMARY_UNREADABLE")
            if not _amount_equal(summary.get("total_tva"), expected_tva):
                raise CanaryAbort("SUMMARY_TVA_MISMATCH")
            if not _amount_equal(summary.get("total_ttc"), expected_ttc):
                raise CanaryAbort("SUMMARY_TTC_MISMATCH")
        # Montant a charge mutuelle / societaire, as SinAuto calculated them
        # on the verified final total (values are never put in evidence).
        for charges in (first_charges, second_charges):
            refusal = charge_split_refusal(charges, expected_ttc)
            if refusal is not None:
                raise CanaryAbort(refusal)
        if first_charges != second_charges:
            raise CanaryAbort("CHARGE_SPLIT_UNSTABLE")
        self.guard()
        await self.lease()

    async def recalculate_charges(self) -> None:
        """After the last saved row has reloaded and the header fields are
        set: SinAuto's own recalculation, never a value of ours."""
        missing = await self.evaluate(PROBE_CALCULATIONS_JS, list(NATIVE_RECALCULATION_FUNCTIONS),
                                      reason="CHARGE_RECALC_MISSING")
        if not isinstance(missing, list) or missing:
            raise CanaryAbort("CHARGE_RECALC_MISSING")
        ok = await self.evaluate(NATIVE_RECALCULATION_JS, reason="CHARGE_RECALC_FAILED")
        if ok is not True:
            raise CanaryAbort("CHARGE_RECALC_FAILED")
        self.guard()


async def run_mode_normal_golden_canary(
    storage_state: dict,
    *,
    expected_identity: ExpectedIdentity,
    writer_plan: WriterPlanData,
    writer_account: McmaWriterAccountContext,
    permit: LeaseHandle,
    on_ready_for_review: OnReadyForReview,
    on_phase: OnPhase = lambda phase: None,
    on_evidence: OnEvidence = lambda evidence: None,
    takeover: Optional[TakeoverSignal] = None,
    launcher=launch_browser,
    driver_factory=ModeNormalLiveDriver,
    abort_hold_seconds: float = ABORT_HOLD_SECONDS,
    readback_attempts: int = READBACK_ATTEMPTS,
    readback_interval_ms: int = READBACK_INTERVAL_MS,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """The production entry point. It takes no host: the canary always
    targets DEFAULT_SINAUTO_HOST, in a VISIBLE browser on the employee's
    workstation. Returns READY_FOR_HUMAN_REVIEW, IDENTITY_FAILED,
    WRITE_ABORTED, or -- before any save -- one of
    PART_RESPONSABILITE_LOCKED_RESULTS (the executor's
    WRITER_ALLOWED_RESULTS). Does not return
    until the visible browser is closed (or, after an abort that followed a
    mutation, the hold timeout elapses); cancellation closes it and
    propagates."""
    return await _run_canary(
        storage_state, host=DEFAULT_SINAUTO_HOST, expected_identity=expected_identity,
        writer_plan=writer_plan, writer_account=writer_account, permit=permit,
        on_ready_for_review=on_ready_for_review, on_phase=on_phase, on_evidence=on_evidence,
        launcher=launcher, driver_factory=driver_factory, abort_hold_seconds=abort_hold_seconds,
        readback_attempts=readback_attempts, readback_interval_ms=readback_interval_ms, clock=clock,
        takeover=takeover,
    )


async def _run_canary(
    storage_state: dict,
    *,
    host: str,
    expected_identity: ExpectedIdentity,
    writer_plan: WriterPlanData,
    writer_account: McmaWriterAccountContext,
    permit: LeaseHandle,
    on_ready_for_review: OnReadyForReview,
    on_phase: OnPhase,
    on_evidence: OnEvidence,
    launcher,
    driver_factory,
    abort_hold_seconds: float,
    readback_attempts: int,
    readback_interval_ms: int,
    clock: Callable[[], float],
    takeover: Optional[TakeoverSignal] = None,
) -> str:
    """The run itself. `host` is the production host from the entry point
    above; the isolated browser test alone calls this with its loopback
    portal (sinauto_allowed_host's reviewed loopback rule)."""
    evidence: dict = {"outcome": None, "reason": None, "rows_written": 0, "records": [], "takeover": None}

    def emit(outcome: str, reason: Optional[str], policy=None, run=None) -> None:
        evidence["outcome"] = outcome
        evidence["reason"] = reason
        evidence["rows_written"] = run.rows_written if run is not None else 0
        evidence["records"] = list(policy.evidence()) if policy is not None else []
        try:
            on_evidence(dict(evidence))
        except Exception:
            pass

    refusal = canary_precondition_refusal(writer_plan, writer_account, permit, host, expected_identity)
    if refusal is not None:
        emit(WRITE_OUTCOME_WRITE_ABORTED, f"PRECONDITION_{refusal}")
        return WRITE_OUTCOME_WRITE_ABORTED
    try:
        await permit.assert_valid()
    except Exception:
        emit(WRITE_OUTCOME_WRITE_ABORTED, "PRECONDITION_LEASE_INVALID")
        return WRITE_OUTCOME_WRITE_ABORTED

    origin = portal_origin(host)
    async with launcher(headless=False) as browser:
        policy = ModeNormalCanaryNetworkPolicy(identity_read_contracts(host), host=host, clock=clock)
        context = await browser.new_context(
            **hardened_context_options({"storage_state": storage_state, "accept_downloads": False})
        )
        closed = asyncio.Event()
        run: Optional[_Run] = None

        def _on_closed(*_args) -> None:
            if not closed.is_set():
                closed.set()

        async def _close_context() -> None:
            try:
                await context.close()
            except Exception:
                pass

        def _takeover_requested() -> bool:
            try:
                return takeover is not None and takeover.requested() is True
            except Exception:
                return False

        async def _hold_for_review() -> None:
            """The READY window stays open until the employee closes it.
            If she takes over first, the policy moves to MANUAL (one way)
            and from then on this loop only waits: no page call at all."""
            manual = False
            while not closed.is_set():
                if not manual and _takeover_requested():
                    try:
                        policy.enter_manual()
                    except CanaryPolicyError:
                        evidence["takeover"] = "REFUSED"
                    else:
                        manual = True
                        evidence["takeover"] = TAKEOVER_MANUAL
                        emit(WRITE_OUTCOME_READY_FOR_HUMAN_REVIEW, None, policy, run)
                        try:
                            takeover.started()
                        except Exception:
                            pass
                try:
                    await asyncio.wait_for(closed.wait(), timeout=TAKEOVER_POLL_SECONDS)
                except asyncio.TimeoutError:
                    pass
            # What the employee did in the window -- or tried: a denied
            # Enregistrer before the takeover -- as safe metadata only.
            if len(policy.evidence()) != len(evidence["records"]):
                emit(WRITE_OUTCOME_READY_FOR_HUMAN_REVIEW, None, policy, run)

        async def _hold_if_mutated() -> None:
            if run is not None and run.mutated and not closed.is_set():
                try:
                    await asyncio.wait_for(closed.wait(), timeout=abort_hold_seconds)
                except asyncio.TimeoutError:
                    pass
                # anything attempted in the held window (all of it denied)
                if len(policy.evidence()) != len(evidence["records"]):
                    emit(evidence["outcome"], evidence["reason"], policy, run)

        try:
            page = await context.new_page()
            context.on("close", _on_closed)
            page.on("close", _on_closed)
            await install_canary_guard(context, policy, page)
            driver = driver_factory(page)
            run = _Run(page, driver, policy, permit, expected_identity, writer_plan, closed, origin=origin,
                       readback_attempts=readback_attempts, readback_interval_ms=readback_interval_ms)

            # -- 1. the DRY_RUN lookup + live identity (no mutation possible) --
            try:
                opened = await open_verified_mission(page, policy, origin, expected_identity)
                run.candidate = opened.candidate
                run.guard()
                form = await run.await_live_form()
                # The page's own getMission load must have been answered
                # 200 -- the form checked below is that response, nothing
                # else.
                if not policy.form_read_completed:
                    raise IdentityNotConfirmed("FORM_LOAD_NOT_OBSERVED")
                await run.confirm_identity(form)
                run.guard()
                # Before the first click: SinAuto's locked PartResponsabilite.
                await run.check_part_responsabilite()
                run.guard()
                policy.enter_mission()
            except CanaryAbort:
                raise
            except ResponsibilityLocked as exc:
                policy.abort()
                emit(exc.result, exc.result, policy, run)
                await _close_context()
                return exc.result
            except IdentityNotConfirmed as exc:
                policy.abort()
                emit(WRITE_OUTCOME_IDENTITY_FAILED, exc.reason, policy, run)
                await _close_context()
                return WRITE_OUTCOME_IDENTITY_FAILED
            except Exception:
                policy.abort()
                if policy.has_violation:
                    reason = "UNEXPECTED_REDIRECT" if "UNEXPECTED_REDIRECT" in policy.violations else "NETWORK_VIOLATION"
                    outcome = WRITE_OUTCOME_WRITE_ABORTED
                else:
                    reason, outcome = "IDENTITY_OR_NAVIGATION_FAILED", WRITE_OUTCOME_IDENTITY_FAILED
                emit(outcome, reason, policy, run)
                await _close_context()
                return outcome
            run.guard()

            # -- 2. rows, golden sequence, exact read-back by IdRubrique --
            on_phase(PHASE_WRITING)
            await run.require_empty_table()
            await run.check_header_inputs()
            for index, intent in enumerate(writer_plan.row_intents):
                await run.write_row(index, intent)
            # -- 3. approved header fields --
            await run.fill_and_verify_fields()
            # -- 4. native calculation + saved totals + summary verification --
            on_phase(PHASE_VERIFYING)
            await run.calculate_and_verify()
            run.guard()

            policy.enter_review()
            emit(WRITE_OUTCOME_READY_FOR_HUMAN_REVIEW, None, policy, run)
            await on_ready_for_review()
            await _hold_for_review()
            return WRITE_OUTCOME_READY_FOR_HUMAN_REVIEW

        except CanaryAbort as exc:
            policy.abort()
            emit(WRITE_OUTCOME_WRITE_ABORTED, exc.reason, policy, run)
            await _hold_if_mutated()
            return WRITE_OUTCOME_WRITE_ABORTED
        except asyncio.CancelledError:
            policy.abort()
            emit(WRITE_OUTCOME_WRITE_ABORTED, "CANCELLED", policy, run)
            raise
        except Exception:
            # Unexpected: fail closed, never READY.
            policy.abort()
            emit(WRITE_OUTCOME_WRITE_ABORTED, "INTERNAL_ERROR", policy, run)
            await _hold_if_mutated()
            return WRITE_OUTCOME_WRITE_ABORTED
        finally:
            await _close_context()
