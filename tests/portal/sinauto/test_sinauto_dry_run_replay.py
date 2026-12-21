"""Regression replay of the captured SinAuto MCMA read flow through the
normal workstation DRY_RUN entry point,
mcma.portal.workstation_sessions.perform_dry_run_identity_check.

The three defects the capture exposed are each pinned here: the search
now sends the four captured fields, results are read from `aaData`, and
the mission opens through the two-ID route with IdSinistre and IdMission
in their own slots. See sinauto_replay_support for what the fakes model."""

import asyncio
from urllib.parse import parse_qsl, urlsplit

import pytest

import sinauto_replay_support as replay
from mcma.domain.values import ClaimReference, IdSinistre, MissionReference, RegistrationPlate
from mcma.portal import workstation_sessions
from mcma.portal.identity import ExpectedIdentity
from mcma.portal.sinauto_contracts import identity_read_contracts
from mcma.portal.workstation_sessions import DryRunIdentityCheckFailed, perform_dry_run_identity_check

OUJDA = "acct-mcma-oujda"


def _expected(**overrides) -> ExpectedIdentity:
    fields = dict(
        registration=RegistrationPlate(replay.DOSSIER_PLATE),
        insurer_reference=None,
        id_sinistre=None,
        mission_reference=MissionReference(replay.MISSION_REF),
        claim_reference=ClaimReference(replay.CLAIM_REF),
    )
    fields.update(overrides)
    if fields["insurer_reference"] is None and fields["id_sinistre"] is None:
        fields["id_sinistre"] = IdSinistre(replay.ID_SINISTRE)
    return ExpectedIdentity(**fields)


def _run(monkeypatch, portal=None, **overrides):
    portal = portal or replay.ReplayPortal()
    browser = replay.FakeBrowser(portal)
    launcher = replay.LaunchRecorder(browser)
    monkeypatch.setattr(workstation_sessions, "launch_browser", launcher)
    kwargs = dict(account_id=OUJDA, storage_state={"cookies": [], "origins": []},
                  expected_identity=_expected(), contracts=identity_read_contracts())
    kwargs.update(overrides)
    outcome = asyncio.run(perform_dry_run_identity_check(**kwargs))
    return outcome, portal, browser, launcher


def _fails(monkeypatch, cause: str, portal=None, **overrides):
    with pytest.raises(DryRunIdentityCheckFailed) as caught:
        _run(monkeypatch, portal, **overrides)
    assert caught.value.reason == f"DRY_RUN_IDENTITY_CHECK_FAILED_{cause}"


def _portal(overrides=None, **kwargs):
    return replay.ReplayPortal(routes=replay.happy_routes(overrides), **kwargs)


# --------------------------------------------------------------------- #
# The successful flow, step by step
# --------------------------------------------------------------------- #


def test_the_captured_flow_confirms_identity(monkeypatch):
    outcome, portal, browser, launcher = _run(monkeypatch)
    assert outcome is True
    assert launcher.headless_calls == [True]
    # Every step is fetched by the guard itself; the browser never follows a
    # redirect, so there is no unguarded hop anywhere in the read.
    assert [(h.method, urlsplit(h.url).path, h.via) for h in portal.hits] == [
        ("GET", replay.SEARCH_PAGE, "route.fetch"),
        ("POST", replay.SEARCH, "route.fetch"),
        ("GET", replay.OPEN, "route.fetch"),
        ("GET", replay.INDEX, "route.fetch"),
        ("POST", replay.FORM, "route.fetch"),
    ]
    [context] = browser.contexts
    assert context.closed_count == 1
    assert context.options["service_workers"] == "block"
    assert context.options["accept_downloads"] is False
    assert context.ws_handler is not None


def test_the_search_sends_the_four_captured_fields_with_the_plate_serial(monkeypatch):
    _, portal, _, _ = _run(monkeypatch)
    search = next(h for h in portal.hits if urlsplit(h.url).path == replay.SEARCH)
    assert dict(parse_qsl(search.body, keep_blank_values=True)) == {
        "ReferenceCie": "", "TypeMission": "", "Modereparation": "", "Matricule": "12345",
    }
    assert search.headers["x-requested-with"] == "XMLHttpRequest"
    assert search.headers["content-type"].startswith("application/x-www-form-urlencoded")


