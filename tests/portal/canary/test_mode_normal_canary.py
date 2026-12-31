"""The supervised Mode Normal golden canary, end to end against fakes.

No real browser and no network: canary_replay_support's fake browser sends
every request -- including the canary's own DRY_RUN lookup and saved-row
reads and the portal's row save -- through the REAL shared guard, and its
in-memory portal records what it received. The real-Chromium version of
these scenarios is test_canary_isolated_browser.py.

All dossier data is synthetic (the redacted 8,000 MAD shape)."""

import asyncio
import copy
import inspect
from decimal import Decimal

import pytest

import canary_replay_support as replay
from mcma.domain.enums import FormFieldSelector, RepairWorkflow
from mcma.core.money import Money
from mcma.domain.values import FormFieldIntent, RubriqueId
from mcma.mapping.wexia import parse_wexia
from mcma.planning.plan import build_mission_normal_plan
from mcma.portal import mode_normal_canary as canary_module
from mcma.portal.browser import launch_browser
from mcma.portal.identity import ExpectedIdentity
from mcma.portal.mode_normal_canary import (
    CanaryAbort,
    canary_precondition_refusal,
    parse_portal_amount,
    reconcile_saved_rows,
    run_mode_normal_golden_canary,
    saved_totals_refusal,
)
from mcma.portal.mode_normal_live import ID_RUBRIQUE_SELECTOR, MONTANT_HT_SELECTOR, TAXE_SELECTOR, ModeNormalLiveDriver
from mcma.portal.sinauto_mission_read import INERT_SEARCH_HTML, SavedRow, parse_saved_rows
from mcma.portal.writer import PortalRowIntent, WriterPlanData, require_mcma_writer_account

PLAN_ROWS = [("3", "5000.00", "0"), ("7", "1200.00", "240.00"), ("12", "600.00", "120.00"), ("16", "840.00", "0")]


# --------------------------------------------------------------------- #
# Synthetic plan (redacted 8,000 MAD shape)
# --------------------------------------------------------------------- #


def _payload(*, claim_reference=replay.CLAIM_REF):
    lines = [
        {"item_type": "part", "item_name": "Porte avant gauche", "part_type": "recuperation",
         "is_original": False, "subtotal": "5000.00"},
        {"item_type": "part", "item_name": "Apprêt", "part_type": "recuperation",
         "is_original": False, "subtotal": "840.00"},
        {"item_type": "labor", "item_name": "Main d'oeuvre carrosserie", "operation_type": "carrosserie",
         "subtotal": "1200.00"},
        {"item_type": "labor", "item_name": "Main d'oeuvre peinture", "operation_type": "peinture",
         "subtotal": "600.00"},
    ]
    extraction = {"numero_dossier": replay.MISSION_REF}
    if claim_reference is not None:
        extraction["numero_sinistre"] = claim_reference
    return {
        "vehicule": {"license_plate": replay.DOSSIER_PLATE},
        "dossier": {"mission_type": "normal", "incident_description": "MODE NORMAL",
                    "id_sinistre": replay.ID_SINISTRE, "is_reform": False},
        "chiffrages": [{
            "status": "approved", "scenario_type": "repair", "lignes_pieces": lines,
            "total_parts_cost": "5840.00", "total_labor_cost": "1800.00",
            "total_cost": "7640.00", "tax_amount": "360.00", "final_cost": "8000.00",
        }],
        "observations_expert": {"rapport_extractions": [extraction]},
    }


def _plan(**kw):
    plan = build_mission_normal_plan(parse_wexia(_payload(**kw)))
    assert plan.is_writeable and [s.rubrique_id.value for s in plan.steps] == ["3", "7", "12", "16"]
    return plan


def _writer_plan(plan=None, *, form_fields=(), workflow=RepairWorkflow.MODE_NORMAL, steps=None):
    plan = plan or _plan()
    return WriterPlanData(
        repair_workflow=workflow,
        row_intents=tuple(
            PortalRowIntent(rubrique_id=s.rubrique_id, ht=s.ht, tva=s.tva, vetuste=s.vetuste)
            for s in (steps if steps is not None else plan.steps)
        ),
        form_field_intents=tuple(form_fields),
    )


def _expected_identity(plan=None):
    plan = plan or _plan()
    e = plan.expected_identity
    return ExpectedIdentity(registration=e.registration, insurer_reference=e.insurer_reference,
                            id_sinistre=e.id_sinistre, mission_reference=e.mission_reference,
                            claim_reference=e.claim_reference)


class FakePermit:
    def __init__(self, account_id="acct-mcma-oujda"):
        self.account_id = account_id
        self.valid = True
        self.checks = 0

    async def assert_valid(self):
        self.checks += 1
        if not self.valid:
            raise RuntimeError("permit invalid")


def _run(harness, *, plan=None, writer_plan=None, permit=None, account="acct-mcma-oujda",
         evidence=None, close_on_ready=True, expected=None, takeover=None):
    plan = plan or _plan()
    writer_plan = writer_plan or _writer_plan(plan)
    permit = permit or FakePermit(account)
    ready_calls: list = []

    async def _on_ready():
        ready_calls.append(True)
        if close_on_ready:
            harness.page.employee_closes()

    collected = evidence if evidence is not None else []

    async def go():
        return await run_mode_normal_golden_canary(
            {"cookies": [], "origins": []},
            expected_identity=expected or _expected_identity(plan), writer_plan=writer_plan,
            writer_account=require_mcma_writer_account(account, entity="MCMA", active=True),
            permit=permit, on_ready_for_review=_on_ready, on_evidence=collected.append,
            launcher=harness.launcher, driver_factory=replay.FakeDriver,
            abort_hold_seconds=0.01, readback_attempts=2, readback_interval_ms=0, takeover=takeover,
        )

    outcome = asyncio.run(go())
    return outcome, ready_calls, collected


def _row_mutations(page):
    return [c for c in page.calls if c not in ("calc", "recalculate")]


def _saved(portal):
    return [(r["IdRubrique"], Decimal(r["MontantHT"]), Decimal(r["Taxe"])) for r in portal.saved]


def _assert_guarded(harness):
    """No request was ever continued: the guard fetched every admitted one."""
    assert "continue" not in harness.route_outcomes()


# --------------------------------------------------------------------- #
# Success: the redacted 8,000 MAD scenario
# --------------------------------------------------------------------- #


def test_redacted_8000_scenario_reaches_ready_for_human_review():
    harness = replay.Harness()
    evidence: list = []
    outcome, ready, _ = _run(harness, evidence=evidence)

    assert outcome == "READY_FOR_HUMAN_REVIEW"
    assert ready == [True]
    assert harness.launches == [False]  # visible browser
    assert _saved(harness.portal) == [(r, Decimal(h), Decimal(t)) for r, h, t in PLAN_ROWS]
    received = harness.portal.received
    # the DRY_RUN lookup, step for step, before anything else
    assert received[:4] == [("GET", replay.SEARCH_PAGE), ("POST", replay.SEARCH),
                            ("GET", replay.OPEN), ("GET", replay.INDEX)]
    assert len(harness.portal.writes()) == 4
    options = harness.context.options
    assert options["accept_downloads"] is False and options["service_workers"] == "block"
    assert "proxy" not in options and "ignore_https_errors" not in options
    assert evidence[-1]["outcome"] == "READY_FOR_HUMAN_REVIEW" and evidence[-1]["rows_written"] == 4
    records = evidence[-1]["records"]
    creates = [r for r in records if r["reason"] == "ROW_CREATE"]
    assert [r["row_index"] for r in creates] == [0, 1, 2, 3]
    assert all(r["decision"] == "ALLOW" and r["path"] == replay.SAVE and r["status"] == 200 for r in creates)
    assert all(set(r["body_field_names"]) == set(replay.CREATE_FIELDS) for r in creates)
    dropdowns = [r for r in records if r["reason"] == "RUBRIQUE_LIST_READ"]
    assert len(dropdowns) == 4 and all(r["status"] == 200 and r["phase"] == "MISSION" for r in dropdowns)
    # every saved row is the one this run created, under the id the portal named
    assert [r["IdRapportDefDet"] for r in harness.portal.saved] == ["900", "901", "902", "903"]
    assert not [r for r in records if r["decision"] != "ALLOW" and r["phase"] != "REVIEW"]
    _assert_guarded(harness)


