"""The supervised Mode Normal canary's network policy, decision by decision.

Pure: no browser. Requests are described as RequestFacts exactly as the
shared route handler (mcma.portal.sinauto_mission_read) extracts them.

While looking the mission up, the canary policy IS the DRY_RUN lookup:
an embedded SinAutoMissionReadPolicy decides every document and XHR."""

import pytest

from decimal import Decimal
from urllib.parse import urlencode

from mcma.portal.canary_network import (
    HUMAN_SAVE,
    MISSION_FORM_FIELD_NAMES,
    CanaryPhase,
    CanaryPolicyError,
    ModeNormalCanaryNetworkPolicy,
    RequestFacts,
    RowCreateExpectation,
    body_field_names,
    normalize_evidence_path,
    parse_row_create_response,
    row_create_refusal,
)
from mcma.portal.contracts import RouteContract
from mcma.portal.sinauto_contracts import DEFAULT_SINAUTO_HOST, identity_read_contracts
from mcma.portal.sinauto_mission_read import SinAutoCandidate, UnexpectedRedirect

HOST = DEFAULT_SINAUTO_HOST
BASE = f"https://{HOST}"
SEARCH_PAGE = "/SinAuto_MCMA/expertise/frontexpert"
SEARCH_POST = "/SinAuto_MCMA/expertise/FrontExpert/listeMissions"
OPEN = "/SinAuto_MCMA/expertise/gestionExpert/getSinistre/idSinistre/11/idMission/22/rubrique/gestionExpert-index"
INDEX = "/SinAuto_MCMA/expertise/gestionExpert/index"
FORM = "/SinAuto_MCMA/expertise/gestionExpert/getMission/idMission/22"
ROWS = "/SinAuto_MCMA/expertise/gestionExpert/listeRapportDefDet"
SAVE = "/SinAuto_MCMA/expertise/gestionExpert/createRapportDefDet"
DROPDOWN = "/SinAuto_MCMA/gestion/reparation/listeRubriqueFactureDet/"
EXPECT_7 = RowCreateExpectation(rubrique="7", ht=Decimal("1200.00"), tva=Decimal("240.00"))
SUCCESS = '{"isError":false,"msg":"ok","statut":"success","IdRapportDefDet":"6100001"}'
FORM_CT = "application/x-www-form-urlencoded; charset=UTF-8"


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def _policy(clock=None, **kw):
    return ModeNormalCanaryNetworkPolicy(identity_read_contracts(HOST), clock=clock or Clock(), **kw)


def _facts(url, method="GET", rtype="document", *, nav=None, main=True, ctype=None, body=None, xrw=None):
    return RequestFacts(url=url, method=method, resource_type=rtype,
                        is_navigation=(rtype == "document") if nav is None else nav,
                        is_main_frame=main, content_type=ctype, post_data=body, requested_with=xrw)


def _doc(path, *, main=True):
    return _facts(BASE + path, main=main)


def _static(path, rtype="script", host=HOST):
    return _facts(f"https://{host}{path}", rtype=rtype)


def _xhr(path, method="POST", body: str | None = "IdRubrique=3&MontantHT=5000.00", ctype: str | None = FORM_CT,
         *, main=True, rtype="xhr", xrw: str | None = "XMLHttpRequest"):
    return _facts(BASE + path, method, rtype, main=main, ctype=ctype, body=body, xrw=xrw)


def _search_post(**kw):
    return _xhr(SEARCH_POST, body="ReferenceCie=&TypeMission=&Modereparation=&Matricule=11111", rtype="fetch", **kw)


def _form_load(ctype: str | None = None, **kw):
    return _xhr(FORM, body=None, ctype=ctype, **kw)


def _rows_read(body="IdMission=22", **kw):
    return _xhr(ROWS, body=body, **kw)


def _create_fields(**overrides) -> list:
    fields = {"IdRapportDefDet": "", "LibRubrique": "MAIN D'OEUVRE CARROSSERIE ", "IdRubrique": "7",
              "MontantHT": "1200.00", "Taxe": "240.00", "MontantTTC": "1440.00", "TauxVetuste": "",
              "MontantVetuste": "", "edit": "", "delete": "", "IdMission": "22"}
    for name, value in overrides.items():
        if value is None:
            fields.pop(name)
        else:
            fields[name] = value
    return list(fields.items())


def _create(**overrides):
    return _xhr(SAVE, body=urlencode(_create_fields(**overrides)))


def _dropdown(**kw):
    return _xhr(DROPDOWN, body=None, ctype=None, **kw)


def _candidate():
    return SinAutoCandidate(id_sinistre=11, id_mission=22, reference_mission="MCMTEST00001",
                            reference_cie="SIN-TEST-0001", matricule="11111-A-1")


def _at_index(policy=None):
    """The lookup driven the way open_verified_mission drives it, up to
    the admitted index document."""
    policy = policy or _policy()
    assert policy.decide(_doc(SEARCH_PAGE)).allow
    policy.begin_search()
    assert policy.decide(_search_post()).allow
    assert policy.authorize_candidate(_candidate()) == (OPEN, INDEX, FORM)
    decision = policy.decide(_doc(OPEN))
    assert decision.allow and decision.redirect_to == INDEX
    policy.redirect_verified = True  # what the shared handler does for the exact 302
    policy.begin_index()
    assert policy.decide(_doc(INDEX)).allow
    return policy


def _in_mission(policy=None):
    policy = _at_index(policy)
    policy.enter_mission()
    return policy


# --------------------------------------------------------------------- #
# Construction and host pinning
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("host", ["evil.example.test", "sinauto.mamda-mcma.ma.evil.test", "10.0.0.5"])
def test_policy_refuses_any_unreviewed_host(host):
    with pytest.raises(CanaryPolicyError):
        ModeNormalCanaryNetworkPolicy(identity_read_contracts(), host=host)


