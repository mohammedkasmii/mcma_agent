"""A synthetic Mode Normal dossier shaped like the supervised test's export
(a large draft plus a final estimate of 2,380.00 HT + 476.00 TVA =
2,856.00 TTC). All values are synthetic; the real export is never read.

The estimate-selection safeguard: while the final estimate is only
"submitted", no estimate is approved and the planner refuses. Once the
expert approves it, the plan is exactly:

    rubrique 2  (adaptable part)   1,000.00 HT + 200.00 TVA
    rubrique 7  (bodywork labour)    900.00 HT + 180.00 TVA
    rubrique 12 (paint labour)       480.00 HT +  96.00 TVA
    total                          2,380.00 HT + 476.00 TVA = 2,856.00 TTC, zero vetuste."""

import copy
from decimal import Decimal

import pytest

from mcma.mapping.wexia import parse_wexia
from mcma.planning.canary import mode_normal_canary_refusal
from mcma.planning.plan import PlanBuildError
from mcma.planning.registry import default_registry

EXPECTED = [("2", Decimal("1000.00"), Decimal("200.00")), ("7", Decimal("900.00"), Decimal("180.00")),
            ("12", Decimal("480.00"), Decimal("96.00"))]


def _line(name, item_type, subtotal, part_type=None, hours=0):
    return {"item_name": name, "item_type": item_type, "quantity": 1, "unit_price": subtotal,
            "labor_hours": hours, "subtotal": subtotal, "notes": name, "part_type": part_type,
            "depreciation_rate": 0, "depreciation_amount": 0, "repair_action": "remplacement"}


def synthetic_dossier(final_status: str = "approved", *, plate="11111-A-1", id_sinistre="4810275",
                      mission_ref="MCMTEST00001", claim_ref="SIN-TEST-0001") -> dict:
    draft = {"id": "CH-SYN-DRAFT", "status": "draft", "is_final": False, "scenario_type": "replacement",
             "total_parts_cost": 0, "total_labor_cost": 0, "total_cost": 0, "tax_amount": 0, "final_cost": 0,
             "is_reform": False, "total_non_taxable": 0,
             "lignes_pieces": [_line("aile avant", "part", 2800, "original"), _line("tolerie", "labor", 600, hours=2)],
             "lignes_mo": []}
    final = {"id": "CH-SYN-FINAL", "status": final_status, "is_final": True, "scenario_type": "replacement",
             "total_parts_cost": 1000, "total_labor_cost": 1380, "total_cost": 2380, "tax_amount": 476,
             "final_cost": 2856, "is_reform": False, "total_non_taxable": 0,
             "lignes_pieces": [_line("peinture", "labor", 480, hours=8),
                               _line("pare-choc avant", "part", 1000, "adaptable"),
                               _line("carrosserie", "labor", 900, hours=15)],
             "lignes_mo": []}
    return {
        "dossier": {"id_sinistre": id_sinistre, "mission_type": "normal", "incident_description": None,
                    "is_reform": False},
        "vehicule": {"license_plate": plate},
        "chiffrages": [draft, final],
        "observations_expert": {"rapport_extractions": [{"numero_dossier": mission_ref,
                                                         "numero_sinistre": claim_ref}]},
    }


def _build(payload):
    return default_registry().get("mission_normal")(parse_wexia(copy.deepcopy(payload)))


@pytest.mark.parametrize("status", ["submitted", "draft", "pending"])
def test_no_approved_estimate_means_no_plan(status):
    with pytest.raises(PlanBuildError):
        _build(synthetic_dossier(status))


def test_the_approved_estimate_gives_exactly_the_expected_plan():
    plan = _build(synthetic_dossier())
    assert plan.is_writeable and plan.needs_review == ()
    assert [(s.rubrique_id.value, s.ht.amount, s.tva.amount) for s in plan.steps] == EXPECTED
    assert all(s.vetuste.amount == 0 for s in plan.steps)
    assert sum((s.ht.amount for s in plan.steps), Decimal(0)) == Decimal("2380.00")
    assert sum((s.tva.amount for s in plan.steps), Decimal(0)) == Decimal("476.00")
    assert sum((s.ht.amount + s.tva.amount for s in plan.steps), Decimal(0)) == Decimal("2856.00")
    assert mode_normal_canary_refusal(plan) is None
