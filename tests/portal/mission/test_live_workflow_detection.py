"""
Workflow detection on the LIVE SinAuto mission form, as captured
2026-12-28 (Mode Normal: sinauto.mamda-mcma.ma6.har; Garage Conventionne:
sinauto.mamda-mcma.ma.har -- structure only, no claim value).

The decision is the single read-only `input#modeReparation`, confirmed by
the supporting table and totals fields. `#RapportDetTable` alone decides
nothing: the Garage Conventionne form has it too. Anything ambiguous,
missing or extra fails closed with WorkflowIndeterminate.
"""

import copy

import pytest

from mcma.domain.enums import RepairWorkflow
from mcma.portal import mission
from mcma.portal.mission import (
    LIVE_WORKFLOW_JS,
    WorkflowIndeterminate,
    classify_live_workflow,
    detect_live_workflow,
)
from mission_test_support import FakePage, run_async

_MODE = {"readOnly": True, "disabled": False, "type": "text"}


def _facts(value, counts) -> dict:
    return {"modes": [dict(_MODE, value=value)], "counts": dict(counts)}


# The captured counts, per selector the detector reads.
NORMAL_COUNTS = {
    "table#RapportDetTable": 1, "input#MontantReparation": 1, "input#MontantTVA": 1,
    "input#MontantVetusteTotal": 1,
    "table#DevisDetTable": 0, "table#DevisDetTableVal": 0, "#blocDevisValide": 0, "input#DevisMontantTTC": 0,
}
GC_COUNTS = {
    "table#RapportDetTable": 1, "input#MontantReparation": 1, "input#MontantTVA": 1,
    "input#MontantVetusteTotal": 1,
    "table#DevisDetTable": 1, "table#DevisDetTableVal": 1, "#blocDevisValide": 1, "input#DevisMontantTTC": 1,
}
NORMAL = _facts("MODE NORMAL", NORMAL_COUNTS)
GC = _facts("GARAGE CONVENTIONNÉ", GC_COUNTS)


def test_the_captured_mode_normal_form_is_mode_normal():
    assert classify_live_workflow(NORMAL) is RepairWorkflow.MODE_NORMAL


def test_the_captured_garage_conventionne_form_is_garage_conventionne():
    assert classify_live_workflow(GC) is RepairWorkflow.GARAGE_CONVENTIONNE


def test_the_detector_reads_exactly_the_captured_selectors():
    assert set(mission.LIVE_COUNTED_SELECTORS) == set(NORMAL_COUNTS)
    assert mission.LIVE_MODE_FIELD == "input#modeReparation"  # the form also has div#modeReparation (same id)


def test_the_shared_table_alone_never_decides():
    """#RapportDetTable is on BOTH captured forms."""
    assert NORMAL_COUNTS["table#RapportDetTable"] == GC_COUNTS["table#RapportDetTable"] == 1
    no_label = {"modes": [], "counts": dict(NORMAL_COUNTS)}
    with pytest.raises(WorkflowIndeterminate):
        classify_live_workflow(no_label)


@pytest.mark.parametrize("value", ["MODE NORMAL", " mode normal ", "Mode  Normal"])
def test_the_mode_label_is_compared_after_normalization(value):
    assert classify_live_workflow(_facts(value, NORMAL_COUNTS)) is RepairWorkflow.MODE_NORMAL


def _mutate(base, fn):
    facts = copy.deepcopy(base)
    fn(facts)
    return facts


