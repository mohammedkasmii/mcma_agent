"""Unit tests for the pure parts of mcma.portal.sinauto_mission_read: plate
comparison, ID parsing, and the phased default-deny policy."""

import pytest

from mcma.domain.values import RegistrationPlate
from mcma.portal.contracts import RouteContract
from mcma.portal.sinauto_contracts import identity_read_contracts, mission_read_contracts
from mcma.portal.sinauto_mission_read import (
    MalformedMissionId,
    NetworkPolicyViolation,
    ReadPhase,
    RequestFacts,
    SinAutoCandidate,
    SinAutoMissionReadPolicy,
    UnexpectedRedirect,
    parse_portal_id,
    plate_search_prefix,
    plates_match,
)

HOST = "sinauto.mamda-mcma.ma"
O = f"https://{HOST}"
SEARCH_PAGE = f"{O}/SinAuto_MCMA/expertise/frontexpert"
SEARCH = f"{O}/SinAuto_MCMA/expertise/FrontExpert/listeMissions"
OPEN = f"{O}/SinAuto_MCMA/expertise/gestionExpert/getSinistre/idSinistre/11/idMission/22/rubrique/gestionExpert-index"
FORM = f"{O}/SinAuto_MCMA/expertise/gestionExpert/getMission/idMission/22"
INDEX = f"{O}/SinAuto_MCMA/expertise/gestionExpert/index"
SEARCH_BODY = "ReferenceCie=&TypeMission=&Modereparation=&Matricule=12345"
FORM_CT = "application/x-www-form-urlencoded; charset=UTF-8"


# --------------------------------------------------------------------- #
# Plates
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("observed, expected", [
    ("12345-H-06", "12345-H-6"),
    ("12345-H-6", "12345-H-06"),
    ("12345 | H | 6", "12345-H-6"),
    ("12345/h/06", "12345-H-6"),
    ("12345-H-6  ", "12345-H-6"),
    ("12345-هـ-6", "12345-ه-06"),
    ("WW-123456", "WW 123456"),  # not a serial-series-region plate: exact normalized match
])
def test_the_same_plate_matches(observed, expected):
    assert plates_match(observed, RegistrationPlate(expected))


@pytest.mark.parametrize("observed, expected", [
    ("12345-H-60", "12345-H-6"),
    ("12345-H-16", "12345-H-6"),
    ("012345-H-6", "12345-H-6"),
    ("1234-H-6", "12345-H-6"),
    ("12345-B-6", "12345-H-6"),
    ("12345-H-006", "12345-H-6"),
    ("12345H6X", "12345-H-6"),
    ("", "12345-H-6"),
    (None, "12345-H-6"),
    (12345, "12345-H-6"),
])
def test_a_different_or_unreadable_plate_never_matches(observed, expected):
    assert not plates_match(observed, RegistrationPlate(expected))


def test_the_search_prefix_is_the_serial_number():
    assert plate_search_prefix(RegistrationPlate("12345-H-6")) == "12345"
    assert plate_search_prefix(RegistrationPlate("WW-123456")) is None


# --------------------------------------------------------------------- #
# IDs
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("raw, value", [("1", 1), ("5193346", 5193346), ("999999999", 999999999), (42, 42)])
def test_canonical_ids_parse(raw, value):
    assert parse_portal_id(raw) == value


@pytest.mark.parametrize("raw", ["", "0", "00", "05", "-1", "+1", "1.0", "1e3", " 1", "1 ", "1000000000",
                                 "١٢", 0, -1, 1_000_000_000, True, None, 1.0, [1]])
def test_anything_else_is_malformed(raw):
    with pytest.raises(MalformedMissionId):
        parse_portal_id(raw)


def test_route_builders_refuse_unvalidated_ids():
    with pytest.raises(ValueError):
        mission_read_contracts(HOST, "11", 22)
    with pytest.raises(ValueError):
        mission_read_contracts(HOST, 11, True)


