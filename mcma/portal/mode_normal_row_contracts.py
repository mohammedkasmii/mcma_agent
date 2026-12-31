"""
mcma.portal.mode_normal_row_contracts -- the Mode Normal repair-row
requests, as OBSERVED LIVE, for the supervised Mode Normal canary only.

Source: a browser capture (HAR) of an authorized employee adding and
editing repair rows on a real MCMA mission, reviewed 2026-12-28. Only
SHAPES were transcribed -- method, path, content type, body field names,
response keys -- plus the portal's own rubrique dropdown labels (a fixed
catalog, not claim data). No value of any claim was copied.

What the capture showed, per added row:

  1. POST /SinAuto_MCMA/gestion/reparation/listeRubriqueFactureDet/
     (X-Requested-With, no content type, no body) -> 200, a JSON list of
     {IdRubrique, LibRubrique}: the editing row's rubrique dropdown;
  2. POST .../gestionExpert/createRapportDefDet, urlencoded, exactly the
     eleven fields of ROW_CREATE_BODY_FIELDS, IdRapportDefDet empty ->
     200 {"isError": false, "msg": ..., "statut": "success",
     "IdRapportDefDet": "<new row id>"};
  3. POST .../gestionExpert/listeRapportDefDet (IdMission) -> the table
     reload (already sinauto_contracts.mission_saved_rows_contract).

The same capture showed a row edited and removed:

  4. POST .../gestionExpert/updateRapportDefDet, urlencoded, exactly the
     nine fields of ROW_UPDATE_BODY_FIELDS (IdMission included), the
     IdRapportDefDet of a row in the mission's table -> 200
     {"isError": false, "msg": ..., "statut": "success"}, then the
     table reload;
  5. POST .../gestionExpert/deleteRapportDefDet, urlencoded, exactly the
     eight fields of ROW_DELETE_BODY_FIELDS (NO IdMission), the
     IdRapportDefDet of a row in the mission's table -> the same answer.

Nothing here authorizes a request by itself. The canary policy
(mcma.portal.canary_network) admits the AGENT's create only inside the
one row window the adapter opened for one planned row, and only when
every bound value -- mission, rubrique, label, amounts, an empty row id --
equals the plan. The agent never updates or deletes a row. Only after the
employee's "Prendre la main" (MANUAL) does the policy admit her own
creates, updates and deletes, each bound to the verified mission and its
own table. mcma.portal.writer and every other EXECUTE path never import
this.
"""

from __future__ import annotations

from mcma.domain.normalize import normalize_text
from mcma.portal.contracts import RouteContract
from mcma.portal.sinauto_contracts import MCMA_BASE, sinauto_allowed_host

RUBRIQUE_LIST_ROUTE = f"{MCMA_BASE}/gestion/reparation/listeRubriqueFactureDet"
RUBRIQUE_LIST_OPERATION = "mode_normal_rubrique_list"

ROW_CREATE_ROUTE = f"{MCMA_BASE}/expertise/gestionExpert/createRapportDefDet"
ROW_CREATE_OPERATION = "mode_normal_row_create"
ROW_CREATE_BODY_FIELDS: tuple[str, ...] = (
    "IdRapportDefDet", "LibRubrique", "IdRubrique", "MontantHT", "Taxe", "MontantTTC",
    "TauxVetuste", "MontantVetuste", "edit", "delete", "IdMission",
)
ROW_CREATE_SUCCESS_STATUT = "success"

ROW_UPDATE_ROUTE = f"{MCMA_BASE}/expertise/gestionExpert/updateRapportDefDet"
ROW_UPDATE_OPERATION = "mode_normal_row_update"
ROW_UPDATE_BODY_FIELDS: tuple[str, ...] = (
    "IdRapportDefDet", "IdRubrique", "LibRubrique", "MontantHT", "Taxe", "MontantTTC",
    "TauxVetuste", "MontantVetuste", "IdMission",
)

ROW_DELETE_ROUTE = f"{MCMA_BASE}/expertise/gestionExpert/deleteRapportDefDet"
ROW_DELETE_OPERATION = "mode_normal_row_delete"
ROW_DELETE_BODY_FIELDS: tuple[str, ...] = (
    "IdRapportDefDet", "IdRubrique", "LibRubrique", "MontantHT", "Taxe", "MontantTTC",
    "TauxVetuste", "MontantVetuste",
)

# The portal's own dropdown labels (listeRubriqueFactureDet), normalized,
# for the rubriques the canary may write (mcma.domain.rubriques'
# MODE_NORMAL_TVA_RATES). The page posts the selected option's text as
# LibRubrique; the policy compares it to this, never to the internal
# catalog, whose wording differs from the portal's for several rubriques.
_LIVE_DROPDOWN_LABELS = {
    "1": "FOURNITURES CARROSSERIE (ORIGINES)",
    "2": "FOURNITURES CARROSSERIE (ADAPTABLES) ",
    "3": "FOURNITURES CARROSSERIE (R\u00c9CUP\u00c9RABLES)",
    "7": "MAIN D'OEUVRE CARROSSERIE ",
    "8": "MAIN D''OEUVRE M\u00c9CANIQUE",
    "12": "MAIN D''OEUVRE PEINTURE ",
    "16": "PEINTURES ET INGR\u00c9DIENTS",
    "28": "MAIN D'OEUVRE \u00c9L\u00c9CTRIQUE",
}
ROW_LABEL_KEYS: dict[str, str] = {k: normalize_text(v) for k, v in _LIVE_DROPDOWN_LABELS.items()}


def rubrique_list_contract(host: str) -> RouteContract:
    host = sinauto_allowed_host(host)
    return RouteContract(
        host=host, route=RUBRIQUE_LIST_ROUTE, method="POST", query_fields=frozenset(), content_type=None,
        body_fields=frozenset(), capability="read", operation_type=RUBRIQUE_LIST_OPERATION,
    )


def row_create_contract(host: str) -> RouteContract:
    """Field NAMES only; every value is bound by the canary policy."""
    host = sinauto_allowed_host(host)
    return RouteContract(
        host=host, route=ROW_CREATE_ROUTE, method="POST", query_fields=frozenset(),
        content_type="application/x-www-form-urlencoded", body_fields=frozenset(ROW_CREATE_BODY_FIELDS),
        capability="write", operation_type=ROW_CREATE_OPERATION, workflow="MODE_NORMAL",
    )


def _row_change_contract(host: str, route: str, fields: tuple, operation: str) -> RouteContract:
    host = sinauto_allowed_host(host)
    return RouteContract(
        host=host, route=route, method="POST", query_fields=frozenset(),
        content_type="application/x-www-form-urlencoded", body_fields=frozenset(fields),
        capability="write", operation_type=operation, workflow="MODE_NORMAL",
    )


def row_update_contract(host: str) -> RouteContract:
    """The employee's own row edit, in MANUAL only. Field NAMES only."""
    return _row_change_contract(host, ROW_UPDATE_ROUTE, ROW_UPDATE_BODY_FIELDS, ROW_UPDATE_OPERATION)


def row_delete_contract(host: str) -> RouteContract:
    """The employee's own row removal, in MANUAL only. Field NAMES only."""
    return _row_change_contract(host, ROW_DELETE_ROUTE, ROW_DELETE_BODY_FIELDS, ROW_DELETE_OPERATION)
