"""mcma.app.workstation_runner.gui -- French Tkinter GUI. Contains no
business logic: it renders StatusMessage values from RunnerController and
forwards the pairing form to controller.submit_pairing(). All
controller-thread -> UI-thread communication goes through a bounded Queue
drained on the Tk main loop via root.after(), so Tkinter calls always
happen on the UI thread.

Two-phase construction: RunnerApp() builds every widget with no controller
yet (the controller itself needs RunnerApp._enqueue_status as its on_status
callback, so the two cannot be constructed in one step without a cycle).
Call bind_controller() before run()."""

from __future__ import annotations

import queue
import tkinter as tk
from tkinter import ttk

from mcma.app.workstation_runner.config import ConfigError, build_config
from mcma.app.workstation_runner.controller import ControllerState, RunnerController, StatusMessage
from mcma.app.workstation_runner.sessions import AccountState
from mcma.app.workstation_runner.takeover import HumanTakeoverGate, TakeoverState

_CONFIG_INVALID_TEXT = "URL du serveur, certificat CA ou nom du poste invalide."
_CLOSING_TEXT = "Fermeture…"

# "Prendre la main" (see takeover.py): the button is enabled ONLY while the
# gate is ARMED -- central has confirmed READY_FOR_HUMAN_REVIEW for the run.
TAKEOVER_BUTTON_TEXT = "Prendre la main"
TAKEOVER_TEXT = {
    TakeoverState.IDLE: "",
    TakeoverState.ARMED: (
        "Remplissage vérifié. Pour modifier la mission (champs ou rubriques) et l'enregistrer vous-même, "
        "cliquez sur « Prendre la main » : la fenêtre SinAuto ouverte par l'agent devient la vôtre."
    ),
    TakeoverState.REQUESTED: "Passage en mode manuel…",
    TakeoverState.MANUAL: (
        "Mode manuel : l'agent n'agit plus dans la fenêtre SinAuto. Vous pouvez y modifier les champs "
        "et les rubriques (ajouter, corriger, supprimer) que SinAuto vous laisse modifier, puis "
        "cliquer vous-même sur Enregistrer. Valider, Soumettre, "
        "Clôturer et GED restent bloqués. Fermez la fenêtre une fois terminé, puis confirmez dans "
        "l'application."
    ),
}

_POLL_INTERVAL_MS = 150
_QUEUE_MAXSIZE = 64

# Only these two -- MAMDA accounts are notification-only and never appear
# here, and this fixed dict is the only place a workstation account_id maps
# to a display label. Order also fixes the row display order.
_ACCOUNT_LABELS = {
    "acct-mcma-oujda": "MCMA Oujda",
    "acct-mcma-nador": "MCMA Nador",
}

_ACCOUNT_STATE_TEXT = {
    AccountState.NOT_CONFIGURED: "Connexion requise",
    AccountState.PENDING_VERIFICATION: "Vérification…",
    AccountState.LOGIN_REQUIRED: "Connexion requise",
    AccountState.READY: "Prêt",
    AccountState.ERROR: "Erreur de vérification",
}

# None means "no action button for this state" (PENDING_VERIFICATION is
# already self-resolving; nothing for the employee to click).
_ACCOUNT_BUTTON_TEXT = {
    AccountState.NOT_CONFIGURED: "Se connecter",
    AccountState.PENDING_VERIFICATION: None,
    AccountState.LOGIN_REQUIRED: "Se connecter",
    AccountState.READY: "Reconnecter",
    AccountState.ERROR: "Reconnecter",
}

# Bounded fallback re-enable for an account's action button after it is
# clicked: the browser worker's own update callback fires only once a
# command's result is actually applied, so if the employee closes the
# login window or abandons it without ever completing, no update EVER
# arrives to re-enable the button through the normal path (see
# browser_worker.py: a login ATTEMPT that does not succeed leaves state
# untouched on purpose, so no callback fires). This bound guarantees the
# button is never stuck disabled forever regardless -- a real update (via
# _render_accounts) still re-enables it sooner if one arrives first.
_ACCOUNT_BUTTON_REENABLE_MS = 60_000