def test_the_search_landing_page_reaches_the_browser_inert_and_the_index_does_not():
    harness = replay.Harness()
    _run(harness)
    served = {r.request.url: r.fulfilled for r in harness.context.routes if r.outcome == "fulfill"}
    assert served[replay.ORIGIN + replay.SEARCH_PAGE] == (200, {"content-type": "text/html; charset=utf-8"},
                                                          INERT_SEARCH_HTML)
    assert served[replay.ORIGIN + replay.INDEX][2] != INERT_SEARCH_HTML  # the real page, scripts and all


def test_golden_row_sequence_is_used_exactly_and_zero_tax_is_not_typed():
    harness = replay.Harness()
    _run(harness)
    expected = []
    for rubrique, ht, tva in PLAN_ROWS:
        expected += ["veh", "ajouter", ("select", ID_RUBRIQUE_SELECTOR, rubrique), ("fill", MONTANT_HT_SELECTOR, ht)]
        if tva != "0":
            expected.append(("fill", TAXE_SELECTOR, tva))
        expected.append("checkmark")
    assert _row_mutations(harness.page) == expected
    assert harness.page.calls[-2:] == ["calc", "recalculate"]


def test_the_fill_starts_only_from_an_empty_repair_table():
    """Even a row exactly as planned: the fill never builds on rows it did
    not create itself."""
    harness = replay.Harness(lambda page: page.portal.saved.append(replay.saved_row(1, "3", "5000", "0")))
    outcome, _, evidence = _run(harness)
    assert outcome == "WRITE_ABORTED" and evidence[-1]["reason"] == "REPAIR_TABLE_NOT_EMPTY"
    assert harness.page.calls == [] and harness.portal.writes() == []


def test_approved_header_fields_are_filled_and_read_back():
    plan = _plan()
    field = FormFieldIntent(FormFieldSelector.KILOMETRAGE, "85000",
                            (RepairWorkflow.MODE_NORMAL, RepairWorkflow.GARAGE_CONVENTIONNE))
    harness = replay.Harness()
    outcome, _, _ = _run(harness, plan=plan, writer_plan=_writer_plan(plan, form_fields=(field,)))
    assert outcome == "READY_FOR_HUMAN_REVIEW"
    assert ("fill", "#Kilometrage", "85000") in harness.page.calls


def test_locked_quote_date_stops_before_any_rubrique_save():
    field = FormFieldIntent(FormFieldSelector.DATE_DEVIS, "09/12/2026", (RepairWorkflow.MODE_NORMAL,))
    harness = replay.Harness(lambda page: page.locked_header_inputs.add("#DateDevis"))
    outcome, _, evidence = _run(harness, writer_plan=_writer_plan(form_fields=(field,)))
    assert outcome == "WRITE_ABORTED"
    assert evidence[-1]["reason"] == "FIELD_NOT_EDITABLE"
    assert harness.portal.writes() == []


# --------------------------------------------------------------------- #
# A wrong, ambiguous or unconfirmed mission: IDENTITY_FAILED, zero writes
# --------------------------------------------------------------------- #


def _ambiguous(page):
    page.portal.search_rows.append(replay.matching_row(IdSinistre="4810999", IdMission="5199999"))


@pytest.mark.parametrize("configure,reason", [
    (_ambiguous, "AMBIGUOUS_CANDIDATES"),
    (lambda page: page.portal.search_rows.clear(), "NO_MATCHING_CANDIDATE"),
    (lambda page: page.portal.search_rows.__setitem__(0, replay.matching_row(Matricule="11111-B-01")),
     "NO_MATCHING_CANDIDATE"),
    (lambda page: page.portal.search_rows.append(replay.matching_row(IdMission="5199999", ReferenceCie="SIN-X")),
     "CONFLICTING_CANDIDATES"),
    (lambda page: page.portal.form.update({"id_mission": "5199999"}), "FORM_MISSION_MISMATCH"),
    (lambda page: page.portal.form.update({"id_sinistre": "4810999"}), "FORM_SINISTRE_MISMATCH"),
    (lambda page: page.portal.form.update({"reference_mission": "MCMTEST00999"}), "FORM_MISSION_REFERENCE_MISMATCH"),
    (lambda page: page.portal.form.update({"matricule": "22222-B-2"}), "FORM_PLATE_MISMATCH"),
    (lambda page: setattr(page, "form_loads_by_script", False), "FORM_LOAD_NOT_OBSERVED"),
    (lambda page: page.portal.form.pop("matricule"), "FORM_FIELD_MISSING_OR_DUPLICATED"),
])
def test_a_wrong_or_ambiguous_mission_ends_identity_failed_with_zero_writes(configure, reason):
    harness = replay.Harness(configure)
    outcome, ready, evidence = _run(harness)
    assert outcome == "IDENTITY_FAILED"
    assert evidence[-1]["reason"] == reason
    assert ready == []
    assert harness.page.calls == []
    assert harness.portal.writes() == []
    assert evidence[-1]["rows_written"] == 0
    _assert_guarded(harness)


def test_an_ambiguous_search_never_opens_any_mission():
    harness = replay.Harness(_ambiguous)
    _run(harness)
    assert harness.portal.received == [("GET", replay.SEARCH_PAGE), ("POST", replay.SEARCH)]


def _live_form(base, **change):
    form = copy.deepcopy(base)
    if "value" in change:
        form["modes"][0]["value"] = change.pop("value")
    if change.pop("no_label", False):
        form["modes"] = []
    if change.pop("two_labels", False):
        form["modes"].append(dict(form["modes"][0]))
    if "editable" in change:
        form["modes"][0]["readOnly"] = not change.pop("editable")
    form["counts"].update(change.pop("counts", {}))
    assert not change
    return form