def test_the_form_load_is_an_empty_body_xhr_post(monkeypatch):
    _, portal, _, _ = _run(monkeypatch)
    form = next(h for h in portal.hits if urlsplit(h.url).path == replay.FORM)
    assert form.body is None
    assert form.headers["x-requested-with"] == "XMLHttpRequest"
    assert "content-type" not in form.headers


def test_page_sub_resources_are_denied_and_never_reach_the_network(monkeypatch):
    _, portal, _, _ = _run(monkeypatch)
    denied_paths = {urlsplit(url).path for _method, url in portal.denied}
    assert {"/SinAuto_MCMA/js/front.js", "/SinAuto_MCMA/js/gestionExpert.js", "/lib.js",
            "/SinAuto_MCMA/img/logo.png"} <= denied_paths
    assert all(urlsplit(h.url).netloc == replay.HOST for h in portal.hits)


def test_region_padding_and_reference_spaces_are_tolerated(monkeypatch):
    # dossier says 12345-H-6; the portal says 12345-H-06 and pads the mission reference.
    outcome, *_ = _run(monkeypatch)
    assert outcome is True


def test_a_matching_dossier_sinistre_id_is_accepted(monkeypatch):
    outcome, *_ = _run(monkeypatch, expected_identity=_expected(id_sinistre=IdSinistre(replay.ID_SINISTRE)))
    assert outcome is True


# --------------------------------------------------------------------- #
# Missing, ambiguous and conflicting results
# --------------------------------------------------------------------- #


def _search(rows):
    return {("POST", replay.SEARCH): replay.Reply(body=replay.search_body(rows))}


def _never_opened(portal):
    assert ("GET", replay.OPEN) not in portal.paths()
    assert ("POST", replay.FORM) not in portal.paths()


def test_no_results_is_not_a_match(monkeypatch):
    outcome, portal, browser, _ = _run(monkeypatch, _portal(_search([])))
    assert outcome is False
    _never_opened(portal)
    assert browser.contexts[0].closed_count == 1


def test_only_decoy_rows_is_not_a_match(monkeypatch):
    outcome, portal, *_ = _run(monkeypatch, _portal(_search(replay.decoy_rows())))
    assert outcome is False
    _never_opened(portal)


def test_two_full_matches_are_ambiguous(monkeypatch):
    rows = [replay.matching_row(), replay.matching_row(IdMission="5193347")]
    outcome, portal, *_ = _run(monkeypatch, _portal(_search(rows)))
    assert outcome is False
    _never_opened(portal)


@pytest.mark.parametrize("conflict", [
    {"Matricule": "12345-H-60"},       # same mission reference, another plate
    {"ReferenceCie": "SIN-TEST-0002"},  # same mission reference, another claim
])
def test_another_row_with_the_same_mission_reference_is_conflicting(monkeypatch, conflict):
    rows = [replay.matching_row(), replay.matching_row(IdMission="5193347", **conflict)]
    outcome, portal, *_ = _run(monkeypatch, _portal(_search(rows)))
    assert outcome is False
    _never_opened(portal)


@pytest.mark.parametrize("override", [
    {"Matricule": "12345-H-60"},
    {"Matricule": "12345-B-06"},
    {"Matricule": "012345-H-6"},
    {"Matricule": None},
    {"ReferenceMission": "MCMTEST00002"},
    {"ReferenceCie": "SIN-TEST-0002"},
    {"ReferenceMission": None},
])
def test_a_row_that_differs_on_plate_or_reference_is_not_a_match(monkeypatch, override):
    outcome, portal, *_ = _run(monkeypatch, _portal(_search([replay.matching_row(**override)])))
    assert outcome is False
    _never_opened(portal)


@pytest.mark.parametrize("missing", [
    {"mission_reference": None},
    {"claim_reference": None},
    {"registration": RegistrationPlate("WW-123456")},  # no serial number to search with
])
def test_a_dossier_without_complete_identity_never_launches_a_browser(monkeypatch, missing):
    outcome, portal, browser, launcher = _run(monkeypatch, expected_identity=_expected(**missing))
    assert outcome is False
    assert launcher.headless_calls == []
    assert portal.hits == []


def test_a_mismatching_dossier_sinistre_id_is_not_a_match(monkeypatch):
    outcome, *_ = _run(monkeypatch, expected_identity=_expected(id_sinistre=IdSinistre("4810276")))
    assert outcome is False


