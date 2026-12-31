"""Correction batch (owner amendment, section J) -- non-table header-field
FormFieldIntent: the five confirmed fields are produced from their
CONFIRMED sources, an out-of-range PartResponsabilite fails to
NeedsReview (never guessed), plan_hash changes when intents differ, and
the three deferred/unmapped fields (MontantReparation/MontantTVA/
MontantTTC, VehRepareI, TypeReforme) are never produced at all."""

import pytest

from mcma.domain.enums import FormFieldSelector, RepairWorkflow
from mcma.mapping.wexia import parse_wexia
from mcma.planning.plan import FormFieldIntent, build_mission_normal_plan


def _base_input(**overrides) -> dict:
    raw = {
        "dossier": {
            "claim_number": "ES00001",
            "mission_type": "normal",
            "incident_description": "MODE NORMAL",
            "is_reform": False,
        },
        "vehicule": {"license_plate": "11111-A-11"},
        "chiffrages": [
            {
                "id": "CH-1",
                "status": "approved",
                "is_final": True,
                "scenario_type": "repair",
                "total_cost": 10,
                "tax_amount": 2,
                "lignes_pieces": [
                    {"item_type": "part", "item_name": "pare-choc avant", "part_type": "original", "subtotal": 10}
                ],
            }
        ],
    }
    raw["dossier"].update(overrides.pop("dossier", {}))
    raw["vehicule"].update(overrides.pop("vehicule", {}))
    raw["chiffrages"][0].update(overrides.pop("chiffrage", {}))
    if "observations_expert" in overrides:
        raw["observations_expert"] = overrides.pop("observations_expert")
    if "assureur" in overrides:
        raw["assureur"] = overrides.pop("assureur")
    return raw


def _build(raw: dict):
    return build_mission_normal_plan(parse_wexia(raw))


def test_no_form_field_intents_when_no_source_fields_present():
    plan = _build(_base_input())
    assert plan.form_field_intents == ()


def test_kilometrage_from_vehicule_preferred_over_dossier():
    plan = _build(_base_input(vehicule={"mileage_km": 40000}, dossier={"mileage_km": 99999}))
    kil = [i for i in plan.form_field_intents if i.selector is FormFieldSelector.KILOMETRAGE]
    assert len(kil) == 1
    assert kil[0].value == "40000"


def test_kilometrage_falls_back_to_dossier():
    plan = _build(_base_input(dossier={"mileage_km": 12345}))
    kil = [i for i in plan.form_field_intents if i.selector is FormFieldSelector.KILOMETRAGE]
    assert kil[0].value == "12345"


def test_market_value_dual_writes_both_selectors():
    plan = _build(_base_input(vehicule={"market_value": 55000}))
    selectors = {i.selector for i in plan.form_field_intents}
    assert FormFieldSelector.VALEUR_VENALE in selectors
    assert FormFieldSelector.VALEUR_VENALE_ESTIME in selectors
    values = {i.value for i in plan.form_field_intents if i.selector in (FormFieldSelector.VALEUR_VENALE, FormFieldSelector.VALEUR_VENALE_ESTIME)}
    assert values == {"55000"}


def test_nbre_jour_immobilisation_only_when_positive():
    plan_zero = _build(_base_input(chiffrage={"estimated_days": 0}))
    assert not any(i.selector is FormFieldSelector.NBRE_JOUR_IMMOBILISATION for i in plan_zero.form_field_intents)

    plan_positive = _build(_base_input(chiffrage={"estimated_days": 5}))
    matches = [i for i in plan_positive.form_field_intents if i.selector is FormFieldSelector.NBRE_JOUR_IMMOBILISATION]
    assert matches[0].value == "5"


