"""The supervised Mode Normal canary's network policy, decision by decision.

Pure: no browser. Requests are described as RequestFacts exactly as the
shared route handler (mcma.portal.sinauto_mission_read) extracts them.

While looking the mission up, the canary policy IS the DRY_RUN lookup:
an embedded SinAutoMissionReadPolicy decides every document and XHR."""

import pytest

from mcma.portal.canary_network import (
    ROW_WINDOW_MAX_REQUESTS,
    CanaryPhase,
    CanaryPolicyError,
    ModeNormalCanaryNetworkPolicy,
    RequestFacts,
    body_field_names,
    normalize_evidence_path,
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
SAVE = "/SinAuto_MCMA/expertise/gestionExpert/saveRubriqueRow"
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
    for path in (SEARCH_POST, "/SinAuto_MCMA/expertise/FrontExpert/listeMissionExpert",
                 "/SinAuto_MCMA/expertise/notification/alerte", "/SinAuto_MCMA/expertise/ged/liste"):
        policy = _policy()
        policy.decide(_doc(SEARCH_PAGE))
        assert not policy.decide(_xhr(path, body="sEcho=1&iDisplayStart=0", rtype="xhr")).allow
        assert policy.violations == ("UNEXPECTED_REQUEST",)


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


def test_row_window_allows_bounded_same_host_xhr_and_closes():
    policy = _in_mission()
    policy.open_row_window(0)
    assert policy.decide(_xhr(SAVE)).allow
    assert policy.decide(_xhr("/SinAuto_MCMA/expertise/gestionExpert/other", method="GET", body=None,
                              ctype=None, rtype="fetch")).allow
    policy.close_row_window()
    assert policy.phase is CanaryPhase.MISSION
    assert policy.decide(_xhr(SAVE)).allow is False
    assert policy.violations == ("XHR_OUTSIDE_WINDOW",)


def test_row_window_enforces_its_request_cap_but_page_reads_do_not_count():
    policy = _in_mission()
    policy.open_row_window(0)
    for _ in range(ROW_WINDOW_MAX_REQUESTS):
        assert policy.decide(_xhr(SAVE)).allow
        assert policy.decide(_rows_read()).allow  # the page's table reload, and the canary's read-back
    assert policy.decide(_xhr(SAVE)).allow is False
    assert policy.violations == ("WINDOW_CAP",)


def test_row_window_expires():
    clock = Clock()
    policy = _in_mission(_policy(clock, max_window_seconds=5))
    policy.open_row_window(0)
    clock.now += 6
    assert policy.decide(_xhr(SAVE)).allow is False
    assert policy.violations == ("WINDOW_EXPIRED",)


@pytest.mark.parametrize("facts,reason", [
    (_xhr(SAVE, method="PUT"), "WINDOW_METHOD"),
    (_xhr(SAVE, method="DELETE"), "WINDOW_METHOD"),
    (_xhr(SAVE, method="PATCH"), "WINDOW_METHOD"),
    (_xhr(SAVE, ctype="multipart/form-data; boundary=x", body="--x"), "WINDOW_UPLOAD"),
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
    policy.open_row_window(0)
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
# Safe evidence
# --------------------------------------------------------------------- #


def test_evidence_never_contains_values_or_identifiers():
    policy = _in_mission()
    policy.decide(_rows_read())
    policy.open_row_window(0)
    decision = policy.decide(_xhr(SAVE + "?id=4242", body="IdRubrique=3&MontantHT=5000.00&Taxe=0&Plate=11111-A-1"))
    policy.note_status(decision.token, 200)
    text = repr(policy.evidence())
    for secret in ("11111", "4242", "5000", "Plate=", "A-1", "MCMTEST", "SIN-TEST", "/22"):
        assert secret not in text
    last = policy.evidence()[-1]
    assert last["body_field_names"] == ["IdRubrique", "MontantHT", "Plate", "Taxe"]
    assert last["body_fields_hash"] and len(last["body_fields_hash"]) == 16
    assert last["path"] == "/SinAuto_MCMA/expertise/gestionExpert/saveRubriqueRow"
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