@pytest.mark.parametrize("form,reason", [
    (replay.LIVE_GC_FORM, "WORKFLOW_NOT_MODE_NORMAL"),
    # the table alone is on both forms: no label, no decision
    (_live_form(replay.LIVE_NORMAL_FORM, no_label=True), "WORKFLOW_INDETERMINATE_MODE_FIELD_COUNT"),
    (_live_form(replay.LIVE_NORMAL_FORM, two_labels=True), "WORKFLOW_INDETERMINATE_MODE_FIELD_COUNT"),
    (_live_form(replay.LIVE_NORMAL_FORM, editable=True), "WORKFLOW_INDETERMINATE_MODE_FIELD_NOT_READ_ONLY"),
    (_live_form(replay.LIVE_NORMAL_FORM, value="AUTRE MODE"), "WORKFLOW_INDETERMINATE_MODE_LABEL_UNKNOWN"),
    (_live_form(replay.LIVE_NORMAL_FORM, counts={"table#RapportDetTable": 0}),
     "WORKFLOW_INDETERMINATE_SUPPORTING_FIELDS"),
    (_live_form(replay.LIVE_NORMAL_FORM, counts={"input#MontantReparation": 0}),
     "WORKFLOW_INDETERMINATE_SUPPORTING_FIELDS"),
    (_live_form(replay.LIVE_NORMAL_FORM, counts={"table#DevisDetTableVal": 1, "#blocDevisValide": 1}),
     "WORKFLOW_INDETERMINATE_CONFLICTING_MARKERS"),
    (_live_form(replay.LIVE_GC_FORM, value="MODE NORMAL"), "WORKFLOW_INDETERMINATE_CONFLICTING_MARKERS"),
], ids=["garage-conventionne", "no-label-table-only", "two-labels", "editable-label", "unknown-label",
        "no-table", "no-totals", "devis-tables-present", "normal-label-on-gc-form"])
def test_a_mission_that_is_not_plainly_mode_normal_ends_identity_failed_with_zero_writes(form, reason):
    harness = replay.Harness(lambda page: setattr(page, "workflow", copy.deepcopy(form)))
    outcome, ready, evidence = _run(harness)
    assert outcome == "IDENTITY_FAILED"
    assert evidence[-1]["reason"] == reason
    assert ready == []
    assert harness.page.calls == [] and harness.portal.writes() == []
    assert not [r for r in evidence[-1]["records"] if r["reason"] in ("ROW_CREATE", "RUBRIQUE_LIST_READ")]


@pytest.mark.parametrize("step,reply,reason", [
    (("GET", replay.OPEN), replay.redirect("/SinAuto_MCMA/login"), "UNEXPECTED_REDIRECT"),
    (("GET", replay.OPEN), replay.redirect(replay.INDEX, 301), "UNEXPECTED_REDIRECT"),
    (("GET", replay.SEARCH_PAGE), replay.redirect("/SinAuto_MCMA/login"), "UNEXPECTED_REDIRECT"),
    (("POST", replay.SEARCH), replay.redirect("/SinAuto_MCMA/login", 307), "UNEXPECTED_REDIRECT"),
    (("GET", replay.INDEX), replay.redirect("/SinAuto_MCMA/login"), "UNEXPECTED_REDIRECT"),
])
def test_an_unexpected_redirect_in_the_lookup_is_refused_before_the_hop(step, reply, reason):
    harness = replay.Harness(lambda page: page.portal.overrides.update({step: reply}))
    outcome, _, evidence = _run(harness)
    assert outcome == "WRITE_ABORTED"
    assert evidence[-1]["reason"] == reason
    assert ("GET", "/SinAuto_MCMA/login") not in harness.portal.received
    assert harness.page.calls == [] and harness.portal.writes() == []
    _assert_guarded(harness)


def test_the_index_pages_known_background_requests_are_blocked_but_not_fatal_during_its_initialization():
    harness = replay.Harness(lambda page: setattr(page, "index_background", True))
    outcome, _, evidence = _run(harness)
    assert outcome == "READY_FOR_HUMAN_REVIEW"
    background = {("POST", "/SinAuto_MCMA/expertise/gestionExpert/listeMissionExpert"),
                  ("GET", "/SinAuto_MCMA/expertise/notification/ged"),
                  ("GET", "/SinAuto_MCMA/expertise/notification/alerte")}
    assert not background & set(harness.portal.received)  # none was sent
    denied = [(r["method"], r["path"]) for r in evidence[-1]["records"] if r["reason"] == "INDEX_INIT_BACKGROUND_DENIED"]
    assert set(denied) == background and all(
        r["decision"] == "DENY" and r["phase"] == "SEARCH"
        for r in evidence[-1]["records"] if r["reason"] == "INDEX_INIT_BACKGROUND_DENIED")
    assert len(harness.portal.writes()) == 4


def test_a_form_load_the_portal_refuses_ends_identity_failed_before_any_fill():
    def configure(page):
        page.portal.overrides[("POST", f"/SinAuto_MCMA/expertise/gestionExpert/getMission/idMission/{replay.ID_MISSION}")] = (
            500, {"content-type": "text/html"}, "error")
    harness = replay.Harness(configure)
    outcome, _, evidence = _run(harness)
    assert outcome == "IDENTITY_FAILED"
    assert evidence[-1]["reason"] == "FORM_LOAD_NOT_OBSERVED"
    assert harness.page.calls == [] and harness.portal.writes() == []


def test_an_unreviewed_request_while_the_mission_page_loads_aborts_with_zero_writes():
    harness = replay.Harness(lambda page: setattr(page, "extra_index_xhr", True))
    outcome, _, evidence = _run(harness)
    assert outcome == "WRITE_ABORTED"
    assert evidence[-1]["reason"] == "NETWORK_VIOLATION"
    assert harness.page.calls == [] and harness.portal.writes() == []
    assert ("POST", "/SinAuto_MCMA/expertise/notification/count") not in harness.portal.received


# --------------------------------------------------------------------- #
# Existing saved rows, reconciled by IdRubrique before any mutation
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("rows", [
    [replay.saved_row(1, "3", "5000", "0"), replay.saved_row(2, "3", "5000", "0")],
    [replay.saved_row(1, "1", "100", "20")],
    [replay.saved_row(1, "7", "999", "240")],
    [replay.saved_row(1, "7", "1200", "240", vetuste="50")],
])
def test_any_existing_saved_row_aborts_before_any_mutation(rows):
    harness = replay.Harness(lambda page: page.portal.saved.extend(rows))
    outcome, _, evidence = _run(harness)
    assert outcome == "WRITE_ABORTED"
    assert evidence[-1]["reason"] == "REPAIR_TABLE_NOT_EMPTY"
    assert harness.page.calls == [] and harness.portal.writes() == []


@pytest.mark.parametrize("body", ['{"data": []}', "not json", '{"aaData": [{"IdRubrique": "3"}]}',
                                  '{"aaData": [{"IdRapportDefDet": "1", "IdRubrique": "3", "MontantHT": 5000.5,'
                                  ' "Taxe": "0", "MontantTTC": "5000.5", "MontantVetuste": "0"}]}'])
def test_unreadable_saved_rows_abort_before_any_mutation(body):
    harness = replay.Harness(lambda page: setattr(page.portal, "saved_rows_body", body))
    outcome, _, evidence = _run(harness)
    assert outcome == "WRITE_ABORTED"
    assert evidence[-1]["reason"] == "SAVED_ROWS_UNREADABLE"
    assert harness.portal.writes() == []


# --------------------------------------------------------------------- #
# Fail closed after mutation -- never READY
# --------------------------------------------------------------------- #


def _aborted(harness, **kw):
    outcome, ready, evidence = _run(harness, close_on_ready=True, **kw)
    assert outcome == "WRITE_ABORTED"
    assert ready == []
    assert evidence[-1]["outcome"] == "WRITE_ABORTED"
    return evidence[-1]


