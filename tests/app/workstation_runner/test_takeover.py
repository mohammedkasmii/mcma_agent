"""The runner's "Prendre la main" gate: available only once central has
confirmed READY_FOR_HUMAN_REVIEW, one way within a run, logged, and never
reachable from a failed run. The GUI button follows the gate."""

import asyncio

import pytest

from mcma.app.workstation_runner.gui import TAKEOVER_TEXT, RunnerApp
from mcma.app.workstation_runner.takeover import HumanTakeoverGate, TakeoverState, run_with_takeover


def _gate():
    log, states = [], []
    return HumanTakeoverGate(on_change=states.append, on_log=log.append), log, states


def test_the_gate_goes_one_way_from_armed_to_manual_and_logs_each_step():
    gate, log, states = _gate()
    assert gate.request() is False                     # nothing to take over yet
    assert gate.requested() is False
    assert gate.arm() is True
    assert gate.request() is True
    assert gate.requested() is True
    gate.started()
    assert gate.state is TakeoverState.MANUAL
    # never back, never twice
    assert gate.arm() is False and gate.request() is False
    assert gate.state is TakeoverState.MANUAL and gate.requested() is True
    gate.reset()
    assert gate.state is TakeoverState.IDLE
    assert log == ["human_takeover_refused", "human_takeover_available", "human_takeover_requested",
                   "human_takeover_started", "human_takeover_refused", "human_takeover_ended"]
    assert states == [TakeoverState.ARMED, TakeoverState.REQUESTED, TakeoverState.MANUAL, TakeoverState.IDLE]


def test_started_without_a_click_changes_nothing():
    gate, log, _ = _gate()
    gate.arm()
    gate.started()
    assert gate.state is TakeoverState.ARMED and "human_takeover_started" not in log


def test_listener_errors_never_break_the_gate():
    def boom(_):
        raise RuntimeError("ui gone")

    gate = HumanTakeoverGate(on_change=boom, on_log=boom)
    assert gate.arm() and gate.request()
    gate.started()
    assert gate.state is TakeoverState.MANUAL


def test_the_run_arms_the_gate_only_after_central_confirms_review():
    gate, log, _ = _gate()
    seen: dict = {}

    async def confirmed():                      # the job worker's on_ready_for_review
        seen["before_arm"] = gate.state

    async def canary(ready, takeover):
        assert takeover is gate
        seen["at_start"] = gate.state
        assert gate.request() is False          # a click before READY is refused
        await ready()
        seen["after_ready"] = gate.state
        assert gate.request() is True
        takeover.started()
        return "READY_FOR_HUMAN_REVIEW"

    assert asyncio.run(run_with_takeover(gate, canary, confirmed)) == "READY_FOR_HUMAN_REVIEW"
    assert seen == {"at_start": TakeoverState.IDLE, "before_arm": TakeoverState.IDLE,
                    "after_ready": TakeoverState.ARMED}
    assert gate.state is TakeoverState.IDLE     # the run is over: the button is off again
    assert "human_takeover_started" in log and log[-1] == "human_takeover_ended"


@pytest.mark.parametrize("ending", ["WRITE_ABORTED", "IDENTITY_FAILED", "PART_RESPONSABILITE_LOCKED_0_PLAN_100",
                                    "raises", "cancelled", "not-confirmed"])
def test_a_failed_run_never_arms_the_gate(ending):
    gate, log, _ = _gate()
    clicks: list = []

    async def confirmation():
        if ending == "not-confirmed":           # the finish was never confirmed: the job worker is cancelled
            raise asyncio.CancelledError
        return None

    async def canary(ready, takeover):
        clicks.append(gate.request())
        if ending == "raises":
            raise RuntimeError("boom")
        if ending == "cancelled":
            raise asyncio.CancelledError
        if ending == "not-confirmed":
            await ready()
        clicks.append(gate.request())
        return ending

    async def go():
        return await run_with_takeover(gate, canary, confirmation)

    if ending in ("raises",):
        with pytest.raises(RuntimeError):
            asyncio.run(go())
    elif ending in ("cancelled", "not-confirmed"):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(go())
    else:
        assert asyncio.run(go()) == ending
    assert not any(clicks)
    assert gate.state is TakeoverState.IDLE and gate.requested() is False
    assert "human_takeover_available" not in log and "human_takeover_requested" not in log


def test_a_previous_runs_state_never_leaks_into_the_next():
    gate, _, _ = _gate()
    gate.arm()
    gate.request()                               # left over (e.g. a crash before reset)

    async def canary(ready, takeover):
        return takeover.requested()

    async def confirmed():
        return None

    assert asyncio.run(run_with_takeover(gate, canary, confirmed)) is False


# --------------------------------------------------------------------- #
# The runner window's button
# --------------------------------------------------------------------- #

def _render_all(app):
    while not app._takeover_queue.empty():
        app._render_takeover(app._takeover_queue.get_nowait())


def test_the_button_is_enabled_only_while_the_gate_is_armed(tk_root):
    app = RunnerApp(root=tk_root)
    gate = HumanTakeoverGate(on_change=app._enqueue_takeover)
    app.bind_takeover(gate)
    assert app._takeover_button.instate(["disabled"]) and app._takeover_var.get() == ""
    gate.arm()
    _render_all(app)
    assert not app._takeover_button.instate(["disabled"])
    assert "Prendre la main" in app._takeover_var.get()
    app._on_takeover_clicked()
    assert app._takeover_button.instate(["disabled"])      # one click, one way
    assert gate.state is TakeoverState.REQUESTED
    gate.started()
    _render_all(app)
    text = app._takeover_var.get()
    assert app._takeover_button.instate(["disabled"])
    assert text == TAKEOVER_TEXT[TakeoverState.MANUAL]
    gate.reset()
    _render_all(app)
    assert app._takeover_button.instate(["disabled"]) and app._takeover_var.get() == ""


def test_the_manual_mode_text_says_what_she_may_and_may_not_do():
    text = TAKEOVER_TEXT[TakeoverState.MANUAL]
    for expected in ("l'agent n'agit plus", "les rubriques (ajouter, corriger, supprimer)",
                     "cliquer vous-même sur Enregistrer",
                     "Valider, Soumettre, Clôturer et GED restent bloqués", "confirmez dans l'application"):
        assert expected in text
    assert "Prendre la main" in TAKEOVER_TEXT[TakeoverState.ARMED]
    assert TAKEOVER_TEXT[TakeoverState.IDLE] == ""


def test_a_click_on_a_button_that_was_not_armed_is_refused(tk_root):
    app = RunnerApp(root=tk_root)
    gate = HumanTakeoverGate(on_change=app._enqueue_takeover)
    app.bind_takeover(gate)
    app._on_takeover_clicked()                  # e.g. a stale click
    assert gate.state is TakeoverState.IDLE