def test_loopback_is_the_isolated_test_portal_over_http_only():
    loopback = "127.0.0.1:8080"
    policy = ModeNormalCanaryNetworkPolicy(identity_read_contracts(loopback), host=loopback, clock=Clock())
    assert policy.decide(_facts(f"http://{loopback}{SEARCH_PAGE}")).allow
    policy = ModeNormalCanaryNetworkPolicy(identity_read_contracts(loopback), host=loopback, clock=Clock())
    assert not policy.decide(_facts(f"https://{loopback}{SEARCH_PAGE}")).allow
    assert not policy.decide(_facts(f"http://127.0.0.1:8081{SEARCH_PAGE}")).allow


def test_policy_refuses_non_read_or_old_search_contracts():
    write = RouteContract(
        host=HOST, route=SAVE, method="POST", query_fields=frozenset(), content_type=None,
        body_fields=frozenset(), capability="row_write", operation_type="x", workflow="MODE_NORMAL",
    )
    with pytest.raises(CanaryPolicyError):
        ModeNormalCanaryNetworkPolicy((write,))
    page, search = identity_read_contracts(HOST)
    import dataclasses
    two_fields = dataclasses.replace(search, body_fields=frozenset({"Matricule", "ReferenceCie"}))
    with pytest.raises(CanaryPolicyError):
        ModeNormalCanaryNetworkPolicy((page, two_fields))


@pytest.mark.parametrize("url", [
    f"http://{HOST}{SEARCH_PAGE}",                 # not https
    f"https://evil.example{SEARCH_PAGE}",           # other host
    f"https://{HOST}.evil.example{SEARCH_PAGE}",    # suffix trick
    f"https://user:pw@{HOST}{SEARCH_PAGE}",         # userinfo
    f"https://{HOST}:8443{SEARCH_PAGE}",            # other port
])
def test_only_the_exact_pinned_https_origin_is_ever_allowed(url):
    policy = _policy()
    assert policy.decide(_facts(url)).allow is False
    assert policy.has_violation


# --------------------------------------------------------------------- #
# SEARCH: the DRY_RUN lookup, step by step
# --------------------------------------------------------------------- #


def test_lookup_admits_each_captured_step_once_plus_static():
    policy = _policy()
    assert policy.decide(_doc(SEARCH_PAGE)).allow
    for rtype in ("script", "stylesheet", "image", "font"):
        assert policy.decide(_static(f"/SinAuto_MCMA/assets/app.{rtype}", rtype)).allow
    assert not policy.decide(_doc(SEARCH_PAGE)).allow  # single-use
    assert policy.violations == ("UNEXPECTED_NAVIGATION",)


def test_only_the_search_landing_page_is_served_inert():
    """The search page is fetched but never rendered (no page script or
    background request of its own); the open keeps its redirect check and
    the verified index is the real page."""
    policy = _policy()
    page = policy.decide(_doc(SEARCH_PAGE))
    assert page.allow and page.inert and page.redirect_to is None
    policy.begin_search()
    search = policy.decide(_search_post())
    assert search.allow and not search.inert
    policy.authorize_candidate(_candidate())
    opened = policy.decide(_doc(OPEN))
    assert opened.allow and not opened.inert and opened.redirect_to == INDEX
    policy.redirect_verified = True
    policy.begin_index()
    index = policy.decide(_doc(INDEX))
    assert index.allow and not index.inert
    assert not policy.decide(_static("/SinAuto_MCMA/js/app.js")).inert
    assert not policy.decide(_form_load()).inert


def test_background_requests_of_the_search_page_stay_violations():
    """Rendering the page inert is what keeps them from being sent; the
    guard still refuses each one if it ever were."""
    for path, reason in ((SEARCH_POST, "UNEXPECTED_REQUEST"),
                         ("/SinAuto_MCMA/expertise/FrontExpert/listeMissionExpert", "UNEXPECTED_REQUEST"),
                         ("/SinAuto_MCMA/expertise/notification/alerte", "UNEXPECTED_REQUEST"),
                         ("/SinAuto_MCMA/expertise/ged/liste", "FINAL_ACTION")):
        policy = _policy()
        policy.decide(_doc(SEARCH_PAGE))
        assert not policy.decide(_xhr(path, body="sEcho=1&iDisplayStart=0", rtype="xhr")).allow
        assert policy.violations == (reason,)


_INDEX_BACKGROUND = [
    ("POST", "/SinAuto_MCMA/expertise/gestionExpert/listeMissionExpert"),
    ("GET", "/SinAuto_MCMA/expertise/notification/ged"),
    ("GET", "/SinAuto_MCMA/expertise/notification/alerte"),
]


def _background(method, path, rtype="xhr"):
    body = "sEcho=1" if method == "POST" else None
    return _xhr(path, method, body=body, ctype=FORM_CT if body else None, rtype=rtype)


@pytest.mark.parametrize("method,path", _INDEX_BACKGROUND)
@pytest.mark.parametrize("rtype", ["xhr", "fetch"])
def test_the_index_pages_known_background_requests_are_denied_without_violation_while_it_initializes(
    method, path, rtype,
):
    policy = _at_index()
    decision = policy.decide(_background(method, path, rtype))
    assert not decision.allow
    assert policy.last_record.reason == "INDEX_INIT_BACKGROUND_DENIED"
    assert policy.violations == ()
    assert policy.decide(_form_load()).allow
    policy.enter_mission()  # a clean lookup: the tolerated denials are not violations