def test_a_saved_amount_that_differs_from_the_plan_aborts_and_stops_writing():
    harness = replay.Harness(lambda page: page.portal.store_override.update({"7": {"MontantHT": "1300.0000",
                                                                                  "MontantTTC": "1540.0000"}}))
    ev = _aborted(harness)
    assert ev["reason"] == "READBACK_SAVED_ROW_MISMATCH"
    assert len(harness.portal.writes()) == 2  # rows 3 and 7 only
    assert "calc" not in harness.page.calls


def test_a_save_that_lands_under_another_rubrique_aborts():
    harness = replay.Harness(lambda page: page.portal.store_override.update({"12": {"IdRubrique": "11"}}))
    assert _aborted(harness)["reason"] == "READBACK_UNEXPECTED_SAVED_ROW"
    assert len(harness.portal.writes()) == 3


def test_a_previously_saved_row_that_changes_during_a_save_aborts():
    def on_save(portal):
        if len(portal.saved) == 2:
            portal.saved[0]["IdRapportDefDet"] = "777"  # row 3 replaced under another id
    harness = replay.Harness(lambda page: setattr(page.portal, "on_save", on_save))
    assert _aborted(harness)["reason"] == "READBACK_ROW_SET_CHANGED"
    assert len(harness.portal.writes()) == 2


def test_row_that_never_persists_aborts():
    harness = replay.Harness(lambda page: setattr(page.portal, "drop_save", True))
    assert _aborted(harness)["reason"] == "READBACK_ROW_NOT_PERSISTED"
    assert len(harness.portal.writes()) == 1


def test_a_second_create_for_one_row_is_blocked_before_it_is_sent():
    harness = replay.Harness(lambda page: setattr(page, "save_requests", 2))
    ev = _aborted(harness)
    assert ev["reason"] == "NETWORK_VIOLATION"
    assert any(r["reason"] == "WINDOW_CAP" for r in ev["records"])
    assert len(harness.portal.writes()) == 1


# --------------------------------------------------------------------- #
# Each create bound to the verified mission and the planned row
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("overrides,reason", [
    ({"IdMission": "5199999"}, "ROW_CREATE_MISSION"),
    ({"IdRubrique": "8"}, "ROW_CREATE_RUBRIQUE"),
    ({"LibRubrique": "MAIN D'OEUVRE MECANIQUE"}, "ROW_CREATE_LABEL"),
    ({"MontantHT": "5001.00"}, "ROW_CREATE_AMOUNT"),
    ({"MontantTTC": "5000.01"}, "ROW_CREATE_AMOUNT"),
    ({"MontantHT": "5 000,00"}, "ROW_CREATE_AMOUNT"),
    ({"Taxe": "1.00"}, "ROW_CREATE_AMOUNT"),
    ({"MontantVetuste": "10"}, "ROW_CREATE_VETUSTE"),
    ({"IdRapportDefDet": "900"}, "ROW_CREATE_NOT_NEW"),
    ({"edit": "1"}, "ROW_CREATE_FIELDS"),
    ({"MontantChargeMutuelle": "1"}, "WINDOW_NOT_ROW_CREATE"),
    ({"delete": None}, "WINDOW_NOT_ROW_CREATE"),
], ids=["other-mission", "other-rubrique", "other-label", "ht", "ttc", "formatted-ht", "taxe", "vetuste",
        "existing-row-id", "edit-flag", "charge-field", "missing-field"])
def test_a_create_that_is_not_exactly_the_planned_row_is_never_sent(overrides, reason):
    harness = replay.Harness(lambda page: page.create_body_overrides.update(overrides))
    ev = _aborted(harness)
    assert ev["reason"] == "NETWORK_VIOLATION"
    assert any(r["reason"] == reason and r["decision"] == "DENY" for r in ev["records"])
    assert harness.portal.writes() == []
    assert ev["rows_written"] == 0


@pytest.mark.parametrize("reply,status,reason", [
    ({"isError": True, "statut": "error"}, 200, "READBACK_ROW_CREATE_REJECTED"),
    ({"statut": "failure"}, 200, "READBACK_ROW_CREATE_REJECTED"),
    ({"IdRapportDefDet": ""}, 200, "READBACK_ROW_CREATE_RESPONSE_UNREADABLE"),
    ({}, 500, "READBACK_ROW_CREATE_REJECTED"),
], ids=["is-error", "not-success", "no-row-id", "http-500"])
def test_a_create_the_portal_does_not_confirm_stops_the_fill(reply, status, reason):
    def configure(page):
        page.portal.create_reply.update(reply)
        page.portal.create_status = status
    harness = replay.Harness(configure)
    assert _aborted(harness)["reason"] == reason
    assert len(harness.portal.writes()) == 1


def test_a_returned_row_id_that_is_not_the_saved_row_stops_the_fill():
    harness = replay.Harness(lambda page: page.portal.create_reply.update({"IdRapportDefDet": "123"}))
    assert _aborted(harness)["reason"] == "READBACK_ROW_ID_MISMATCH"
    assert len(harness.portal.writes()) == 1


def test_the_checkmark_is_clicked_once_and_the_js_click_only_when_the_column_click_sent_nothing():
    harness = replay.Harness(lambda page: setattr(page, "checkmark_column_works", False))
    outcome, _, _ = _run(harness)
    assert outcome == "READY_FOR_HUMAN_REVIEW"
    assert harness.page.calls.count("checkmark") == 4 and harness.page.calls.count("checkmark_js") == 4
    assert len(harness.portal.writes()) == 4
    working = replay.Harness()
    _run(working)
    assert "checkmark_js" not in working.page.calls  # never both


def test_a_second_dropdown_read_for_one_row_is_a_violation():
    harness = replay.Harness(lambda page: setattr(page, "dropdown_requests", 2))
    ev = _aborted(harness)
    assert ev["reason"] == "NETWORK_VIOLATION"
    assert harness.portal.writes() == []


@pytest.mark.parametrize("request_", [
    ("POST", replay.UPDATE), ("POST", replay.DELETE),
    ("POST", "/SinAuto_MCMA/expertise/gestionExpert/expertEnregistrerMission"),
    ("POST", "/SinAuto_MCMA/expertise/gestionExpert/expertCloturerMission"),
    ("POST", "/SinAuto_MCMA/expertise/gestionExpert/soumettreMission"),
    ("POST", "/SinAuto_MCMA/expertise/gestionExpert/validerRapport"),
    ("POST", "/SinAuto_MCMA/expertise/ged/ajouterDocument"),
], ids=["update", "delete", "enregistrer", "cloturer", "soumettre", "valider", "ged"])
def test_row_edits_deletes_and_final_actions_are_never_sent(request_):
    harness = replay.Harness(lambda page: page.page_requests.append(request_))
    ev = _aborted(harness)
    assert ev["reason"] == "NETWORK_VIOLATION"
    assert request_ not in harness.portal.received
    assert harness.portal.writes() == []


def test_request_outside_the_row_window_aborts():
    harness = replay.Harness(lambda page: setattr(page, "ajouter_request", True))
    ev = _aborted(harness)
    assert ev["reason"] == "NETWORK_VIOLATION"
    assert any(r["reason"] == "XHR_OUTSIDE_WINDOW" for r in ev["records"])
    assert "checkmark" not in harness.page.calls
    assert harness.portal.writes() == []


def test_native_calculation_gets_no_network_window():
    harness = replay.Harness(lambda page: setattr(page, "calc_request", True))
    ev = _aborted(harness)
    assert ev["reason"] == "NETWORK_VIOLATION"
    assert ev["rows_written"] == 4