@pytest.mark.parametrize("invoice_quote_link", [None, "DOC-1"])
def test_mode_normal_header_uses_wexia_reference_and_the_linked_quotes_dates(invoice_quote_link):
    raw = _base_input(
        dossier={"claim_number": "ES00042", "reference_number": " MCM01-01-25.WEX0042 ",
                 "first_registration_date": "2014-01-01"},
        vehicule={"first_registration_date": "2015-02-03"},
        chiffrage={"source_type": "invoice", "source_quote_id": invoice_quote_link,
                   "parent_estimate_id": "REV-1", "approved_at": "2026-12-29T12:00:00Z"},
    )
    raw["chiffrages"].extend([
        {"id": "REV-1", "parent_estimate_id": "QUOTE-1"},
        {"id": "QUOTE-1", "source_type": "quote", "source_quote_id": "DOC-1", "status": "approved",
         "approved_at": "2026-12-10T10:30:00+00:00"},
    ])
    raw["devis"] = [
        {"id": "DOC-2", "extracted_data": {"date_devis": "2026-12-20"}},
        {"id": "DOC-1", "extracted_data": {"date_devis": "2026-12-09"}},
    ]
    fields = _build(raw).form_field_intents
    assert {intent.selector.value: intent.value for intent in fields} == {
        "ReferenceDossier": "MCM01-01-25.WEX0042", "DateMECVeh": "03/02/2015",
        "DateDevis": "09/12/2026", "DateValDevis": "10/12/2026",
    }
    assert all(intent.applicable_workflows == (RepairWorkflow.MODE_NORMAL,) for intent in fields)


def test_a_final_invoice_takes_its_dates_from_its_own_quote_not_from_other_approved_quotes():
    """The shape of a real Mode Normal export (synthetic values): a final
    invoice, revised from a draft invoice, revised from the approved quote
    estimate of the one live quote; two earlier approved quote estimates
    point to archived quotes; every estimate has 0 immobilisation days; no
    Date RDV or Date Fin Travaux anywhere."""
    raw = _base_input(
        dossier={"claim_number": " ES01234 ", "reference_number": "REF-OTHER", "first_registration_date": "2018-04-05",
                 "mileage_km": 99999},
        vehicule={"first_registration_date": "2018-04-05", "mileage_km": 123456},
        chiffrage={"source_type": "invoice", "parent_estimate_id": "INV-DRAFT", "estimated_days": 0,
                   "approved_at": "2026-12-30T09:00:00+00:00"},
    )
    raw["chiffrages"].extend([
        {"id": "Q-OLD-1", "source_type": "quote", "source_quote_id": "DOC-OLD-1", "status": "draft", "estimated_days": 0},
        {"id": "Q-OLD-2", "source_type": "quote", "source_quote_id": "DOC-OLD-2", "status": "approved",
         "approved_at": "2026-11-02T08:00:00+00:00", "estimated_days": 0},
        {"id": "Q-LIVE", "source_type": "quote", "source_quote_id": "DOC-LIVE", "status": "approved",
         "approved_at": "2026-12-15T10:30:00+00:00", "estimated_days": 0},
        {"id": "INV-DRAFT", "source_type": "invoice", "parent_estimate_id": "Q-LIVE", "status": "draft",
         "estimated_days": 0},
    ])
    raw["devis"] = [
        {"id": "DOC-OLD-1", "archived_at": "2026-11-01T10:00:00+00:00", "quote_date": None,
         "extracted_data": {"date_devis": "2026-10-28"}},
        {"id": "DOC-OLD-2", "archived_at": "2026-12-01T10:00:00+00:00", "quote_date": None,
         "extracted_data": {"date_devis": "2026-11-01"}},
        {"id": "DOC-LIVE", "archived_at": None, "quote_date": None, "extracted_data": {"date_devis": "2026-12-14"}},
    ]
    fields = {intent.selector: intent.value for intent in _build(raw).form_field_intents}
    assert fields == {
        FormFieldSelector.KILOMETRAGE: "123456",                 # unchanged: vehicule first
        FormFieldSelector.REFERENCE_DOSSIER: "REF-OTHER",       # Wexia's reference_number
        FormFieldSelector.DATE_MEC_VEH: "05/04/2018",
        FormFieldSelector.DATE_DEVIS: "14/12/2026",              # the live linked quote's own date
        FormFieldSelector.DATE_VALIDATION_DEVIS: "15/12/2026",   # that quote's Wexia approval date
    }                                                            # 0 days: no NbreJourImmobilisation


def _approved_quote(approved_at, date_devis="2026-06-10"):
    raw = _base_input(chiffrage={"source_type": "quote", "source_quote_id": "DOC-1", "approved_at": approved_at})
    raw["devis"] = [{"id": "DOC-1", "extracted_data": {"date_devis": date_devis}}]
    return {intent.selector: intent.value for intent in _build(raw).form_field_intents}