@pytest.mark.parametrize("method,path", _INDEX_BACKGROUND)
def test_the_index_pages_background_requests_are_fatal_everywhere_else(method, path):
    # before the index (search page)
    policy = _policy()
    policy.decide(_doc(SEARCH_PAGE))
    assert not policy.decide(_background(method, path)).allow
    assert policy.violations == ("BLOCKED_BACKGROUND_REQUEST",)
    # after the mission is entered
    policy = _in_mission()
    assert not policy.decide(_background(method, path)).allow
    assert policy.violations == ("BLOCKED_BACKGROUND_REQUEST",)
    # inside a row window: still blocked, never counted as a window request
    policy = _in_mission()
    policy.open_row_window(0)
    assert not policy.decide(_background(method, path)).allow
    assert policy.violations == ("BLOCKED_BACKGROUND_REQUEST",)


@pytest.mark.parametrize("facts", [
    _doc("/SinAuto_MCMA/expertise/notification/alerte"),  # a navigation
    _static("/SinAuto_MCMA/expertise/notification/ged", "image"),  # another shape
    _xhr("/SinAuto_MCMA/expertise/notification/alerte", "POST", body="a=1"),  # another method
    _xhr("/SinAuto_MCMA/expertise/gestionExpert/listeMissionExpert", "GET", body=None, ctype=None),
    _xhr("/SinAuto_MCMA/expertise/notification/count", "GET", body=None, ctype=None),  # another path
    _xhr("/SinAuto_MCMA/expertise/notification/alerte", "GET", body=None, ctype=None, main=False),  # sub-frame
])
def test_only_the_exact_pairs_as_xhr_are_tolerated_during_index_initialization(facts):
    policy = _at_index()
    assert not policy.decide(facts).allow
    assert policy.has_violation


FAVICON = "/SinAuto_MCMA/public/images/logo-mcma.ico"


def _favicon(path=FAVICON, method="GET", rtype="other", **kw):
    return _facts(BASE + path, method, rtype, nav=kw.pop("nav", False), **kw)


def _favicon_states():
    at_index = _at_index()
    mission = _in_mission()
    window = _in_mission()
    window.open_row_window(0, EXPECT_7)
    review = _in_mission()
    review.enter_review()
    return {"index": at_index, "mission": mission, "window": window, "review": review}


@pytest.mark.parametrize("state", ["index", "mission", "window", "review"])
def test_the_page_favicon_is_denied_without_violation_from_the_index_on(state):
    policy = _favicon_states()[state]
    for main in (True, False):  # the browser's own fetch; denied whichever frame it is attributed to
        decision = policy.decide(_favicon(main=main))
        assert decision.allow is False
    assert not policy.has_violation
    assert [r["reason"] for r in policy.evidence() if r["reason"] == "FAVICON_DENIED"] == ["FAVICON_DENIED"] * 2


def test_the_favicon_before_the_index_stays_fatal():
    policy = _policy()
    policy.decide(_doc(SEARCH_PAGE))
    assert policy.decide(_favicon()).allow is False
    assert policy.violations == ("UNEXPECTED_REQUEST",)


@pytest.mark.parametrize("facts", [
    _favicon("/SinAuto_MCMA/public/images/nv_mission_aae.wav"),
    _favicon("/SinAuto_MCMA/public/images/logo-mcma.jpg"),
    _favicon("/SinAuto_MCMA/favicon.ico"),
    _favicon(FAVICON + "?v=2"),
    _favicon(method="POST"),
    _favicon(body="a=1"),
    _favicon(rtype="media"),
    _favicon(rtype="document", nav=True),
], ids=["sound", "other-image", "root-favicon", "query", "post", "body", "media", "navigation"])
def test_anything_but_the_exact_favicon_stays_fatal(facts):
    policy = _in_mission()
    assert policy.decide(facts).allow is False
    assert policy.has_violation


def test_form_read_completion_needs_an_admitted_200_answer():
    policy = _at_index()
    assert not policy.form_read_completed
    decision = policy.decide(_form_load())
    policy.note_status(decision.token, 500)
    assert not policy.form_read_completed
    decision = policy.decide(_form_load())
    policy.note_status(decision.token, 200)
    assert policy.form_read_completed


def test_lookup_search_needs_its_phase_the_header_and_the_four_fields():
    policy = _policy()
    assert not policy.decide(_search_post()).allow  # before begin_search
    policy = _policy()
    policy.decide(_doc(SEARCH_PAGE))
    policy.begin_search()
    assert not policy.decide(_search_post(xrw=None)).allow
    policy = _policy()
    policy.decide(_doc(SEARCH_PAGE))
    policy.begin_search()
    assert not policy.decide(_xhr(SEARCH_POST, body="Matricule=11111&ReferenceCie=", rtype="fetch")).allow


def test_the_open_is_admitted_only_for_the_authorized_candidate_and_names_its_redirect():
    policy = _policy()
    policy.decide(_doc(SEARCH_PAGE))
    policy.begin_search()
    policy.decide(_search_post())
    policy.authorize_candidate(_candidate())
    other = OPEN.replace("/idMission/22/", "/idMission/23/")
    assert not policy.decide(_doc(other)).allow
    policy = _policy()
    policy.decide(_doc(SEARCH_PAGE))
    policy.begin_search()
    policy.decide(_search_post())
    policy.authorize_candidate(_candidate())
    decision = policy.decide(_doc(OPEN))
    assert decision.allow and decision.redirect_to == INDEX


def test_the_index_needs_the_verified_redirect():
    policy = _policy()
    policy.decide(_doc(SEARCH_PAGE))
    policy.begin_search()
    policy.decide(_search_post())
    policy.authorize_candidate(_candidate())
    policy.decide(_doc(OPEN))
    assert not policy.decide(_doc(INDEX)).allow  # still OPEN
    with pytest.raises(UnexpectedRedirect):
        policy.begin_index()  # the 302 was never verified


def test_lookup_steps_are_unreachable_once_the_mission_is_entered():
    policy = _in_mission()
    with pytest.raises(CanaryPolicyError):
        policy.begin_search()
    with pytest.raises(CanaryPolicyError):
        policy.authorize_candidate(_candidate())
    assert not policy.decide(_search_post()).allow
    assert not policy.decide(_doc(OPEN)).allow