# --------------------------------------------------------------------- #
# Policy
# --------------------------------------------------------------------- #


def _facts(url, method="GET", *, rtype="document", nav=True, main=True, ct=None, body=None, xrw=None):
    return RequestFacts(url=url, method=method, resource_type=rtype, is_navigation=nav, is_main_frame=main,
                        content_type=ct, post_data=body, requested_with=xrw)


def _search_facts(**kw):
    base = dict(method="POST", rtype="fetch", nav=False, ct=FORM_CT, body=SEARCH_BODY, xrw="XMLHttpRequest")
    base.update(kw)
    return _facts(SEARCH, **base)


def _form_facts(**kw):
    base = dict(method="POST", rtype="fetch", nav=False, xrw="XMLHttpRequest")
    base.update(kw)
    return _facts(FORM, **base)


def _candidate():
    return SinAutoCandidate(id_sinistre=11, id_mission=22, reference_mission="M", reference_cie="C",
                            matricule="12345-H-6")


def _policy():
    return SinAutoMissionReadPolicy(HOST, identity_read_contracts())


def _at_form():
    policy = _policy()
    assert policy.decide(_facts(SEARCH_PAGE)).allow
    policy.begin_search()
    assert policy.decide(_search_facts()).allow
    policy.authorize_candidate(_candidate())
    decision = policy.decide(_facts(OPEN))
    assert decision.allow and decision.redirect_to == "/SinAuto_MCMA/expertise/gestionExpert/index"
    policy.redirect_verified = True
    policy.begin_index()
    decision = policy.decide(_facts(INDEX))
    assert decision.allow and decision.redirect_to is None
    policy.begin_form()
    return policy


def test_the_full_sequence_is_admitted_once_each():
    policy = _at_form()
    assert policy.decide(_form_facts()).allow
    assert not policy.decide(_form_facts()).allow  # single use
    assert policy.violations == ("UNEXPECTED_FETCH",)


def test_each_step_is_admitted_only_in_its_own_phase():
    policy = _policy()
    assert not policy.decide(_search_facts()).allow
    assert not policy.decide(_facts(OPEN)).allow
    assert not policy.decide(_form_facts()).allow
    assert len(policy.violations) == 3


def test_the_search_page_is_single_use():
    policy = _policy()
    assert policy.decide(_facts(SEARCH_PAGE)).allow
    assert not policy.decide(_facts(SEARCH_PAGE)).allow


@pytest.mark.parametrize("change", [
    {"body": "Matricule=12345&ReferenceCie="},                               # the old two-field shape
    {"body": SEARCH_BODY + "&Extra=1"},
    {"xrw": None},
    {"rtype": "document", "nav": True},
    {"main": False},
    {"method": "GET", "ct": None, "body": None},
    {"ct": "application/json", "body": '{"Matricule": "12345"}'},
])
def test_the_search_must_be_the_exact_captured_xhr(change):
    policy = _policy()
    policy.decide(_facts(SEARCH_PAGE))
    policy.begin_search()
    assert not policy.decide(_search_facts(**change)).allow
    assert policy.violations


@pytest.mark.parametrize("facts", [
    _facts(OPEN, rtype="fetch", nav=False, xrw="XMLHttpRequest"),   # fetched, not navigated
    _facts(OPEN, main=False),                                      # inside a frame
    _facts(OPEN.replace("/22/", "/23/")),                          # another mission
    _facts(OPEN.replace("idSinistre/11", "idSinistre/22").replace("idMission/22", "idMission/11")),  # swapped IDs
    _facts(OPEN.replace(HOST, "evil.example.test")),
    _facts(OPEN.replace("https://", "https://user@")),
])
def test_the_open_step_admits_only_the_exact_main_frame_navigation(facts):
    policy = _policy()
    policy.decide(_facts(SEARCH_PAGE))
    policy.begin_search()
    policy.decide(_search_facts())
    policy.authorize_candidate(_candidate())
    assert not policy.decide(facts).allow