# --------------------------------------------------------------------- #
# Malformed responses and IDs
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("body", [
    '{"data": []}',                 # the mock's shape, not the portal's
    '{"aaData": {"0": {}}}',
    '{"aaData": [["4810275", "5193346"]]}',
    "<html>Session expirée</html>",
    "[]",
])
def test_a_malformed_search_body_fails_the_read(monkeypatch, body):
    portal = _portal({("POST", replay.SEARCH): replay.Reply(body=body)})
    _fails(monkeypatch, "MalformedSearchResponse", portal)
    _never_opened(portal)


@pytest.mark.parametrize("field", ["IdSinistre", "IdMission"])
@pytest.mark.parametrize("bad", ["", "12a", "0", "-5", "05193346", " 5193346", "5193346 ", "1234567890",
                                 None, True, 5.5, "٥١٩٣٣٤٦"])
def test_a_malformed_id_on_the_matching_row_fails_before_opening(monkeypatch, field, bad):
    portal = _portal(_search([replay.matching_row(**{field: bad})]))
    _fails(monkeypatch, "MalformedMissionId", portal)
    _never_opened(portal)


@pytest.mark.parametrize("status", [403, 500])
def test_a_non_200_search_fails_the_read(monkeypatch, status):
    portal = _portal({("POST", replay.SEARCH): replay.Reply(status=status, body="{}")})
    _fails(monkeypatch, "UnexpectedResponse", portal)


# --------------------------------------------------------------------- #
# Wrong mission or plate on the opened form
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("form", [
    {"id_mission": "5193347"},
    {"id_sinistre": "4810276"},
    {"id_mission": "abc"},
    {"reference": "MCMTEST00002"},
    {"plate": "12345-H-60"},
    {"plate": "12345-B-6"},
    {"id_mission": None},
    {"id_sinistre": None},
    {"reference": None},
    {"plate": None},
    {"plate": ""},
    {"extra": '<span id="ReferenceMission__S">MCMTEST00001</span>'},  # duplicated field
])
def test_a_form_for_another_mission_or_plate_is_not_a_match(monkeypatch, form):
    portal = _portal({("POST", replay.FORM): replay.Reply(body=replay.form_fragment(**form))})
    outcome, *_ = _run(monkeypatch, portal)
    assert outcome is False


def test_a_non_200_form_fails_the_read(monkeypatch):
    portal = _portal({("POST", replay.FORM): replay.Reply(status=500, body="")})
    _fails(monkeypatch, "UnexpectedResponse", portal)


# --------------------------------------------------------------------- #
# Redirects
# --------------------------------------------------------------------- #


TRAP = "/SinAuto_MCMA/login"
FOREIGN_TRAP = "https://elsewhere.example.test/trap"


def _trap_portal(step, reply):
    return _portal({step: reply, ("GET", TRAP): replay.Reply(body="<form>login</form>")})


def _assert_trap_untouched(portal):
    assert portal.paths("redirect-hop") == []
    assert not [h for h in portal.hits if urlsplit(h.url).path in (TRAP, "/trap")]


# Every step of the read, each answering with a redirect it must not follow.
_EVERY_STEP = [
    ("GET", replay.SEARCH_PAGE),
    ("POST", replay.SEARCH),
    ("GET", replay.INDEX),
    ("POST", replay.FORM),
]


@pytest.mark.parametrize("step", _EVERY_STEP, ids=["search-page", "search", "index", "form"])
@pytest.mark.parametrize("destination", [TRAP, FOREIGN_TRAP], ids=["same-host", "foreign-host"])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_from_any_step_is_refused_before_the_hop(monkeypatch, step, destination, status):
    portal = _trap_portal(step, replay.redirect(destination, status=status))
    _fails(monkeypatch, "UnexpectedRedirect", portal)
    _assert_trap_untouched(portal)
    # nothing after the refused step is requested either
    order = [("GET", replay.SEARCH_PAGE), ("POST", replay.SEARCH), ("GET", replay.OPEN),
             ("GET", replay.INDEX), ("POST", replay.FORM)]
    later = order[order.index(step) + 1:]
    assert not set(later) & set(portal.paths())


@pytest.mark.parametrize("reply", [
    replay.redirect(TRAP),
    replay.redirect(FOREIGN_TRAP),
    replay.redirect(replay.INDEX, status=301),
    replay.redirect(replay.INDEX, status=307),
    replay.redirect(replay.INDEX + "?x=1"),
    replay.redirect("https://elsewhere.example.test" + replay.INDEX),
    replay.Reply(status=200, body="<html>no redirect</html>"),
])
def test_the_mission_open_must_redirect_exactly_to_the_index(monkeypatch, reply):
    portal = _trap_portal(("GET", replay.OPEN), reply)
    _fails(monkeypatch, "UnexpectedRedirect", portal)
    _assert_trap_untouched(portal)
    assert ("GET", replay.INDEX) not in portal.paths()
    assert ("POST", replay.FORM) not in portal.paths()