def test_mission_requires_a_completed_clean_lookup():
    policy = _policy()
    with pytest.raises(CanaryPolicyError):
        policy.enter_mission()
    policy = _at_index()
    policy.decide(_xhr("/SinAuto_MCMA/other"))  # violation
    with pytest.raises(CanaryPolicyError):
        policy.enter_mission()


# --------------------------------------------------------------------- #
# The mission page's own reads
# --------------------------------------------------------------------- #


def test_page_reads_are_denied_until_the_index_is_admitted():
    policy = _policy()
    policy.decide(_doc(SEARCH_PAGE))
    policy.begin_search()
    policy.decide(_search_post())
    policy.authorize_candidate(_candidate())
    assert not policy.decide(_form_load()).allow
    assert not policy.decide(_rows_read()).allow


def test_page_reads_of_the_authorized_mission_are_allowed_repeatedly():
    policy = _at_index()
    assert policy.decide(_form_load()).allow                       # fired while the index loads
    assert policy.decide(_form_load(ctype=FORM_CT)).allow          # an empty POST labelled as a form
    policy.enter_mission()
    for _ in range(5):
        assert policy.decide(_rows_read()).allow
        assert policy.decide(_form_load()).allow
    assert not policy.has_violation
    reasons = {r["reason"] for r in policy.evidence()}
    assert {"MISSION_FORM_READ", "MISSION_SAVED_ROWS_READ"} <= reasons


@pytest.mark.parametrize("facts", [
    _rows_read("IdMission=23"),                     # another mission
    _rows_read("IdMission=22&IdMission=22"),        # repeated field
    _rows_read("IdMission=22&x=1"),                 # extra field
    _rows_read("IdMission="),                       # blank
    _xhr(ROWS, method="GET", body=None, ctype=None),  # not the captured POST
    _xhr(FORM, body="a=1"),                         # the form load never carries a body
    _form_load(xrw=None),                           # nor drops the XHR header
    _xhr(FORM.replace("/22", "/23"), body=None, ctype=None),  # another mission's form
    _xhr(ROWS + "?IdMission=22", body="IdMission=22"),          # a query string
])
def test_page_reads_are_exact(facts):
    policy = _in_mission()
    assert policy.decide(facts).allow is False
    assert policy.has_violation


@pytest.mark.parametrize("facts,reason", [
    (_xhr(SAVE), "XHR_OUTSIDE_WINDOW"),
    (_xhr(SAVE, method="GET", body=None, ctype=None, rtype="fetch"), "XHR_OUTSIDE_WINDOW"),
    (_doc("/SinAuto_MCMA/other/page"), "UNEXPECTED_NAVIGATION"),
    (_static("/x.js", host="cdn.example"), "CROSS_ORIGIN"),
    (_facts(BASE + "/frame.js", rtype="script", main=False), "SUB_FRAME"),
    (_facts(BASE + "/x", rtype="other", nav=False), "UNEXPECTED_REQUEST"),
])
def test_mission_phase_denies_everything_unreviewed_and_records_a_violation(facts, reason):
    policy = _in_mission()
    assert policy.decide(facts).allow is False
    assert policy.violations == (reason,)
    assert policy.evidence()[-1]["reason"] == reason


# --------------------------------------------------------------------- #
# ROW_WINDOW
# --------------------------------------------------------------------- #


def test_row_window_admits_exactly_one_create_bound_to_the_planned_row_and_closes():
    policy = _in_mission()
    policy.open_row_window(0, EXPECT_7)
    decision = policy.decide(_create())
    assert decision.allow and decision.capture_body
    assert policy.decide(_rows_read()).allow  # the page's table reload, and the canary's read-back
    policy.note_status(decision.token, 200)
    policy.note_body(decision.token, SUCCESS)
    outcome = policy.row_create_outcome()
    assert (outcome.sent, outcome.status, outcome.row_id, outcome.refusal) == (True, 200, "6100001", None)
    policy.close_row_window()
    assert policy.phase is CanaryPhase.MISSION
    assert policy.decide(_create()).allow is False
    assert policy.violations == ("XHR_OUTSIDE_WINDOW",)


def test_a_second_create_in_one_window_is_denied():
    policy = _in_mission()
    policy.open_row_window(0, EXPECT_7)
    assert policy.decide(_create()).allow
    assert policy.decide(_create()).allow is False
    assert policy.violations == ("WINDOW_CAP",)


def test_a_window_opened_without_a_planned_row_admits_no_create():
    policy = _in_mission()
    policy.open_row_window(0)
    assert policy.decide(_create()).allow is False
    assert policy.violations == ("WINDOW_NOT_ARMED",)


@pytest.mark.parametrize("overrides,reason", [
    ({"IdMission": "23"}, "ROW_CREATE_MISSION"),
    ({"IdRapportDefDet": "6100000"}, "ROW_CREATE_NOT_NEW"),
    ({"IdRubrique": "8"}, "ROW_CREATE_RUBRIQUE"),
    ({"LibRubrique": "MAIN D''OEUVRE PEINTURE "}, "ROW_CREATE_LABEL"),
    ({"MontantHT": "1200.01"}, "ROW_CREATE_AMOUNT"),
    ({"Taxe": ""}, "ROW_CREATE_AMOUNT"),
    ({"MontantTTC": "1440.000000001"}, "ROW_CREATE_AMOUNT"),
    ({"MontantHT": "1 200,00"}, "ROW_CREATE_AMOUNT"),
    ({"TauxVetuste": "5"}, "ROW_CREATE_VETUSTE"),
    ({"delete": "x"}, "ROW_CREATE_FIELDS"),
    ({"Extra": "1"}, "WINDOW_NOT_ROW_CREATE"),
    ({"edit": None}, "WINDOW_NOT_ROW_CREATE"),
])
def test_a_create_that_differs_from_the_planned_row_is_denied(overrides, reason):
    policy = _in_mission()
    policy.open_row_window(0, EXPECT_7)
    assert policy.decide(_create(**overrides)).allow is False
    assert policy.violations == (reason,)
    assert policy.row_create_outcome().sent is False