def test_missing_native_calculation_function_aborts_without_triggering():
    harness = replay.Harness(lambda page: setattr(page, "missing_calc", ["CalculerMontantTTC"]))
    assert _aborted(harness)["reason"] == "NATIVE_CALCULATION_MISSING"
    assert "calc" not in harness.page.calls


def test_sinauto_recalculates_the_charges_after_the_last_reload_and_the_header_fields():
    plan = _plan()
    field = FormFieldIntent(FormFieldSelector.KILOMETRAGE, "85000",
                            (RepairWorkflow.MODE_NORMAL, RepairWorkflow.GARAGE_CONVENTIONNE))
    harness = replay.Harness()
    outcome, ready, _ = _run(harness, plan=plan, writer_plan=_writer_plan(plan, form_fields=(field,)))
    assert outcome == "READY_FOR_HUMAN_REVIEW" and ready == [True]
    calls = harness.page.calls
    assert calls.count("recalculate") == 1
    last_checkmark = max(i for i, c in enumerate(calls) if c == "checkmark")
    last_fill = max(i for i, c in enumerate(calls) if isinstance(c, tuple) and c[0] == "fill")
    assert calls.index("recalculate") > max(last_checkmark, last_fill, calls.index("calc"))


def test_the_missing_native_recalculation_stops_before_review():
    harness = replay.Harness(lambda page: setattr(page, "missing_calc", ["ChangeTvaRecup"]))
    ev = _aborted(harness)
    assert ev["reason"] == "CHARGE_RECALC_MISSING"
    assert "recalculate" not in harness.page.calls


def test_a_failing_native_recalculation_stops_before_review():
    harness = replay.Harness(lambda page: setattr(page, "recalc_ok", False))
    assert _aborted(harness)["reason"] == "CHARGE_RECALC_FAILED"


def _charges(mutuelle, societaire, remise=".0000", reparation=None):
    return lambda ttc: {"mutuelle": mutuelle(ttc) if callable(mutuelle) else mutuelle,
                        "societaire": societaire(ttc) if callable(societaire) else societaire,
                        "remise": remise, "reparation": f"{ttc:f}" if reparation is None else reparation}


@pytest.mark.parametrize("charges", [
    _charges(lambda ttc: f"{ttc:f}", "0"),                                  # 0 % responsibility
    _charges("0", lambda ttc: f"{ttc:f}"),                                   # 100 %: Charge mutuelle = 0
    _charges(lambda ttc: f"{ttc / 2:f}", lambda ttc: f"{ttc / 2:f}"),        # 50 %
    _charges("0", lambda ttc: f"{ttc:f}", remise="100"),                     # mutuelle floored at 0
    _charges(lambda ttc: f"{ttc - 100:f}", "100", remise=".0000"),
    _charges(lambda ttc: f"{ttc / 2 + Decimal('0.0000000000002'):f}",       # a JS float's last digit
             lambda ttc: f"{ttc / 2 - Decimal('0.0000000000002'):f}"),
], ids=["part-0", "part-100-mutuelle-0", "part-50", "mutuelle-floored", "split", "float-noise"])
def test_sinauto_charge_results_that_reconcile_reach_review(charges):
    harness = replay.Harness(lambda page: setattr(page, "charges_override", charges))
    outcome, ready, evidence = _run(harness)
    assert outcome == "READY_FOR_HUMAN_REVIEW", evidence[-1]["reason"]
    assert ready == [True]


@pytest.mark.parametrize("charges,reason", [
    (_charges(None, "0"), "CHARGE_SPLIT_UNREADABLE"),
    (_charges("-5", "0"), "CHARGE_SPLIT_UNREADABLE"),
    (_charges("abc", "0"), "CHARGE_SPLIT_UNREADABLE"),
    (_charges(lambda ttc: f"{ttc:f}", "0", remise=None), "CHARGE_SPLIT_UNREADABLE"),
    # still the form's own values: SinAuto did not recalculate on the final totals
    (_charges(".0000", ".0000", reparation=".0000"), "CHARGE_SPLIT_BASE_MISMATCH"),
    (_charges(".0000", ".0000"), "CHARGE_SPLIT_INCONSISTENT"),
    (_charges("100", "100"), "CHARGE_SPLIT_INCONSISTENT"),
    (_charges(lambda ttc: f"{ttc:f}", "1"), "CHARGE_SPLIT_INCONSISTENT"),
    (_charges("0", "1"), "CHARGE_SPLIT_INCONSISTENT"),
], ids=["no-mutuelle", "negative", "not-a-number", "no-remise", "not-recalculated-base", "not-recalculated",
        "does-not-add-up", "one-too-many", "mutuelle-0-without-cover"])
def test_charge_results_that_do_not_reconcile_stop_before_review(charges, reason):
    harness = replay.Harness(lambda page: setattr(page, "charges_override", charges))
    assert _aborted(harness)["reason"] == reason


def test_charge_results_that_change_between_reads_stop_before_review():
    harness = replay.Harness(lambda page: setattr(page, "charges_override", [
        _charges(lambda ttc: f"{ttc:f}", "0"), _charges("0", lambda ttc: f"{ttc:f}")]))
    assert _aborted(harness)["reason"] == "CHARGE_SPLIT_UNSTABLE"


@pytest.mark.parametrize("totals,reason", [
    ({"total_tva": "400,00", "total_ttc": "8 000,00"}, "SUMMARY_TVA_MISMATCH"),
    ({"total_tva": "360,00", "total_ttc": "8 040,00"}, "SUMMARY_TTC_MISMATCH"),
    ({"total_tva": None, "total_ttc": "8 000,00"}, "SUMMARY_TVA_MISMATCH"),
])
def test_summary_that_does_not_reconcile_aborts(totals, reason):
    harness = replay.Harness(lambda page: setattr(page, "totals_override", totals))
    assert _aborted(harness)["reason"] == reason


def test_identity_that_changes_mid_run_aborts_before_the_next_mutation():
    async def swap(page):
        if page.calls.count("checkmark") == 1:
            page.dom_form["id_mission"] = "5199999"
    harness = replay.Harness(lambda page: setattr(page, "on_checkmark", swap))
    assert _aborted(harness)["reason"] == "IDENTITY_OR_WORKFLOW_CHANGED"
    assert len(harness.portal.writes()) == 1


def test_browser_closed_mid_run_aborts():
    async def close_after_second(page):
        if page.calls.count("checkmark") == 2:
            page.employee_closes()
    harness = replay.Harness(lambda page: setattr(page, "on_checkmark", close_after_second))
    assert _aborted(harness)["reason"] == "BROWSER_CLOSED"
    assert harness.page.calls.count("checkmark") == 2


def test_lease_loss_mid_run_aborts_before_the_next_mutation():
    permit = FakePermit()

    async def invalidate(page):
        if page.calls.count("checkmark") == 1:
            permit.valid = False
    harness = replay.Harness(lambda page: setattr(page, "on_checkmark", invalidate))
    assert _aborted(harness, permit=permit)["reason"] == "LEASE_INVALID"
    assert harness.page.calls.count("checkmark") == 1


