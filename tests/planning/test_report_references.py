"""The dossier references the SinAuto identity gate needs, taken from the
extracted report (observations_expert.rapport_extractions):

  numero_dossier  -> the portal's ReferenceMission
  numero_sinistre -> the portal's ReferenceCie (the claim reference)

Each is carried on the plan's ExpectedIdentity, so it is bound by the plan
hash. A value is resolved only when every extraction that supplies it
agrees; missing or conflicting evidence leaves it unresolved, and the
workstation identity gate then fails closed on it."""

import pytest

from mcma.domain.values import ClaimReference, MissionReference
from mcma.mapping.wexia import parse_wexia
from mcma.planning.registry import default_registry

_BASE = {
    "dossier": {"id_sinistre": "699001", "mission_type": "normal", "incident_description": "MODE NORMAL",
                "is_reform": False, "reference_number": "WEX-REF-1"},
    "vehicule": {"license_plate": "12345-H-6"},
    "chiffrages": [{
        "id": "CH-1", "status": "approved", "is_final": True, "scenario_type": "repair",
        "total_cost": 10, "tax_amount": 2,
        "lignes_pieces": [{"item_type": "part", "item_name": "pare-choc avant", "part_type": "original",
                           "subtotal": 10}],
    }],
}


def _plan(extractions):
    raw = {**_BASE, "observations_expert": {"rapport_extractions": extractions}}
    return default_registry().get("mission_normal")(parse_wexia(raw))


# --------------------------------------------------------------------- #
# Value objects
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("cls", [MissionReference, ClaimReference])
def test_reference_equality_ignores_only_surrounding_spaces(cls):
    assert cls("MCM000000001   ") == cls("MCM000000001")
    assert cls(" MCM000000001") == cls("MCM000000001")
    assert cls("MCM000000001") != cls("MCM000000002")
    assert cls("MCM 000000001") != cls("MCM000000001")  # inner spaces are significant


@pytest.mark.parametrize("cls", [MissionReference, ClaimReference])
@pytest.mark.parametrize("bad", ["", "   ", None, 12])
def test_reference_rejects_blank_or_non_string(cls, bad):
    with pytest.raises((ValueError, TypeError)):
        cls(bad)


def test_mission_and_claim_references_never_compare_equal():
    assert MissionReference("X1") != ClaimReference("X1")


# --------------------------------------------------------------------- #
# Typed boundary
# --------------------------------------------------------------------- #


def test_parser_reads_the_report_references():
    parsed = parse_wexia({**_BASE, "observations_expert": {"rapport_extractions": [
        {"numero_dossier": "MCM000000001", "numero_sinistre": "CLM-77", "nature_sinistre": "x"},
    ]}})
    [extraction] = parsed.observations_expert.rapport_extractions
    assert extraction.numero_dossier == "MCM000000001"
    assert extraction.numero_sinistre == "CLM-77"


def test_parser_turns_a_numeric_reference_into_text_and_drops_other_types():
    parsed = parse_wexia({**_BASE, "observations_expert": {"rapport_extractions": [
        {"numero_dossier": ["nested"], "numero_sinistre": 4512},
        {"numero_dossier": True, "numero_sinistre": {"x": 1}},
    ]}})
    first, second = parsed.observations_expert.rapport_extractions
    assert (first.numero_dossier, first.numero_sinistre) == (None, "4512")
    assert (second.numero_dossier, second.numero_sinistre) == (None, None)


def test_a_dossier_without_extractions_still_parses():
    assert list(parse_wexia(_BASE).observations_expert.rapport_extractions) == []


# --------------------------------------------------------------------- #
# Plan identity
# --------------------------------------------------------------------- #


def test_agreeing_extractions_resolve_both_references():
    identity = _plan([
        {"numero_dossier": "MCM000000001  ", "numero_sinistre": "CLM-77"},
        {"numero_dossier": "MCM000000001", "numero_sinistre": " CLM-77 "},
        {"numero_dossier": None, "numero_sinistre": ""},  # silent extraction: no vote
    ]).expected_identity
    assert identity.mission_reference == MissionReference("MCM000000001")
    assert identity.claim_reference == ClaimReference("CLM-77")


def test_missing_references_stay_unresolved():
    identity = _plan([{"nature_sinistre": "collision"}]).expected_identity
    assert identity.mission_reference is None
    assert identity.claim_reference is None
    assert _plan([]).expected_identity.mission_reference is None


def test_conflicting_mission_references_stay_unresolved():
    identity = _plan([
        {"numero_dossier": "MCM000000001", "numero_sinistre": "CLM-77"},
        {"numero_dossier": "MCM000000002", "numero_sinistre": "CLM-77"},
    ]).expected_identity
    assert identity.mission_reference is None
    assert identity.claim_reference == ClaimReference("CLM-77")


def test_conflicting_claim_references_stay_unresolved():
    identity = _plan([
        {"numero_dossier": "MCM000000001", "numero_sinistre": "CLM-77"},
        {"numero_dossier": "MCM000000001", "numero_sinistre": "CLM-78"},
    ]).expected_identity
    assert identity.mission_reference == MissionReference("MCM000000001")
    assert identity.claim_reference is None


def test_the_references_are_bound_by_the_plan_hash():
    one = _plan([{"numero_dossier": "MCM000000001", "numero_sinistre": "CLM-77"}])
    two = _plan([{"numero_dossier": "MCM000000002", "numero_sinistre": "CLM-77"}])
    assert one.provenance.plan_hash != two.provenance.plan_hash
    padded = _plan([{"numero_dossier": "MCM000000001 ", "numero_sinistre": "CLM-77"}])
    assert padded.expected_identity == one.expected_identity