def test_the_create_binding_accepts_the_captured_value_forms():
    assert row_create_refusal(_create_fields(MontantHT="1200", Taxe="240", MontantTTC="1440"), EXPECT_7, 22) is None
    assert row_create_refusal(_create_fields(TauxVetuste="0", MontantVetuste="0"), EXPECT_7, 22) is None
    assert row_create_refusal(_create_fields(LibRubrique="Main d'oeuvre carrosserie"), EXPECT_7, 22) is None
    zero_tax = RowCreateExpectation(rubrique="3", ht=Decimal("5000.00"), tva=Decimal("0"))
    fields = _create_fields(IdRubrique="3", LibRubrique="FOURNITURES CARROSSERIE (R\u00c9CUP\u00c9RABLES)",
                            MontantHT="5000.00", Taxe="", MontantTTC="5000.00")
    assert row_create_refusal(fields, zero_tax, 22) is None
    unlabelled = RowCreateExpectation(rubrique="22", ht=Decimal("1"), tva=Decimal("0"))
    assert row_create_refusal(_create_fields(IdRubrique="22"), unlabelled, 22) == "ROW_CREATE_LABEL"
    duplicated = _create_fields() + [("IdMission", "22")]
    assert row_create_refusal(duplicated, EXPECT_7, 22) == "ROW_CREATE_FIELDS"


@pytest.mark.parametrize("text,expected", [
    (SUCCESS, ("6100001", None)),
    ('{"isError":false,"statut":"success","IdRapportDefDet":6100001}', ("6100001", None)),
    ('{"isError":true,"statut":"error","IdRapportDefDet":"6100001"}', (None, "ROW_CREATE_REJECTED")),
    ('{"isError":"false","statut":"success","IdRapportDefDet":"6100001"}', (None, "ROW_CREATE_REJECTED")),
    ('{"isError":false,"statut":"success"}', (None, "ROW_CREATE_RESPONSE_UNREADABLE")),
    ('{"isError":false,"statut":"success","IdRapportDefDet":"61-1"}', (None, "ROW_CREATE_RESPONSE_UNREADABLE")),
    ('{"isError":false,"statut":"success","IdRapportDefDet":true}', (None, "ROW_CREATE_RESPONSE_UNREADABLE")),
    ("<html>login</html>", (None, "ROW_CREATE_RESPONSE_UNREADABLE")),
    ("x" * 5000, (None, "ROW_CREATE_RESPONSE_UNREADABLE")),
])
def test_the_create_answer_is_parsed_exactly(text, expected):
    assert parse_row_create_response(text) == expected


def test_a_create_answered_with_an_error_status_never_yields_a_row_id():
    policy = _in_mission()
    policy.open_row_window(0, EXPECT_7)
    decision = policy.decide(_create())
    policy.note_status(decision.token, 500)
    policy.note_body(decision.token, SUCCESS)
    outcome = policy.row_create_outcome()
    assert outcome.row_id is None and outcome.refusal == "ROW_CREATE_REJECTED"


def test_only_the_create_and_the_table_reload_ask_for_their_answer():
    policy = _in_mission()
    assert policy.decide(_rows_read()).capture_body is True   # this mission's row ids
    assert policy.decide(_form_load()).capture_body is False
    policy.arm_row(0)
    assert policy.decide(_dropdown()).capture_body is False


def test_the_dropdown_read_is_admitted_once_per_armed_row_only():
    policy = _in_mission()
    assert policy.decide(_dropdown()).allow is False  # not armed
    assert policy.violations == ("XHR_OUTSIDE_WINDOW",)
    policy = _in_mission()
    policy.arm_row(0)
    assert policy.decide(_dropdown()).allow
    assert policy.decide(_dropdown()).allow is False  # a second one
    policy = _in_mission()
    policy.arm_row(0)
    assert policy.decide(_dropdown(xrw=None)).allow is False
    policy = _in_mission()
    policy.arm_row(0)
    assert policy.decide(_xhr(DROPDOWN, body="IdRubrique=1")).allow is False
    policy = _in_mission()
    policy.arm_row(0)
    policy.open_row_window(0, EXPECT_7)  # the window disarms: only the create from here
    assert policy.decide(_dropdown()).allow is False
    assert policy.violations == ("WINDOW_NOT_ROW_CREATE",)


def test_a_row_may_be_armed_only_from_a_clean_mission_phase():
    with pytest.raises(CanaryPolicyError):
        _at_index().arm_row(0)
    policy = _in_mission()
    policy.decide(_create())  # violation
    with pytest.raises(CanaryPolicyError):
        policy.arm_row(0)


@pytest.mark.parametrize("kind", ["update", "delete"])
def test_the_agent_never_edits_or_deletes_a_row(kind):
    """Even in the exact captured shape, for a row of this mission: only
    the employee, after Prendre la main, may."""
    request = _row_update() if kind == "update" else _row_delete()
    for phase in ("mission", "window", "review"):
        policy = _in_mission()
        _learn_rows(policy)
        if phase == "window":
            policy.open_row_window(0, EXPECT_7)
        elif phase == "review":
            policy.enter_review()
        assert policy.decide(request).allow is False


def test_row_window_expires():
    clock = Clock()
    policy = _in_mission(_policy(clock, max_window_seconds=5))
    policy.open_row_window(0, EXPECT_7)
    clock.now += 6
    assert policy.decide(_create()).allow is False
    assert policy.violations == ("WINDOW_EXPIRED",)