def test_cancellation_fails_closed_and_closes_the_browser():
    harness_box: dict = {}

    async def scenario():
        gate = asyncio.Event()

        async def block(page):
            gate.set()
            await asyncio.sleep(3600)

        harness = replay.Harness(lambda page: setattr(page, "on_checkmark", block))
        harness_box["h"] = harness
        evidence: list = []
        plan = _plan()
        task = asyncio.ensure_future(run_mode_normal_golden_canary(
            {}, expected_identity=_expected_identity(plan), writer_plan=_writer_plan(plan),
            writer_account=require_mcma_writer_account("acct-mcma-oujda", entity="MCMA", active=True),
            permit=FakePermit(), on_ready_for_review=lambda: asyncio.sleep(0), on_evidence=evidence.append,
            launcher=harness.launcher, driver_factory=replay.FakeDriver, abort_hold_seconds=0.01,
        ))
        await asyncio.wait_for(gate.wait(), timeout=30)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return evidence

    evidence = asyncio.run(scenario())
    assert evidence[-1]["reason"] == "CANCELLED" and evidence[-1]["outcome"] == "WRITE_ABORTED"
    assert harness_box["h"].context.closed


# --------------------------------------------------------------------- #
# Refused before any browser is launched
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("case", ["pec", "unprofiled", "mamda", "permit_mismatch", "lease", "vetuste",
                                  "no_claim_reference"])
def test_preconditions_refuse_before_any_browser_is_launched(case):
    plan = _plan()
    kwargs: dict = {}
    if case == "pec":
        kwargs["writer_plan"] = _writer_plan(plan, workflow=RepairWorkflow.GARAGE_CONVENTIONNE)
    elif case == "unprofiled":
        first = plan.steps[0]
        kwargs["writer_plan"] = WriterPlanData(
            repair_workflow=RepairWorkflow.MODE_NORMAL,
            row_intents=(PortalRowIntent(RubriqueId("22"), first.ht, first.tva, first.vetuste),),
        )
    elif case == "mamda":
        kwargs["account"] = "acct-mamda-oujda"
    elif case == "permit_mismatch":
        kwargs["permit"] = FakePermit("acct-mcma-nador")
    elif case == "lease":
        permit = FakePermit()
        permit.valid = False
        kwargs["permit"] = permit
    elif case == "vetuste":
        first = plan.steps[1]
        kwargs["writer_plan"] = WriterPlanData(
            repair_workflow=RepairWorkflow.MODE_NORMAL,
            row_intents=(PortalRowIntent(first.rubrique_id, first.ht, first.tva, Money(Decimal("10.00"))),),
        )
    elif case == "no_claim_reference":
        kwargs["expected"] = _expected_identity(_plan(claim_reference=None))
    harness = replay.Harness()
    outcome, ready, evidence = _run(harness, plan=plan, **kwargs)
    assert outcome == "WRITE_ABORTED"
    assert ready == []
    assert harness.launches == []
    assert evidence[-1]["reason"].startswith("PRECONDITION_")


@pytest.mark.parametrize("host,refused", [("sinauto.mamda-mcma.ma", False), ("127.0.0.1:8080", False),
                                          ("evil.example.test", True), ("10.0.0.5", True)])
def test_the_portal_layer_host_rule(host, refused):
    plan = _plan()
    refusal = canary_precondition_refusal(
        _writer_plan(plan), require_mcma_writer_account("acct-mcma-oujda", entity="MCMA", active=True),
        FakePermit(), host, _expected_identity(plan),
    )
    assert (refusal == "HOST_NOT_PINNED") is refused


# --------------------------------------------------------------------- #
# Reconciliation by IdRubrique (pure)
# --------------------------------------------------------------------- #


def _rows(*rows):
    import json
    return parse_saved_rows(json.dumps({"aaData": list(rows)}))


def test_reconciliation_matches_idrubrique_never_labels():
    plan = _writer_plan()
    rows = _rows(replay.saved_row(1, "3", "5000", "0") | {"LibRubrique": "FOURNITURES CARROSSERIE (RÉCUPÉRABLES)"},
                 replay.saved_row(2, "7", "1200", "240") | {"LibRubrique": "anything at all"})
    assert set(reconcile_saved_rows(rows, plan)) == {"3", "7"}
    with pytest.raises(CanaryAbort):
        reconcile_saved_rows(_rows(replay.saved_row(1, "11", "5000", "0") | {"LibRubrique": "3"}), plan)


def test_saved_totals_must_equal_the_plan():
    plan = _writer_plan()
    full = reconcile_saved_rows(_rows(*[replay.saved_row(i, r, h, t) for i, (r, h, t) in enumerate(PLAN_ROWS)]), plan)
    assert saved_totals_refusal(full, plan) is None
    partial = {k: v for k, v in full.items() if k != "16"}
    assert saved_totals_refusal(partial, plan) == "FINAL_ROW_SET_MISMATCH"
    skewed = dict(full)
    skewed["16"] = SavedRow(full["16"].row_id, "16", Decimal("840"), Decimal("1"), Decimal("841"), Decimal("0"))
    assert saved_totals_refusal(skewed, plan) == "SAVED_TOTAL_TVA_MISMATCH"


# --------------------------------------------------------------------- #
# Structural guarantees
# --------------------------------------------------------------------- #


def test_production_entry_point_takes_no_host_and_defaults_to_the_golden_driver_and_a_visible_browser():
    params = inspect.signature(run_mode_normal_golden_canary).parameters
    assert "host" not in params and "identifiers" not in params
    assert params["driver_factory"].default is ModeNormalLiveDriver
    assert params["launcher"].default is launch_browser
    source = inspect.getsource(run_mode_normal_golden_canary)
    assert "host=DEFAULT_SINAUTO_HOST" in source
    assert "launcher(headless=False)" in inspect.getsource(canary_module._run_canary)


def test_the_canary_uses_the_dry_run_lookup_and_identity_check():
    source = inspect.getsource(canary_module)
    for shared in ("open_verified_mission(", "verify_form(", "read_live_form(", "fetch_saved_rows("):
        assert shared in source
    for retired in ("ReadCapability", "observe_identity", "verify_identity", "canary_search_contracts",
                    "READ_RENDERED_ROWS_JS", "classify_table"):
        assert retired not in source


def _executable_strings(module) -> list:
    """Every string constant in the module EXCEPT docstrings -- i.e. every
    script, selector and literal the code can actually use."""
    import ast

    tree = ast.parse(inspect.getsource(module))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docstrings.add(id(body[0].value))
    return [
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
    ]