# RELEASE BLOCKER 4: shutdown is polled, never a single long blocking call.
# Each poll bounds controller.shutdown() to this many seconds -- short
# enough that the Tk event loop stays responsive between polls -- and is
# rescheduled via root.after() until shutdown() reports True. Enrollment
# can legitimately take longer than any one bounded call (this package's
# own httpx timeouts allow it), so the window simply keeps polling rather
# than giving up.
_SHUTDOWN_POLL_INTERVAL_MS = 200
_SHUTDOWN_POLL_TIMEOUT_SECONDS = 0.15


class RunnerApp:
    def __init__(self, *, root: "tk.Tk | tk.Toplevel | None" = None) -> None:
        """`root`, when given, REPLACES the window this app builds itself
        with -- an existing tk.Tk()/tk.Toplevel the caller already owns.
        Production never passes it (RunnerApp() always creates its own
        tk.Tk(), unchanged). Tests pass a tk.Toplevel attached to a single,
        session-wide tk.Tk() interpreter instead of creating a fresh Tk()
        per test -- see tests/app/workstation_runner/conftest.py's
        `tk_root` fixture docstring for why creating and destroying many
        independent Tk() interpreters within one process is unstable on
        some Python/Tcl-Tk combinations. Every Tk variable below is built
        with an explicit `master=self._root` so it is never implicitly
        bound to tkinter's own global default root instead of this
        window -- required for a Toplevel-backed window to behave
        identically to a Tk()-backed one."""
        self._controller: RunnerController | None = None
        self._closing_ui = False  # RELEASE BLOCKER 4: on_close starts closing only once
        self._queue: "queue.Queue[StatusMessage]" = queue.Queue(maxsize=_QUEUE_MAXSIZE)
        # A SEPARATE bounded queue for account snapshots -- controller/worker
        # callbacks (which may run on the heartbeat or browser-worker
        # thread) only ever put_nowait() here; only the Tk polling loop
        # (_poll_accounts) ever reads it and touches a widget.
        self._accounts_queue: "queue.Queue[tuple]" = queue.Queue(maxsize=_QUEUE_MAXSIZE)
        # Phase 1C-B: a THIRD, separate bounded queue for job-status text --
        # same "worker threads only ever put_nowait(), only the Tk polling
        # loop reads and touches a widget" discipline as the two above.
        self._job_status_queue: "queue.Queue[str]" = queue.Queue(maxsize=_QUEUE_MAXSIZE)
        # ... and a FOURTH for the takeover gate's states (same discipline).
        self._takeover_queue: "queue.Queue[TakeoverState]" = queue.Queue(maxsize=_QUEUE_MAXSIZE)
        self._takeover: HumanTakeoverGate | None = None
        self._root = root if root is not None else tk.Tk()
        self._root.title("MCMA — Poste agent")
        self._root.protocol("WM_DELETE_WINDOW", self.on_close)

        self._status_var = tk.StringVar(master=self._root, value="")
        ttk.Label(self._root, textvariable=self._status_var, wraplength=360).pack(padx=16, pady=(16, 8))

        # Phase 1C-B, item F: a small, non-sensitive workstation job-status
        # indication -- fixed French text only (never a dossier identifier,
        # claim token, credential, or raw exception; see controller.py's
        # own _JOB_STATUS_TEXT map). Same bounded-queue/root.after() pattern
        # as _status_var/_queue above, kept entirely separate from it: a
        # pairing/heartbeat status and a job status are two independent
        # things and must never overwrite each other.
        self._job_status_var = tk.StringVar(master=self._root, value="")
        ttk.Label(self._root, textvariable=self._job_status_var, wraplength=360).pack(padx=16, pady=(0, 8))

        # "Prendre la main": always present, disabled unless the gate is ARMED.
        self._takeover_frame = ttk.Frame(self._root)
        self._takeover_var = tk.StringVar(master=self._root, value="")
        ttk.Label(self._takeover_frame, textvariable=self._takeover_var, wraplength=360).pack(anchor="w")
        self._takeover_button = ttk.Button(
            self._takeover_frame, text=TAKEOVER_BUTTON_TEXT, command=self._on_takeover_clicked,
        )
        self._takeover_button.state(["disabled"])
        self._takeover_button.pack(anchor="w", pady=(4, 0))
        self._takeover_frame.pack(padx=16, pady=(0, 8), fill="x")

        self._pairing_frame = ttk.Frame(self._root)
        ttk.Label(self._pairing_frame, text="URL du serveur central").pack(anchor="w")
        self._server_origin_var = tk.StringVar(master=self._root)
        ttk.Entry(self._pairing_frame, textvariable=self._server_origin_var, width=48).pack(fill="x")

        ttk.Label(self._pairing_frame, text="Certificat CA (optionnel)").pack(anchor="w", pady=(8, 0))
        self._ca_cert_var = tk.StringVar(master=self._root)
        ttk.Entry(self._pairing_frame, textvariable=self._ca_cert_var, width=48).pack(fill="x")

        ttk.Label(self._pairing_frame, text="Nom du poste").pack(anchor="w", pady=(8, 0))
        self._label_var = tk.StringVar(master=self._root)
        ttk.Entry(self._pairing_frame, textvariable=self._label_var, width=48).pack(fill="x")

        ttk.Label(self._pairing_frame, text="Code d'association").pack(anchor="w", pady=(8, 0))
        self._pairing_code_var = tk.StringVar(master=self._root)
        self._pairing_code_entry = ttk.Entry(self._pairing_frame, textvariable=self._pairing_code_var, width=48, show="•")
        self._pairing_code_entry.pack(fill="x")

        self._associate_button = ttk.Button(self._pairing_frame, text="Associer ce poste", command=self._on_associate_clicked)
        self._associate_button.pack(pady=(12, 0))
        self._pairing_frame.pack(padx=16, pady=8, fill="x")

        self._paired_frame = ttk.Frame(self._root)
        ttk.Label(self._paired_frame, text="Comptes MCMA").pack(anchor="w")

        # One row PER FIXED ALLOWED ACCOUNT, built once and toggled
        # visible/hidden by _render_accounts() -- never dynamically
        # created/destroyed. Hidden by default: a row only appears once the
        # account is actually present in a WorkstationSessionManager
        # snapshot (i.e. server-authorized), matching "removed accounts
        # disappear" and "only currently authorized accounts are shown".
        self._account_rows: dict[str, dict] = {}
        for account_id, label in _ACCOUNT_LABELS.items():
            row = ttk.Frame(self._paired_frame)
            ttk.Label(row, text=label, width=14, anchor="w").pack(side="left")
            status_var = tk.StringVar(master=self._root, value="")
            ttk.Label(row, textvariable=status_var, width=22, anchor="w").pack(side="left")
            button = ttk.Button(
                row, text="", command=lambda a=account_id: self._on_account_button_clicked(a),
            )
            button.pack(side="left")
            self._account_rows[account_id] = {"frame": row, "status_var": status_var, "button": button}

    def bind_controller(self, controller: RunnerController) -> None:
        self._controller = controller

    def prefill_form(self, config) -> None:
        """Populate the pairing form from a previously-saved, non-secret
        config (see app.py's build_default_config_from_env()), so a human
        re-pairing after a restart does not have to retype the server URL,
        CA certificate path or workstation label."""
        self._server_origin_var.set(config.server_origin)
        self._ca_cert_var.set(str(config.ca_cert_path) if config.ca_cert_path else "")
        self._label_var.set(config.workstation_label)

    def server_form_values(self) -> tuple:
        """(server_origin, ca_cert_path_or_empty, workstation_label) as
        currently typed."""
        return (self._server_origin_var.get().strip(), self._ca_cert_var.get().strip(), self._label_var.get().strip())

    def _clear_pairing_code(self) -> None:
        self._pairing_code_var.set("")
        self._pairing_code_entry.delete(0, "end")

    def _on_associate_clicked(self) -> None:
        assert self._controller is not None, "bind_controller() must be called before use"
        pairing_code = self._pairing_code_var.get().strip()
        server_origin, ca_cert_path, workstation_label = self.server_form_values()
        try:
            new_config = build_config(
                server_origin=server_origin, ca_cert_path=ca_cert_path or None, workstation_label=workstation_label,
            )
        except ConfigError:
            self._status_var.set(_CONFIG_INVALID_TEXT)
            self._clear_pairing_code()
            pairing_code = None  # noqa: F841
            return
        self._associate_button.state(["disabled"])
        try:
            self._controller.submit_pairing(pairing_code, config=new_config)
        finally:
            self._clear_pairing_code()  # never kept in a Tkinter variable a moment longer than needed
            pairing_code = None  # noqa: F841

    def _enqueue_status(self, status: StatusMessage) -> None:
        try:
            self._queue.put_nowait(status)
        except queue.Full:
            pass  # a full queue means a stale event; the next poll drains the newest we could keep

    def _poll_queue(self) -> None:
        try:
            while True:
                status = self._queue.get_nowait()
                self._render(status)
        except queue.Empty:
            pass
        self._root.after(_POLL_INTERVAL_MS, self._poll_queue)

    def _render(self, status: StatusMessage) -> None:
        if self._closing_ui:
            # RELEASE FOLLOW-UP: once closing has begun, "Fermeture..." and
            # the disabled button must never be overwritten by a status a
            # worker thread queued before (or even during) on_close() --
            # _poll_queue() keeps draining the queue throughout the
            # shutdown-poll phase (it is a separate root.after() chain from
            # _poll_shutdown()), so without this guard a late
            # PAIRING_IDLE/PAIRED_CONNECTED/failure status would silently
            # replace the closing UI and re-enable the button while the
            # process is already on its way out.
            return
        self._status_var.set(status.text)
        if status.state in (ControllerState.PAIRING_IDLE, ControllerState.PAIRING_IN_PROGRESS):
            self._paired_frame.pack_forget()
            self._pairing_frame.pack(padx=16, pady=8, fill="x")
            self._associate_button.state(["!disabled"] if status.state == ControllerState.PAIRING_IDLE else ["disabled"])
        else:
            self._pairing_frame.pack_forget()
            self._paired_frame.pack(padx=16, pady=8, fill="x")

    def _enqueue_accounts(self, snapshot: tuple) -> None:
        """The controller's ONLY entry point into the GUI for account state
        -- called from whatever thread the controller itself runs on
        (heartbeat worker, browser worker, or the Tk thread during
        _handle_lifecycle_event's UNAUTHORIZED branch). Never touches a
        widget directly; only ever puts the already-frozen snapshot tuple
        onto this bounded queue."""
        try:
            self._accounts_queue.put_nowait(snapshot)
        except queue.Full:
            pass  # a full queue means a stale snapshot; the next poll drains the newest we could keep

    def _poll_accounts(self) -> None:
        try:
            while True:
                snapshot = self._accounts_queue.get_nowait()
                self._render_accounts(snapshot)
        except queue.Empty:
            pass
        self._root.after(_POLL_INTERVAL_MS, self._poll_accounts)

    def _render_accounts(self, snapshot: tuple) -> None:
        if self._closing_ui:
            return  # same guard as _render(): never touch a widget once closing has begun
        present = {view.account_id: view.state for view in snapshot}
        for account_id, widgets in self._account_rows.items():
            if account_id not in present:
                widgets["frame"].pack_forget()  # removed accounts disappear
                continue
            state = present[account_id]
            widgets["status_var"].set(_ACCOUNT_STATE_TEXT.get(state, ""))
            button_text = _ACCOUNT_BUTTON_TEXT.get(state)
            if button_text is None:
                widgets["button"].pack_forget()
            else:
                widgets["button"].configure(text=button_text)
                widgets["button"].pack(side="left")
                # A real update always reflects the CURRENT state fresh --
                # PENDING_VERIFICATION is the only state whose own action is
                # already running automatically, so it is the only state
                # that keeps the button disabled here. The click handler's
                # own bounded fallback (_ACCOUNT_BUTTON_REENABLE_MS) is what
                # protects the case where no update ever arrives at all.
                widgets["button"].state(["!disabled"])
            widgets["frame"].pack(anchor="w", pady=(4, 0))

    def _enqueue_job_status(self, text: str) -> None:
        """Phase 1C-B: the controller's ONLY entry point into the GUI for
        the workstation job-status indication -- called from whatever
        thread the job-polling worker runs on. `text` is always one of the
        controller's own FIXED strings (never a dossier identifier, claim
        token, credential, or raw exception -- see controller.py's
        _JOB_STATUS_TEXT map); this method still never touches a widget
        directly, only the bounded queue."""
        try:
            self._job_status_queue.put_nowait(text)
        except queue.Full:
            pass  # a full queue means a stale status; the next poll drains the newest we could keep

    def _poll_job_status(self) -> None:
        try:
            while True:
                text = self._job_status_queue.get_nowait()
                self._render_job_status(text)
        except queue.Empty:
            pass
        self._root.after(_POLL_INTERVAL_MS, self._poll_job_status)

    def _render_job_status(self, text: str) -> None:
        if self._closing_ui:
            return  # same guard as _render()/_render_accounts(): never touch a widget once closing has begun
        self._job_status_var.set(text)

    def bind_takeover(self, gate: HumanTakeoverGate) -> None:
        self._takeover = gate

    def _enqueue_takeover(self, state: TakeoverState) -> None:
        """The gate's on_change -- called from the job worker's thread."""
        try:
            self._takeover_queue.put_nowait(state)
        except queue.Full:
            pass

    def _poll_takeover(self) -> None:
        try:
            while True:
                self._render_takeover(self._takeover_queue.get_nowait())
        except queue.Empty:
            pass
        self._root.after(_POLL_INTERVAL_MS, self._poll_takeover)

    def _render_takeover(self, state: TakeoverState) -> None:
        if self._closing_ui:
            return
        self._takeover_var.set(TAKEOVER_TEXT[state])
        self._takeover_button.state(["!disabled"] if state is TakeoverState.ARMED else ["disabled"])

    def _on_takeover_clicked(self) -> None:
        """Disabled first, whatever the answer: one click, one way."""
        self._takeover_button.state(["disabled"])
        if self._takeover is not None:
            self._takeover.request()

    def _on_account_button_clicked(self, account_id: str) -> None:
        """Never performs browser/Playwright work itself, and never accepts
        or displays a credential/OTP -- those are typed directly into the
        visible Playwright browser window BrowserSessionWorker opens on its
        own thread. This method only forwards the request and, on
        acceptance, disables the button until a real update arrives (or the
        bounded fallback below fires)."""
        assert self._controller is not None, "bind_controller() must be called before use"
        widgets = self._account_rows.get(account_id)
        accepted = self._controller.request_login(account_id)
        if accepted and widgets is not None:
            widgets["button"].state(["disabled"])
            self._root.after(_ACCOUNT_BUTTON_REENABLE_MS, lambda: self._reenable_account_button(account_id))

    def _reenable_account_button(self, account_id: str) -> None:
        if self._closing_ui:
            return
        widgets = self._account_rows.get(account_id)
        if widgets is not None:
            widgets["button"].state(["!disabled"])

    def on_close(self) -> None:
        """RELEASE BLOCKER 4: repeated WM_DELETE_WINDOW events (or a second
        call from anywhere) must be harmless -- closing starts only once.
        The window stays open and responsive (and, in app.py, the
        single-instance mutex stays held) until controller.shutdown()
        reports every thread has actually finished; a single flat timeout
        was insufficient because enrollment can remain in network I/O
        longer than any one bounded call should block this method."""
        if self._closing_ui:
            return
        self._closing_ui = True
        self._associate_button.state(["disabled"])
        self._takeover_button.state(["disabled"])
        for widgets in self._account_rows.values():
            widgets["button"].state(["disabled"])
        self._status_var.set(_CLOSING_TEXT)
        if self._controller is None:
            self._root.destroy()
            return
        self._poll_shutdown()

    def _poll_shutdown(self) -> None:
        assert self._controller is not None
        if self._controller.shutdown(timeout=_SHUTDOWN_POLL_TIMEOUT_SECONDS):
            self._root.destroy()
        else:
            self._root.after(_SHUTDOWN_POLL_INTERVAL_MS, self._poll_shutdown)

    def run(self) -> None:
        assert self._controller is not None, "bind_controller() must be called before run()"
        self._root.after(_POLL_INTERVAL_MS, self._poll_queue)
        self._root.after(_POLL_INTERVAL_MS, self._poll_accounts)
        self._root.after(_POLL_INTERVAL_MS, self._poll_job_status)
        self._root.after(_POLL_INTERVAL_MS, self._poll_takeover)
        self._controller.start()
        self._root.mainloop()