@pytest.mark.parametrize("facts,reason", [
    (_xhr(SAVE, method="PUT"), "WINDOW_NOT_ROW_CREATE"),
    (_xhr(SAVE, method="DELETE"), "WINDOW_NOT_ROW_CREATE"),
    (_xhr(SAVE, method="GET", body=None, ctype=None), "WINDOW_NOT_ROW_CREATE"),
    (_xhr(SAVE, ctype="multipart/form-data; boundary=x", body="--x"), "WINDOW_NOT_ROW_CREATE"),
    (_xhr(SAVE, xrw=None), "WINDOW_NOT_ROW_CREATE"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/other"), "WINDOW_NOT_ROW_CREATE"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/soumettreRapport"), "FINAL_ACTION"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/validerRapport"), "FINAL_ACTION"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/enregistrer"), "FINAL_ACTION"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/cloture"), "FINAL_ACTION"),
    (_xhr("/SinAuto_MCMA/expertise/ged/upload"), "FINAL_ACTION"),
    (_doc("/SinAuto_MCMA/expertise/somewhere"), "UNEXPECTED_NAVIGATION"),
    (_xhr(SAVE, main=False), "SUB_FRAME"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/expertEnregistrerMission"), "FINAL_ENDPOINT"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/validerDevis"), "FINAL_ENDPOINT"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/cloturerMission"), "FINAL_ENDPOINT"),
    (_xhr("/SinAuto_MCMA/expertise/ged/ajouterDocument"), "FINAL_ENDPOINT"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/updateMontantChargeMutuelle"), "CHARGE_SPLIT"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/setChargeSocietaire"), "CHARGE_SPLIT"),
])
def test_row_window_still_denies_every_forbidden_shape(facts, reason):
    policy = _in_mission()
    policy.open_row_window(0, EXPECT_7)
    assert policy.decide(facts).allow is False
    assert policy.violations == (reason,)


def test_no_window_may_open_after_a_violation_or_outside_mission():
    policy = _at_index()
    with pytest.raises(CanaryPolicyError):
        policy.open_row_window(0)  # still SEARCH
    policy = _in_mission()
    policy.decide(_xhr(SAVE))  # violation
    with pytest.raises(CanaryPolicyError):
        policy.open_row_window(0)


# --------------------------------------------------------------------- #
# REVIEW / ABORTED
# --------------------------------------------------------------------- #


def test_review_allows_static_only_and_abort_denies_everything():
    policy = _in_mission()
    policy.enter_review()
    assert policy.decide(_static("/a.css", "stylesheet")).allow
    assert policy.decide(_xhr(SAVE)).allow is False
    assert policy.decide(_rows_read()).allow is False
    assert not policy.has_violation  # after READY a denial no longer changes the outcome
    policy.abort()
    assert policy.decide(_static("/a.css", "stylesheet")).allow is False
    assert policy.decide(_doc(INDEX)).allow is False


def test_review_requires_a_clean_mission_phase():
    policy = _in_mission()
    policy.decide(_xhr(SAVE))
    with pytest.raises(CanaryPolicyError):
        policy.enter_review()


# --------------------------------------------------------------------- #
# MANUAL: the employee's takeover of the window (one way, from REVIEW)
# --------------------------------------------------------------------- #

HUMAN_SAVE_PATH = "/SinAuto_MCMA/expertise/gestionExpert/expertEnregistrerMission"


def _in_manual():
    policy = _in_mission()
    policy.enter_review()
    policy.enter_manual()
    return policy


def _save_body(**overrides) -> str:
    """What SinAuto's EnregistrerMission() serializes: every named control
    of #formExpertMission once, in the form's order."""
    fields = {name: "" for name in sorted(MISSION_FORM_FIELD_NAMES)}
    fields.update({"IdMission__I": "22", "IdSinistre__I": "11", "Kilometrage__I": "91000"})
    for name, value in overrides.items():
        if value is None:
            fields.pop(name)
        else:
            fields[name] = value
    return urlencode(list(fields.items()))


def _human_save(body=None, **kw):
    return _xhr(HUMAN_SAVE_PATH, body=_save_body() if body is None else body, **kw)


UPDATE = "/SinAuto_MCMA/expertise/gestionExpert/updateRapportDefDet"
DELETE = "/SinAuto_MCMA/expertise/gestionExpert/deleteRapportDefDet"
TABLE = '{"aaData":[' + ",".join(
    '{"IdRapportDefDet":"%s","IdRubrique":"7","LibRubrique":"x","MontantHT":"1.00","Taxe":"0.20",'
    '"MontantTTC":"1.20","TauxVetuste":"","MontantVetuste":""}' % row for row in ("6100001", "6100002")) + "]}"


def _row_fields(kind: str, **overrides) -> list:
    """The captured (ma4) update and delete bodies, in their order. The
    delete carries no IdMission."""
    fields = {"IdRapportDefDet": "6100001", "IdRubrique": "7", "LibRubrique": "MAIN D'OEUVRE CARROSSERIE ",
              "MontantHT": "1300.00", "Taxe": "260.00", "MontantTTC": "1560.00", "TauxVetuste": "",
              "MontantVetuste": ""}
    if kind == "update":
        fields["IdMission"] = "22"
    for name, value in overrides.items():
        if value is None:
            fields.pop(name)
        else:
            fields[name] = value
    return list(fields.items())


def _row_update(body=None, **overrides):
    return _xhr(UPDATE, body=urlencode(_row_fields("update", **overrides)) if body is None else body)


def _row_delete(body=None, **overrides):
    return _xhr(DELETE, body=urlencode(_row_fields("delete", **overrides)) if body is None else body)


def _learn_rows(policy, text=TABLE, status=200):
    """The page's table reload for this mission, answered by the portal."""
    decision = policy.decide(_rows_read())
    assert decision.allow and decision.capture_body
    policy.note_status(decision.token, status)
    policy.note_body(decision.token, text)