def test_canary_code_has_no_final_action_charge_write_or_own_request():
    """The canary's own requests are only the shared reader's exact reads;
    neither canary module carries a request, a final action or a charge
    write of its own.

    What is policed is a way to SEND a request (a fetch call, an XHR
    object, jQuery's ajax helpers, a form submit, a continued route), not
    the word XMLHttpRequest: the policy legitimately compares the
    X-Requested-With header VALUE against it."""
    import mcma.portal.canary_network as network_module

    request_senders = ("fetch(", "new XMLHttpRequest", "XMLHttpRequest(", ".open(", "$.ajax", "jQuery.ajax",
                       "$.post", "$.get", ".submit(", "sendBeacon", "continue_(")
    charge_fields = ("MontantChargeMutuelle", "MontantChargeSocietaire")
    final_actions = ("ignore_https_errors", "Valider", "Enregistrer", "Cloture", "Clôture", "ajouterDocument")
    # The employee's own Enregistrer after "Prendre la main" (MANUAL only):
    # the network policy names that one path and the captured form's field
    # names, to ADMIT her click. The agent's own module names neither.
    human_save = {network_module.HUMAN_SAVE_PATH}
    form_names = set(network_module.MISSION_FORM_FIELD_NAMES)
    for module in (canary_module, network_module):
        for text in _executable_strings(module):
            exempt_final = module is network_module and text in human_save
            for forbidden in request_senders + (() if exempt_final else final_actions):
                assert forbidden not in text, (module.__name__, forbidden)
            # The charge split is SinAuto's: only the one read-back script names it.
            if text != canary_module.READ_CHARGES_JS and not (module is network_module and text in form_names):
                for forbidden in charge_fields:
                    assert forbidden not in text, (module.__name__, forbidden)
    assert not human_save & set(_executable_strings(canary_module))
    assert [t for t in _executable_strings(network_module) if "Enregistrer" in t] == [network_module.HUMAN_SAVE_PATH]
    # ... and that script only reads: its only "=" are its two local
    # declarations; no setter, attribute, event or typing.
    script = canary_module.READ_CHARGES_JS
    bare = script.replace("===", "").replace("=>", "").replace("const read =", "").replace("const all =", "")
    assert "=" not in bare
    for write in (".val(", "setAttribute", "dispatchEvent", "trigger(", "innerHTML", "fill(", ".type("):
        assert write not in script, write
    # The recalculation is SinAuto's own function, called bare.
    assert canary_module.NATIVE_RECALCULATION_JS == (
        "() => { try { ChangeTvaRecup(); return true; } catch (e) { return false; } }")
    # The narrowing is deliberate, not a blind spot: the header check is
    # there, and a real sender would still be caught.
    assert "XMLHttpRequest" in _executable_strings(network_module)
    assert any(s in "new XMLHttpRequest(); x.open('POST', u)" for s in request_senders)
    # The scan really does see the scripts it is meant to police.
    assert any("CalculerMontantTTC" in t for t in _executable_strings(canary_module))
    # The scan really does see the scripts it is meant to police.
    assert any("CalculerMontantTTC" in t for t in _executable_strings(canary_module))


def test_amount_parser_is_exact_and_fails_closed_on_ambiguity():
    assert parse_portal_amount("5 000,00") == Decimal("5000.00")
    assert parse_portal_amount("5.000,00") == Decimal("5000.00")
    assert parse_portal_amount("5,000.00") == Decimal("5000.00")
    assert parse_portal_amount("240") == Decimal("240")
    assert parse_portal_amount("240,00 DH") == Decimal("240.00")
    for ambiguous in ("5.000", "5,000", "", None, "abc", "1.2.3", "-5", "5000.001"):
        assert parse_portal_amount(ambiguous) is None


# --------------------------------------------------------------------- #
# The supervised test's plan (2,856.00 TTC; synthetic values)
# --------------------------------------------------------------------- #

SUPERVISED_ROWS = [("2", "1000.00", "200.00"), ("7", "900.00", "180.00"), ("12", "480.00", "96.00")]


def _supervised_writer_plan():
    return WriterPlanData(
        repair_workflow=RepairWorkflow.MODE_NORMAL,
        row_intents=tuple(PortalRowIntent(RubriqueId(r), Money(Decimal(h)), Money(Decimal(t)), Money(Decimal("0")))
                          for r, h, t in SUPERVISED_ROWS),
    )


def test_the_supervised_plan_is_filled_verified_and_stops_at_review_with_no_final_action():
    harness = replay.Harness()
    outcome, ready, evidence = _run(harness, writer_plan=_supervised_writer_plan())
    assert outcome == "READY_FOR_HUMAN_REVIEW" and ready == [True]
    assert _saved(harness.portal) == [(r, Decimal(h), Decimal(t)) for r, h, t in SUPERVISED_ROWS]
    assert sum(Decimal(r["MontantTTC"]) for r in harness.portal.saved) == Decimal("2856.00")
    assert [r["LibRubrique"] for r in harness.portal.saved] == [replay.LABELS[r] for r, _, _ in SUPERVISED_ROWS]
    # only the lookup, the page's reads, the dropdown, the creates -- no final action, no edit, no delete
    allowed = {replay.SEARCH_PAGE, replay.SEARCH, replay.OPEN, replay.INDEX, replay.FORM, replay.ROWS,
               replay.DROPDOWN, replay.SAVE}
    assert {path for _, path in harness.portal.received} <= allowed
    assert len(harness.portal.writes()) == 3 and evidence[-1]["rows_written"] == 3


def test_the_mission_pages_favicon_is_blocked_without_stopping_the_fill():
    """Live run 2026-12-28: the headed browser fetched the mission page's
    favicon after getMission and aborted mission setup. It stays blocked
    (never sent), is recorded, and the fill still reaches review."""
    harness = replay.Harness(lambda page: setattr(page, "favicon", True))
    outcome, ready, evidence = _run(harness, writer_plan=_supervised_writer_plan())
    assert outcome == "READY_FOR_HUMAN_REVIEW", evidence[-1]["reason"]
    assert ready == [True]
    assert ("GET", replay.FAVICON) not in harness.portal.received
    denied = [r for r in evidence[-1]["records"] if r["reason"] == "FAVICON_DENIED"]
    assert len(denied) == 2 and all(r["decision"] == "DENY" for r in denied)
    # during mission setup, and again inside a row window (it never takes the window's one create)
    assert {r["phase"] for r in denied} == {"SEARCH", "ROW_WINDOW"}
    assert not [r for r in evidence[-1]["records"]
                if r["decision"] != "ALLOW" and r["reason"] != "FAVICON_DENIED" and r["phase"] != "REVIEW"]
    assert len(harness.portal.writes()) == 3


def test_another_image_request_of_type_other_still_stops_the_fill():
    harness = replay.Harness(lambda page: page.page_requests.append(("GET", "/SinAuto_MCMA/public/images/x.ico")))
    ev = _aborted(harness)
    assert ev["reason"] == "NETWORK_VIOLATION"
    assert harness.portal.writes() == []


# --------------------------------------------------------------------- #
# PartResponsabilite: SinAuto's locked value is kept; a contradicting plan
# stops the run before any click or save, naming both values
# --------------------------------------------------------------------- #

def _part_plan(value=None):
    plan = _plan()
    fields = () if value is None else (
        FormFieldIntent(FormFieldSelector.PART_RESPONSABILITE, value,
                        (RepairWorkflow.MODE_NORMAL, RepairWorkflow.GARAGE_CONVENTIONNE)),)
    return plan, _writer_plan(plan, form_fields=fields)


def _part(value="0", locked=True, **kw):
    return dict({"count": 1, "tag": "select", "locked": locked, "value": value}, **kw)


@pytest.mark.parametrize("portal,planned", [("0", "100"), ("0", "50"), ("100", "0"), ("50", "100")])
def test_a_locked_part_responsabilite_the_plan_contradicts_stops_before_any_save(portal, planned):
    harness = replay.Harness(lambda page: setattr(page, "part", _part(portal)))
    plan, writer_plan = _part_plan(planned)
    outcome, ready, evidence = _run(harness, plan=plan, writer_plan=writer_plan)
    assert outcome == f"PART_RESPONSABILITE_LOCKED_{portal}_PLAN_{planned}"
    assert evidence[-1]["reason"] == outcome and evidence[-1]["rows_written"] == 0
    assert ready == []
    assert harness.page.calls == []           # not even #VehRepareI was clicked
    assert harness.portal.writes() == []
    assert not [r for r in evidence[-1]["records"] if r["reason"] in ("ROW_CREATE", "RUBRIQUE_LIST_READ")]