@pytest.mark.parametrize("change", [
    {"body": "x=1", "ct": FORM_CT},
    {"xrw": None},
    {"method": "GET"},
])
def test_the_form_load_must_be_the_exact_empty_xhr_post(change):
    policy = _at_form()
    assert not policy.decide(_form_facts(**change)).allow


def test_static_sub_resources_are_denied_without_a_violation():
    policy = _policy()
    for rtype in ("script", "stylesheet", "image", "font"):
        assert not policy.decide(_facts(f"{O}/SinAuto_MCMA/x.{rtype}", rtype=rtype, nav=False)).allow
    assert not policy.decide(_facts("https://cdn.example.test/lib.js", rtype="script", nav=False)).allow
    assert policy.violations == ()


@pytest.mark.parametrize("rtype", ["xhr", "fetch", "document", "websocket", "eventsource", "other", "ping"])
def test_any_other_denied_request_is_a_violation(rtype):
    policy = _policy()
    policy.decide(_facts(SEARCH_PAGE))
    assert not policy.decide(_facts(f"{O}/SinAuto_MCMA/expertise/gestionExpert/listeRapportDefDet",
                                    "POST", rtype=rtype, nav=False)).allow
    assert policy.violations


def test_final_actions_are_never_admitted():
    policy = _policy()
    assert not policy.decide(_facts(f"{O}/SinAuto_MCMA/expertise/gestionExpert/Enregistrer", "POST",
                                    rtype="xhr", nav=False)).allow
    assert policy.violations


def test_steps_out_of_order_close_the_policy():
    policy = _policy()
    with pytest.raises(NetworkPolicyViolation):
        policy.authorize_candidate(_candidate())
    assert policy.phase is ReadPhase.CLOSED
    assert not policy.decide(_facts(SEARCH_PAGE)).allow


def test_the_form_step_requires_the_verified_redirect():
    policy = _policy()
    policy.decide(_facts(SEARCH_PAGE))
    policy.begin_search()
    policy.authorize_candidate(_candidate())
    with pytest.raises(UnexpectedRedirect):
        policy.begin_index()
    assert policy.phase is ReadPhase.CLOSED


def test_the_index_is_admitted_only_after_the_verified_open_and_only_once():
    policy = _policy()
    policy.decide(_facts(SEARCH_PAGE))
    policy.begin_search()
    policy.decide(_search_facts())
    policy.authorize_candidate(_candidate())
    assert not policy.decide(_facts(INDEX)).allow  # still in OPEN
    policy = _at_form()
    assert not policy.decide(_facts(INDEX)).allow  # already used


def test_the_form_step_cannot_skip_the_index():
    policy = _policy()
    policy.decide(_facts(SEARCH_PAGE))
    policy.begin_search()
    policy.decide(_search_facts())
    policy.authorize_candidate(_candidate())
    policy.redirect_verified = True
    with pytest.raises(NetworkPolicyViolation):
        policy.begin_form()


def test_closed_denies_everything():
    policy = _at_form()
    policy.close()
    assert not policy.decide(_form_facts()).allow


def test_the_policy_refuses_any_unreviewed_host():
    for host in ("evil.example.test", "sinauto.mamda-mcma.ma.evil.test", "10.0.0.5"):
        with pytest.raises(ValueError):
            SinAutoMissionReadPolicy(host, identity_read_contracts())


def test_the_policy_refuses_anything_but_the_captured_search_contracts():
    page, search = identity_read_contracts()
    two_field = RouteContract(host=HOST, route=search.route, method="POST", query_fields=frozenset(),
                              content_type="application/x-www-form-urlencoded",
                              body_fields=frozenset({"Matricule", "ReferenceCie"}),
                              capability="read", operation_type="search")
    for contracts in [(page, two_field), (page,), (page, search, page),
                      (page, RouteContract(**{**search.__dict__, "capability": "row_write"}))]:
        with pytest.raises(ValueError):
            SinAutoMissionReadPolicy(HOST, contracts)