def test_manual_mode_is_entered_only_from_a_clean_review_and_never_left():
    with pytest.raises(CanaryPolicyError):
        _in_mission().enter_manual()           # not reviewed yet
    dirty = _in_mission()
    dirty.decide(_xhr(SAVE))
    with pytest.raises(CanaryPolicyError):
        dirty.enter_review()
    aborted = _in_mission()
    aborted.enter_review()
    aborted.abort()
    with pytest.raises(CanaryPolicyError):
        aborted.enter_manual()                 # a failed or closed run never unlocks
    policy = _in_manual()
    assert policy.phase is CanaryPhase.MANUAL
    for back in (policy.enter_review, policy.enter_manual, policy.enter_mission, lambda: policy.arm_row(0)):
        with pytest.raises(CanaryPolicyError):
            back()
    assert policy.phase is CanaryPhase.MANUAL


def test_the_employees_enregistrer_is_admitted_only_in_manual_mode():
    # The live save serializes the work-end date even when the field is empty.
    save = _human_save(_save_body(DateFinTravaux__DA=""))
    mission = _in_mission()
    assert mission.decide(save).allow is False               # the agent's phases: never
    review = _in_mission()
    review.enter_review()
    assert review.decide(save).allow is False                # reviewing is not taking over
    assert review.last_record.reason == "FINAL_ENDPOINT"
    manual = _in_manual()
    assert manual.decide(save).allow
    assert manual.last_record.reason == HUMAN_SAVE
    assert manual.decide(_human_save()).allow                # she may save again after another edit
    assert not manual.has_violation


@pytest.mark.parametrize("facts", [
    _human_save(_save_body(IdMission__I="23")),
    _human_save(_save_body(IdSinistre__I="12")),
    _human_save(_save_body(IdMission__I=None)),
    _human_save(_save_body(IdSinistre__I=None)),
    _human_save(_save_body(PartResponsabilite="100")),        # a locked field SinAuto never sends
    _human_save(_save_body(MontantChargeMutuelle="0")),       # a name outside the captured form
    _human_save(_save_body() + "&Kilometrage__I=1"),          # a name twice
    _human_save(xrw=None),
    _human_save(ctype="application/json"),
    _human_save(ctype=None),
    _human_save(rtype="document"),
    _human_save(main=False),
    _human_save(method="GET", body=None, ctype=None),
    _xhr(HUMAN_SAVE_PATH + "?x=1", body=_save_body()),
    _human_save("x" * 20000),
], ids=["other-mission", "other-sinistre", "no-mission", "no-sinistre", "locked-field", "unknown-name",
        "duplicate-name", "no-xrw", "json", "no-content-type", "navigation", "sub-frame", "get", "query",
        "oversized"])
def test_an_enregistrer_that_is_not_exactly_the_employees_for_this_mission_is_denied(facts):
    policy = _in_manual()
    assert policy.decide(facts).allow is False
    assert not policy.has_violation                          # after READY a denial never changes the outcome


@pytest.mark.parametrize("facts,reason", [
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/expertCloturerMission"), "FINAL_ENDPOINT"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/cloturerTraitement"), "FINAL_ENDPOINT"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/validerMission"), "FINAL_ACTION"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/soumettreMission"), "FINAL_ACTION"),
    (_xhr("/SinAuto_MCMA/expertise/notification/ged", method="GET", body=None, ctype=None), "BLOCKED_BACKGROUND_REQUEST"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/ajouterDocument"), "FINAL_ENDPOINT"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/enregistrerMission", body=_save_body()), "FINAL_ENDPOINT"),
    (_xhr(SAVE, body="IdRubrique=3&MontantHT=5000.00"), "MANUAL_NOT_ADMITTED"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/updateRapportDefDet"), "MANUAL_NOT_ADMITTED"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/deleteRapportDefDet"), "MANUAL_NOT_ADMITTED"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/deleteMission"), "MANUAL_NOT_ADMITTED"),
    (_xhr("/SinAuto_MCMA/expertise/gestionExpert/MontantChargeMutuelle"), "CHARGE_SPLIT"),
    (_doc(INDEX), "MANUAL_NOT_ADMITTED"),
    (_xhr(FORM.replace("/22", "/23"), body=None, ctype=None), "MANUAL_NOT_ADMITTED"),
])
def test_manual_mode_keeps_every_final_action_and_unreviewed_request_blocked(facts, reason):
    policy = _in_manual()
    assert policy.decide(facts).allow is False
    assert policy.last_record.reason == reason
    assert not policy.has_violation


def test_the_employee_may_add_correct_and_remove_rubriques_of_this_mission():
    policy = _in_manual()
    _learn_rows(policy)
    assert policy.decide(_dropdown()).allow                  # Ajouter / Modifier open the dropdown
    assert policy.decide(_dropdown()).allow                  # as often as she needs it
    assert policy.last_record.reason == "HUMAN_RUBRIQUE_LIST_READ"
    # Her own rubriques and amounts: SinAuto checks them, not the agent.
    create = policy.decide(_create(IdRubrique="5", LibRubrique="AUTRE", MontantHT="99.00", Taxe="", MontantTTC="99.00"))
    assert create.allow and create.capture_body
    assert policy.last_record.reason == "HUMAN_ROW_CREATE"
    policy.note_status(create.token, 200)
    policy.note_body(create.token, '{"isError":false,"msg":"ok","statut":"success","IdRapportDefDet":"6100003"}')
    assert policy.decide(_row_update()).allow                # a correction of the agent's row
    assert policy.last_record.reason == "HUMAN_ROW_UPDATE"
    assert policy.decide(_row_update(IdRapportDefDet="6100003", IdRubrique="12")).allow  # her new row
    assert policy.decide(_row_delete(IdRapportDefDet="6100002")).allow
    assert policy.last_record.reason == "HUMAN_ROW_DELETE"
    assert policy.decide(_rows_read()).allow                 # the table reload after each change
    assert policy.decide(_human_save()).allow                # then her Enregistrer
    assert not policy.has_violation