@pytest.mark.parametrize("planned", ["0", None], ids=["plan-agrees", "not-planned"])
def test_a_locked_part_responsabilite_is_kept_and_the_fill_continues(planned):
    harness = replay.Harness()
    plan, writer_plan = _part_plan(planned)
    outcome, ready, evidence = _run(harness, plan=plan, writer_plan=writer_plan)
    assert outcome == "READY_FOR_HUMAN_REVIEW", evidence[-1]["reason"]
    assert ready == [True]
    assert not [c for c in harness.page.calls if isinstance(c, tuple) and c[1] == "#PartResponsabilite"]
    assert harness.page.part_read_count == 2   # before the first click, and again before the recalculation
    assert harness.page.calls.index("recalculate") > max(
        i for i, c in enumerate(harness.page.calls) if c == "checkmark")
    assert len(harness.portal.writes()) == 4


def test_an_editable_part_responsabilite_is_filled_from_the_plan():
    harness = replay.Harness(lambda page: setattr(page, "part", _part("0", locked=False)))
    plan, writer_plan = _part_plan("100")
    outcome, _, evidence = _run(harness, plan=plan, writer_plan=writer_plan)
    assert outcome == "READY_FOR_HUMAN_REVIEW", evidence[-1]["reason"]
    # (the harness reports every header field as an input; a live select goes through safe_select_option)
    assert [c for c in harness.page.calls if isinstance(c, tuple) and c[1] == "#PartResponsabilite"] == [
        ("fill", "#PartResponsabilite", "100")]


@pytest.mark.parametrize("part", [
    {"count": 0}, {"count": 2}, _part(tag="input"), _part("25"), _part("abc"), _part(None), _part(locked=None),
], ids=["absent", "two", "not-a-select", "unknown-share", "not-a-number", "no-value", "lock-unknown"])
def test_an_unreadable_part_responsabilite_stops_before_any_save(part):
    harness = replay.Harness(lambda page: setattr(page, "part", part))
    plan, writer_plan = _part_plan("0")
    outcome, _, evidence = _run(harness, plan=plan, writer_plan=writer_plan)
    assert outcome == "IDENTITY_FAILED"
    assert evidence[-1]["reason"] == "PART_RESPONSABILITE_UNREADABLE"
    assert harness.page.calls == [] and harness.portal.writes() == []


@pytest.mark.parametrize("second", [_part("50"), _part("0", locked=False), {"count": 0}],
                         ids=["value-changed", "unlocked", "gone"])
def test_a_locked_part_responsabilite_that_changes_during_the_fill_never_reaches_review(second):
    harness = replay.Harness(lambda page: setattr(page, "part_reads", [_part("0"), second]))
    plan, writer_plan = _part_plan("0")
    outcome, ready, evidence = _run(harness, plan=plan, writer_plan=writer_plan)
    assert outcome == "WRITE_ABORTED" and ready == []
    assert evidence[-1]["reason"] == "PART_RESPONSABILITE_CHANGED"
    assert "recalculate" not in harness.page.calls


def test_the_locked_results_are_exactly_the_runner_protocol_set():
    from mcma.app.workstation_runner import execute_executor, protocol
    assert canary_module.PART_RESPONSABILITE_LOCKED_RESULTS == set(protocol.PART_RESPONSABILITE_LOCKED_RESULTS)
    assert canary_module.PART_RESPONSABILITE_LOCKED_RESULTS <= execute_executor.WRITER_ALLOWED_RESULTS


# --------------------------------------------------------------------- #
# "Prendre la main": after READY only, the window becomes the employee's
# (policy MANUAL, one way) and the agent never acts in it again
# --------------------------------------------------------------------- #

class FakeTakeover:
    """The runner's button. `pressed` is the employee's click; `started`
    is the canary's answer. The employee closes the window once she has it."""

    def __init__(self, harness, *, pressed=True, raises=False):
        self.harness, self.pressed, self.raises = harness, pressed, raises
        self.consulted_at: list = []          # page.calls length at each consultation
        self.started_calls = 0
        self.calls_at_start = None

    def requested(self):
        self.consulted_at.append(len(self.harness.page.calls))
        if self.raises:
            raise RuntimeError("gate unavailable")
        return self.pressed

    def started(self):
        self.started_calls += 1
        self.calls_at_start = list(self.harness.page.calls)
        self.harness.page.employee_closes()


def test_after_review_the_takeover_hands_the_window_over_and_the_agent_stops():
    harness = replay.Harness()
    takeover = FakeTakeover(harness)
    outcome, ready, evidence = _run(harness, close_on_ready=False, takeover=takeover)
    assert outcome == "READY_FOR_HUMAN_REVIEW" and ready == [True]
    assert takeover.started_calls == 1
    # consulted only once the fill was verified (the last agent action is the recalculation) ...
    assert takeover.calls_at_start[-1] == "recalculate"
    assert min(takeover.consulted_at) == len(takeover.calls_at_start)
    # ... and nothing at all afterwards
    assert harness.page.calls == takeover.calls_at_start
    assert evidence[-1]["takeover"] == "MANUAL" and evidence[-1]["outcome"] == "READY_FOR_HUMAN_REVIEW"
    assert len(harness.portal.writes()) == len(_plan().steps)
    _assert_guarded(harness)


@pytest.mark.parametrize("pressed,raises", [(False, False), (True, True)], ids=["not-pressed", "gate-error"])
def test_without_a_takeover_the_window_stays_consultation_only(pressed, raises):
    harness = replay.Harness()
    takeover = FakeTakeover(harness, pressed=pressed, raises=raises)
    outcome, _, evidence = _run(harness, takeover=takeover)       # the employee just closes it
    assert outcome == "READY_FOR_HUMAN_REVIEW"
    assert takeover.started_calls == 0 and evidence[-1]["takeover"] is None


@pytest.mark.parametrize("setup,outcome", [
    (lambda page: page.portal.store_override.update({"7": {"MontantHT": "1300.0000"}}), "WRITE_ABORTED"),
    (lambda page: page.portal.saved.append(replay.saved_row(1, "7", "999", "240")), "WRITE_ABORTED"),
    (lambda page: setattr(page, "part", {"count": 1, "tag": "select", "locked": True, "value": "100"}),
     "PART_RESPONSABILITE_LOCKED_100_PLAN_0"),
    (lambda page: setattr(page, "part", {"count": 0}), "IDENTITY_FAILED"),
], ids=["amount-differs", "table-not-empty", "locked-share", "identity"])
def test_a_failed_run_never_unlocks_the_window(setup, outcome):
    harness = replay.Harness(setup)
    takeover = FakeTakeover(harness)                 # the button pressed from the start
    plan, writer_plan = _part_plan("0")
    result, ready, evidence = _run(harness, plan=plan, writer_plan=writer_plan, takeover=takeover)
    assert result == outcome and ready == []
    assert takeover.consulted_at == [] and takeover.started_calls == 0
    assert evidence[-1]["takeover"] is None
    assert not [r for r in evidence[-1]["records"] if r["phase"] == "MANUAL"]