@pytest.mark.parametrize("facts, code", [
    (None, "LIVE_FORM_UNREADABLE"),
    ({"modes": "x", "counts": {}}, "LIVE_FORM_UNREADABLE"),
    (_mutate(NORMAL, lambda f: f["modes"].clear()), "MODE_FIELD_COUNT"),
    (_mutate(NORMAL, lambda f: f["modes"].append(dict(f["modes"][0]))), "MODE_FIELD_COUNT"),
    (_mutate(NORMAL, lambda f: f["modes"][0].update(readOnly=False)), "MODE_FIELD_NOT_READ_ONLY"),
    (_mutate(NORMAL, lambda f: f["modes"][0].update(disabled=True)), "MODE_FIELD_NOT_READ_ONLY"),
    (_mutate(NORMAL, lambda f: f["modes"][0].update(type="hidden")), "MODE_FIELD_NOT_READ_ONLY"),
    (_mutate(NORMAL, lambda f: f["modes"][0].update(value="")), "MODE_LABEL_UNKNOWN"),
    (_mutate(NORMAL, lambda f: f["modes"][0].update(value=None)), "MODE_LABEL_UNKNOWN"),
    (_mutate(NORMAL, lambda f: f["modes"][0].update(value="MODE NORMAL / GARAGE CONVENTIONNÉ")), "MODE_LABEL_UNKNOWN"),
    (_mutate(NORMAL, lambda f: f["modes"][0].update(value="NORMAL")), "MODE_LABEL_UNKNOWN"),
    (_mutate(NORMAL, lambda f: f["counts"].update({"table#RapportDetTable": 0})), "SUPPORTING_FIELDS"),
    (_mutate(NORMAL, lambda f: f["counts"].update({"table#RapportDetTable": 2})), "SUPPORTING_FIELDS"),
    (_mutate(NORMAL, lambda f: f["counts"].update({"input#MontantReparation": 0})), "SUPPORTING_FIELDS"),
    (_mutate(NORMAL, lambda f: f["counts"].update({"input#MontantTVA": 0})), "SUPPORTING_FIELDS"),
    (_mutate(NORMAL, lambda f: f["counts"].update({"input#MontantVetusteTotal": 0})), "SUPPORTING_FIELDS"),
    (_mutate(NORMAL, lambda f: f["counts"].pop("input#MontantTVA")), "SUPPORTING_FIELDS"),
    (_mutate(NORMAL, lambda f: f["counts"].update({"table#DevisDetTableVal": 1})), "CONFLICTING_MARKERS"),
    (_mutate(NORMAL, lambda f: f["counts"].update({"#blocDevisValide": 1})), "CONFLICTING_MARKERS"),
    (_mutate(NORMAL, lambda f: f["counts"].update({"table#DevisDetTable": 1})), "CONFLICTING_MARKERS"),
    (_mutate(NORMAL, lambda f: f["counts"].update({"input#DevisMontantTTC": 1})), "CONFLICTING_MARKERS"),
    # a Garage Conventionne label without its own tables is not trusted either
    (_mutate(GC, lambda f: f["counts"].update({"table#DevisDetTableVal": 0})), "CONFLICTING_MARKERS"),
    (_mutate(GC, lambda f: f["counts"].update({"#blocDevisValide": 2})), "CONFLICTING_MARKERS"),
    # the Mode Normal label on the Garage Conventionne form (and the reverse)
    (_mutate(GC, lambda f: f["modes"][0].update(value="MODE NORMAL")), "CONFLICTING_MARKERS"),
    (_mutate(NORMAL, lambda f: f["modes"][0].update(value="GARAGE CONVENTIONNÉ")), "CONFLICTING_MARKERS"),
], ids=lambda x: x if isinstance(x, str) else None)
def test_anything_ambiguous_missing_or_extra_fails_closed(facts, code):
    with pytest.raises(WorkflowIndeterminate) as exc_info:
        classify_live_workflow(facts)
    assert exc_info.value.reason == code


def test_detect_live_workflow_passes_its_selectors_to_one_script():
    page = FakePage(evaluate_results=[NORMAL])
    assert run_async(detect_live_workflow(page)) is RepairWorkflow.MODE_NORMAL
    script, arg = page.evaluate_calls[0]
    assert script is LIVE_WORKFLOW_JS
    assert arg == {"mode": "input#modeReparation", "counted": list(mission.LIVE_COUNTED_SELECTORS)}


def test_vehreparei_is_never_a_live_marker():
    """#VehRepareI sits in the shared header of both workflows."""
    assert "VehRepareI" not in LIVE_WORKFLOW_JS
    assert not any("VehRepareI" in s for s in mission.LIVE_COUNTED_SELECTORS)