def test_the_verified_open_redirect_is_never_followed_by_the_browser(monkeypatch):
    _, portal, browser, _ = _run(monkeypatch)
    assert portal.paths("redirect-hop") == []
    # the index is requested once, as its own policy-checked step
    assert portal.paths().count(("GET", replay.INDEX)) == 1


def test_the_entry_point_takes_no_host(monkeypatch):
    import inspect

    assert "host" not in inspect.signature(perform_dry_run_identity_check).parameters
    source = inspect.getsource(perform_dry_run_identity_check)
    assert "host = DEFAULT_SINAUTO_HOST" in source


# --------------------------------------------------------------------- #
# Unexpected traffic
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("spec", [
    {"url": f"{replay.ORIGIN}/SinAuto_MCMA/expertise/gestionExpert/listeRapportDefDet", "method": "POST",
     "resource_type": "xhr", "navigation": False, "headers": {"X-Requested-With": "XMLHttpRequest"}},
    {"url": f"{replay.ORIGIN}/SinAuto_MCMA/expertise/frontexpert", "method": "GET"},
    {"url": f"{replay.ORIGIN}/SinAuto_MCMA/expertise/gestionExpert/index", "method": "GET",
     "frame": replay.FakeFrame(parent=replay.MAIN_FRAME)},
])
def test_any_other_request_during_the_read_fails_it(monkeypatch, spec):
    portal = _portal(page_requests={replay.INDEX: [spec]})
    _fails(monkeypatch, "NetworkPolicyViolation", portal)
    assert len([h for h in portal.hits if h.url == spec["url"] and h.via == "network"]) <= (
        1 if spec["url"].endswith("frontexpert") else 0
    )


def test_the_old_two_field_search_shape_is_refused_as_a_contract(monkeypatch):
    from mcma.portal.contracts import RouteContract

    old = (
        identity_read_contracts()[0],
        RouteContract(host=replay.HOST, route=replay.SEARCH, method="POST", query_fields=frozenset(),
                      content_type="application/x-www-form-urlencoded",
                      body_fields=frozenset({"Matricule", "ReferenceCie"}), capability="read",
                      operation_type="search"),
    )
    _fails(monkeypatch, "ValueError", contracts=old)


# --------------------------------------------------------------------- #
# Lifecycle
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("bad_account", ["acct-mamda-oujda", "acct-mamda-nador", "x", None])
def test_mamda_or_unknown_accounts_are_refused_before_launch(monkeypatch, bad_account):
    portal = replay.ReplayPortal()
    browser = replay.FakeBrowser(portal)
    launcher = replay.LaunchRecorder(browser)
    monkeypatch.setattr(workstation_sessions, "launch_browser", launcher)
    with pytest.raises(workstation_sessions.UnknownWorkstationAccount):
        asyncio.run(perform_dry_run_identity_check(bad_account, {}, _expected(), identity_read_contracts()))
    assert launcher.headless_calls == []


def test_cancellation_propagates_and_closes_the_context(monkeypatch):
    class _Cancelling(replay.FakePage):
        async def evaluate(self, script, arg=None):
            raise asyncio.CancelledError()

    portal = replay.ReplayPortal()
    browser = replay.FakeBrowser(portal)

    async def new_page(self):
        return _Cancelling(self)

    monkeypatch.setattr(replay.FakeContext, "new_page", new_page)
    monkeypatch.setattr(workstation_sessions, "launch_browser", replay.LaunchRecorder(browser))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(perform_dry_run_identity_check(OUJDA, {}, _expected(), identity_read_contracts()))
    assert browser.contexts[0].closed_count == 1


def test_the_context_is_closed_after_a_failed_read(monkeypatch):
    portal = _portal({("POST", replay.SEARCH): replay.Reply(body="nope")})
    browser = replay.FakeBrowser(portal)
    monkeypatch.setattr(workstation_sessions, "launch_browser", replay.LaunchRecorder(browser))
    with pytest.raises(DryRunIdentityCheckFailed):
        asyncio.run(perform_dry_run_identity_check(OUJDA, {}, _expected(), identity_read_contracts()))
    assert browser.contexts[0].closed_count == 1