@pytest.mark.parametrize("approved_at,expected", [
    # Morocco on UTC+1 (IANA tzdata 2026f): an approval after 23:00 UTC is the next day there
    ("2026-06-10T23:30:00+00:00", "11/06/2026"),
    ("2026-06-10T23:30:00Z", "11/06/2026"),
    ("2026-06-10T22:59:59+00:00", "10/06/2026"),
    ("2026-06-11T00:30:00+02:00", "10/06/2026"),            # 22:30 UTC = 23:30 in Casablanca
    # Morocco on UTC+0 (Ramadan 2026; and from 2026-09-20 per tzdata 2026f): the UTC date
    ("2026-03-01T23:30:00+00:00", "01/03/2026"),
    ("2026-12-15T23:30:00+00:00", "15/12/2026"),
])
def test_the_quote_approval_date_is_the_casablanca_calendar_date(approved_at, expected):
    fields = _approved_quote(approved_at)
    assert fields[FormFieldSelector.DATE_VALIDATION_DEVIS] == expected
    assert fields[FormFieldSelector.DATE_DEVIS] == "10/06/2026"   # a date-only field: exactly as exported


def test_an_approval_timestamp_without_an_offset_supplies_no_validation_date():
    """No offset, no instant: it cannot be placed in Casablanca, so the
    field is left to the employee rather than guessed."""
    fields = _approved_quote("2026-06-10T23:30:00")
    assert FormFieldSelector.DATE_VALIDATION_DEVIS not in fields
    assert fields[FormFieldSelector.DATE_DEVIS] == "10/06/2026"


def test_date_only_fields_are_never_shifted():
    raw = _base_input(dossier={"first_registration_date": "2018-12-31"},
                      chiffrage={"source_type": "quote", "source_quote_id": "DOC-1",
                                 "approved_at": "2026-12-31T23:59:00+00:00"})
    raw["devis"] = [{"id": "DOC-1", "extracted_data": {"date_devis": "2026-12-31"}}]
    fields = {intent.selector: intent.value for intent in _build(raw).form_field_intents}
    assert fields[FormFieldSelector.DATE_MEC_VEH] == "31/12/2018"
    assert fields[FormFieldSelector.DATE_DEVIS] == "31/12/2026"


def test_casablanca_comes_from_the_pinned_tzdata_package_not_the_host(monkeypatch):
    """Central (Linux) and the runner (Windows, which has no zone
    database) must compute the same plan hash: the zone is read from the
    locked tzdata package even when the host has none."""
    import zoneinfo
    from mcma.planning import plan as plan_module

    zoneinfo.reset_tzpath([])                              # a host with no zone database
    plan_module._casablanca.cache_clear()
    try:
        assert _approved_quote("2026-06-10T23:30:00+00:00")[FormFieldSelector.DATE_VALIDATION_DEVIS] == "11/06/2026"
    finally:
        zoneinfo.reset_tzpath()
        plan_module._casablanca.cache_clear()


def test_an_archived_linked_quote_supplies_no_quote_dates():
    raw = _base_input(chiffrage={"source_type": "quote", "source_quote_id": "DOC-1",
                                 "approved_at": "2026-12-10T10:00:00+00:00"})
    raw["devis"] = [{"id": "DOC-1", "archived_at": "2026-12-11T10:00:00+00:00",
                     "extracted_data": {"date_devis": "2026-12-09"}}]
    selectors = {intent.selector for intent in _build(raw).form_field_intents}
    assert not selectors & {FormFieldSelector.DATE_DEVIS, FormFieldSelector.DATE_VALIDATION_DEVIS}


def test_no_selector_can_name_date_rdv_or_date_fin_travaux():
    """Left to the employee: no Wexia field states them."""
    assert not {s.value for s in FormFieldSelector} & {"DateRdvSoc", "HeureRdv", "DateFinTravaux", "HeureFinTravaux"}


@pytest.mark.parametrize("reference", [None, "", "   "], ids=["missing", "empty", "blank"])
def test_ref_dossier_is_omitted_without_a_reference_number_even_with_a_claim_number(reference):
    dossier = {"claim_number": "ES00042"}
    if reference is not None:
        dossier["reference_number"] = reference
    plan = _build(_base_input(dossier=dossier))
    assert FormFieldSelector.REFERENCE_DOSSIER not in {intent.selector for intent in plan.form_field_intents}
    # identity: a blank reference is a missing one -- the claim number stands in, as before
    assert plan.expected_identity.insurer_reference.value == "ES00042"


@pytest.mark.parametrize("parent", [None, "MISSING", "CH-1"])
def test_unlinked_quote_and_invoice_approval_do_not_supply_quote_dates(parent):
    raw = _base_input(
        dossier={"first_registration_date": "2026-02-30"},
        chiffrage={"source_type": "invoice", "parent_estimate_id": parent, "approved_at": "2026-12-29T12:00:00Z"},
    )
    raw["devis"] = [{"id": "DOC-1", "extracted_data": {"date_devis": "2026-12-09"}}]
    assert _build(raw).form_field_intents == ()


