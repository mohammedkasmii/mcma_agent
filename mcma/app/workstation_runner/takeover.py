"""mcma.app.workstation_runner.takeover -- the employee's "Prendre la main".

One gate per runner (the browser gate already runs one job at a time):

  IDLE       no Mode Normal window awaits review; the button is off.
  ARMED      central has CONFIRMED READY_FOR_HUMAN_REVIEW for the current
             run: run_with_takeover() arms the gate only once the job
             worker's on_ready_for_review has returned, and that callback
             returns only on central's explicit confirmation. The button
             is on.
  REQUESTED  the employee clicked; the canary has not switched yet.
  MANUAL     the canary has handed the window over (its network policy
             is MANUAL) and acts in it no more.

One way within a run: ARMED -> REQUESTED -> MANUAL, never back. A click in
any state but ARMED is refused, so a failed, aborted or cancelled run --
which never reaches the confirmation -- can never unlock its window.
reset() at the start and end of every run returns to IDLE.

Every transition is written to the runner log (fixed event names, no
dossier data). Never imports mcma.portal: the canary sees this gate only
through its own TakeoverSignal protocol (requested()/started())."""

from __future__ import annotations

import threading
from enum import Enum
from typing import Awaitable, Callable


class TakeoverState(Enum):
    IDLE = "IDLE"
    ARMED = "ARMED"
    REQUESTED = "REQUESTED"
    MANUAL = "MANUAL"


OnTakeoverChange = Callable[[TakeoverState], None]
OnTakeoverLog = Callable[[str], None]


class HumanTakeoverGate:
    def __init__(
        self,
        *,
        on_change: OnTakeoverChange = lambda state: None,
        on_log: OnTakeoverLog = lambda event: None,
    ) -> None:
        self._lock = threading.Lock()
        self._state = TakeoverState.IDLE
        self._on_change = on_change
        self._on_log = on_log

    def bind(self, on_change: OnTakeoverChange) -> None:
        """The GUI's listener, set once at composition (the GUI is built
        after this gate)."""
        self._on_change = on_change

    @property
    def state(self) -> TakeoverState:
        with self._lock:
            return self._state

    def _move(self, allowed_from: tuple, to: TakeoverState, event: str) -> bool:
        with self._lock:
            if self._state not in allowed_from:
                return False
            self._state = to
        self._notify(to, event)
        return True

    def _notify(self, state: TakeoverState, event: str) -> None:
        try:
            self._on_log(event)
        except Exception:
            pass
        try:
            self._on_change(state)
        except Exception:
            pass

    # -- the runner (composition root) -----------------------------------

    def arm(self) -> bool:
        """Only after central confirmed READY_FOR_HUMAN_REVIEW for this run."""
        return self._move((TakeoverState.IDLE,), TakeoverState.ARMED, "human_takeover_available")

    def reset(self) -> None:
        with self._lock:
            previous, self._state = self._state, TakeoverState.IDLE
        if previous is not TakeoverState.IDLE:
            self._notify(TakeoverState.IDLE, "human_takeover_ended" if previous is TakeoverState.MANUAL
                         else "human_takeover_closed")

    # -- the employee (GUI) ------------------------------------------------

    def request(self) -> bool:
        """The "Prendre la main" click. Refused unless ARMED."""
        accepted = self._move((TakeoverState.ARMED,), TakeoverState.REQUESTED, "human_takeover_requested")
        if not accepted:
            self._notify_refused()
        return accepted

    def _notify_refused(self) -> None:
        try:
            self._on_log("human_takeover_refused")
        except Exception:
            pass

    # -- the canary (TakeoverSignal) ---------------------------------------

    def requested(self) -> bool:
        with self._lock:
            return self._state in (TakeoverState.REQUESTED, TakeoverState.MANUAL)

    def started(self) -> None:
        self._move((TakeoverState.REQUESTED,), TakeoverState.MANUAL, "human_takeover_started")


async def run_with_takeover(
    gate: HumanTakeoverGate,
    run_canary: Callable[[Callable[[], Awaitable[None]], HumanTakeoverGate], Awaitable[str]],
    on_ready_for_review: Callable[[], Awaitable[None]],
) -> str:
    """Runs one canary with the gate bound to it: armed only once
    on_ready_for_review has returned (central's confirmation), reset to
    IDLE before and after the run whatever its outcome."""
    gate.reset()

    async def ready() -> None:
        await on_ready_for_review()
        gate.arm()

    try:
        return await run_canary(ready, gate)
    finally:
        gate.reset()