@pytest.mark.parametrize("facts", [
    _row_update(IdRapportDefDet="6199999"),                  # a row not in this mission's table
    _row_update(IdMission="23"),
    _row_update(IdMission=None),
    _row_update(IdRapportDefDet=""),
    _row_update(edit=""),                                    # a name the captured update never sends
    _row_update(urlencode(_row_fields("update")) + "&IdRapportDefDet=6100002"),
    _row_delete(IdRapportDefDet="6199999"),
    _row_delete(IdRapportDefDet=""),
    _row_delete(IdMission="22"),                             # the captured delete has no IdMission
    _create(IdMission="23"),
    _create(IdRapportDefDet="6100001"),                      # a create that overwrites a row
    _create(edit="1"),
    _create(MontantHT=None),
    _xhr(SAVE, body=urlencode(_create_fields()), xrw=None),
    _xhr(SAVE, body=urlencode(_create_fields()), ctype="application/json"),
    _xhr(SAVE + "?x=1", body=urlencode(_create_fields())),
    _xhr(SAVE, body=urlencode(_create_fields()), rtype="document"),
    _xhr(SAVE, body=urlencode(_create_fields()), main=False),
    _xhr(UPDATE, method="GET", body=None, ctype=None),
    _xhr(UPDATE, body=urlencode(_row_fields("update")) + "&x=" + "y" * 5000),
    _xhr(DROPDOWN, body="IdRubrique=1"),
    _dropdown(xrw=None),
], ids=["unknown-row", "other-mission", "no-mission", "empty-row-id", "extra-name", "duplicate-name",
        "delete-unknown-row", "delete-empty-row-id", "delete-with-mission", "create-other-mission",
        "create-over-a-row", "create-edit-flag", "create-missing-name", "no-xrw", "json", "query", "navigation",
        "sub-frame", "get", "oversized", "dropdown-with-body", "dropdown-no-xrw"])
def test_a_row_change_that_is_not_exactly_sinautos_for_this_mission_is_denied(facts):
    policy = _in_manual()
    _learn_rows(policy)
    assert policy.decide(facts).allow is False
    assert not policy.has_violation


@pytest.mark.parametrize("text,status", [
    (TABLE, 500),                                            # a refused reload names no row
    ('{"aaData":[{"IdRapportDefDet":"61-1"}]}', 200),
    ("<html>login</html>", 200),
    ('{"aaData":[]}', 200),                                  # the rows are gone
])
def test_only_the_last_good_table_reload_names_the_rows_she_may_change(text, status):
    policy = _in_manual()
    assert policy.decide(_row_update()).allow is False       # no table read yet: no row known
    _learn_rows(policy)
    assert policy.decide(_row_update()).allow
    _learn_rows(policy, text, status)
    assert policy.decide(_row_update()).allow is False
    assert policy.decide(_row_delete()).allow is False


def test_rows_seen_by_the_agent_are_the_ones_she_may_change():
    """The rows come from the table reloads the page made while the agent
    filled it; nothing the agent did becomes a row change itself."""
    policy = _in_mission()
    _learn_rows(policy)
    policy.enter_review()
    assert policy.decide(_row_update()).allow is False
    policy.enter_manual()
    assert policy.decide(_row_update()).allow


def test_manual_mode_admits_the_pages_own_reload_and_static_files():
    policy = _in_manual()
    assert policy.decide(_static("/a.css", "stylesheet")).allow
    assert policy.decide(_xhr(FORM, body=None, ctype=None)).allow   # the reload after a save
    assert policy.decide(_rows_read()).allow


# --------------------------------------------------------------------- #
# Safe evidence
# --------------------------------------------------------------------- #


def test_evidence_never_contains_values_or_identifiers():
    policy = _in_mission()
    policy.decide(_rows_read())
    policy.open_row_window(0, EXPECT_7)
    created = policy.decide(_create())
    policy.note_status(created.token, 200)
    policy.note_body(created.token, SUCCESS)
    policy.close_row_window()
    policy.open_row_window(1, EXPECT_7)
    decision = policy.decide(_xhr(SAVE + "?id=4242", body="IdRubrique=3&MontantHT=5000.00&Taxe=0&Plate=11111-A-1"))
    policy.note_status(decision.token, 200)
    text = repr(policy.evidence())
    for secret in ("11111", "4242", "5000", "1200", "6100001", "CARROSSERIE", "Plate=", "A-1", "MCMTEST",
                   "SIN-TEST", "/22"):
        assert secret not in text
    last = policy.evidence()[-1]
    assert last["body_field_names"] == ["IdRubrique", "MontantHT", "Plate", "Taxe"]
    assert last["body_fields_hash"] and len(last["body_fields_hash"]) == 16
    assert last["path"] == "/SinAuto_MCMA/expertise/gestionExpert/createRapportDefDet"
    assert last["status"] == 200
    open_record = [r for r in policy.evidence() if r["path"].endswith("gestionExpert-index")][0]
    assert "{v}" in open_record["path"]


def test_path_normalization_and_field_names():
    assert normalize_evidence_path("/a/getSinistre/idSinistre/123/x-y") == "/a/getSinistre/idSinistre/{v}/x-y"
    assert normalize_evidence_path("/a/getSinistre/idSinistre/opaqueMissionRef/x-y") == (
        "/a/getSinistre/idSinistre/{v}/x-y"
    )
    assert normalize_evidence_path("/missions/ALPHA-REFERENCE/details") == "/missions/{v}/details"
    assert normalize_evidence_path("/A1B2/ok") == "/{v}/ok"
    assert body_field_names("application/json", '{"a": 1, "b c": 2}') == ("a", "{unsafe}")
    assert body_field_names("application/json", "not json") == ("{unparsed}",)