def test_part_responsabilite_accepts_confirmed_values():
    for rate in (0, 50, 100):
        plan = _build(_base_input(dossier={"responsibility_rate": rate}))
        matches = [i for i in plan.form_field_intents if i.selector is FormFieldSelector.PART_RESPONSABILITE]
        assert matches[0].value == str(rate)
        assert plan.needs_review == ()


def test_part_responsabilite_falls_back_to_assureur():
    plan = _build(_base_input(assureur={"responsibility_rate": 50}))
    matches = [i for i in plan.form_field_intents if i.selector is FormFieldSelector.PART_RESPONSABILITE]
    assert matches[0].value == "50"


def test_part_responsabilite_out_of_range_becomes_needs_review_never_guessed():
    plan = _build(_base_input(dossier={"responsibility_rate": 75}))
    assert not any(i.selector is FormFieldSelector.PART_RESPONSABILITE for i in plan.form_field_intents)
    assert len(plan.needs_review) == 1
    assert plan.needs_review[0].reason.value == "INVALID_RESPONSIBILITY_RATE"
    assert plan.is_writeable is False  # NeedsReview present -> non-writeable


def test_observation_mission_from_observations_expert_texte_not_incident_description():
    """The confirmed source is observations_expert.texte, NOT
    dossier.incident_description -- proven here by setting ONLY
    incident_description and confirming no ObservationMission intent is
    produced, then setting observations_expert.texte and confirming it IS."""
    plan_without = _build(_base_input(dossier={"incident_description": "some free text mentioning normal mode"}))
    assert not any(i.selector is FormFieldSelector.OBSERVATION_MISSION for i in plan_without.form_field_intents)

    plan_with = _build(_base_input(observations_expert={"texte": "Expert observation text."}))
    matches = [i for i in plan_with.form_field_intents if i.selector is FormFieldSelector.OBSERVATION_MISSION]
    assert matches[0].value == "Expert observation text."


def test_observation_mission_falls_back_to_dossier_expert_observations():
    plan = _build(_base_input(dossier={"expert_observations": "fallback text"}))
    matches = [i for i in plan.form_field_intents if i.selector is FormFieldSelector.OBSERVATION_MISSION]
    assert matches[0].value == "fallback text"


def test_deferred_and_unmapped_fields_are_never_produced():
    """MontantReparation/MontantTVA/MontantTTC (portal-computed risk),
    VehRepareI and TypeReforme (no confirmed JSON source) have NO
    FormFieldSelector member at all -- structurally impossible to
    produce, not merely untested."""
    implemented = {s.value for s in FormFieldSelector}
    assert "MontantReparation" not in implemented
    assert "MontantTVA" not in implemented
    assert "MontantTTC" not in implemented
    assert "VehRepareI" not in implemented
    assert "TypeReforme" not in implemented


def test_form_field_intents_change_the_plan_hash():
    plan_a = _build(_base_input())
    plan_b = _build(_base_input(vehicule={"mileage_km": 12345}))
    assert plan_a.provenance.plan_hash != plan_b.provenance.plan_hash


def test_form_field_intents_are_deterministic_across_repeated_builds():
    raw = _base_input(vehicule={"mileage_km": 12345, "market_value": 60000}, dossier={"responsibility_rate": 50})
    plan_1 = _build(raw)
    plan_2 = _build(raw)
    assert plan_1.form_field_intents == plan_2.form_field_intents
    assert plan_1.provenance.plan_hash == plan_2.provenance.plan_hash


def test_form_field_intent_rejects_a_non_enum_selector():
    with pytest.raises(TypeError):
        FormFieldIntent(selector="Kilometrage", value="1", applicable_workflows=(RepairWorkflow.MODE_NORMAL,))


def test_form_field_intent_rejects_empty_value():
    with pytest.raises(ValueError):
        FormFieldIntent(selector=FormFieldSelector.KILOMETRAGE, value="", applicable_workflows=(RepairWorkflow.MODE_NORMAL,))


def test_form_field_intent_rejects_no_applicable_workflows():
    with pytest.raises(ValueError):
        FormFieldIntent(selector=FormFieldSelector.KILOMETRAGE, value="1", applicable_workflows=())
