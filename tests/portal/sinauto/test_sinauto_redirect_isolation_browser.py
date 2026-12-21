"""Real Chromium, real Playwright routing: the SinAuto DRY_RUN reader never
lets a redirect hop leave the browser unless its policy admitted it.

Two plain HTTP servers run on loopback for each test:

  * the PORTAL replays the captured MCMA read flow (sanitized data from
    sinauto_replay_support) and, per scenario, answers one step with a
    redirect;
  * the TRAP is the redirect's foreign destination. Its only job is to
    count requests, and every test asserts it received ZERO. A same-host
    trap path on the portal is counted the same way.

The reader runs against the portal through its own loopback host (the
reviewed loopback exception of sinauto_allowed_host; the workstation
entry point itself takes no host and always uses the production one).
This exercises what the fake replay can only model: Playwright's real
route.fetch(max_redirects=0), its real handling of a fulfilled landing
page, the shared cookie jar, and the real in-page scripts and DOMParser.

Marked like every other real-browser test: it runs only inside the
verified loopback-only isolation (ci/run_tests_in_netns.sh) and is
deselected locally by -m "not egress_proof"."""

from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

import pytest

import sinauto_replay_support as replay
from mcma.domain.values import ClaimReference, IdSinistre, MissionReference, RegistrationPlate
from mcma.portal.browser import launch_browser
from mcma.portal.identity import ExpectedIdentity
from mcma.portal.sinauto_contracts import identity_read_contracts
from mcma.portal.sinauto_mission_read import UnexpectedRedirect, read_mission_identity

pytestmark = [pytest.mark.egress_proof, pytest.mark.requires_egress_isolation]

TRAP_PATH = "/SinAuto_MCMA/login"
SESSION_COOKIE = "SINAUTO_SELECTION=synthetic"


class _Server:
    """A loopback HTTP server that logs every request and answers from a
    per-test table: {(method, path): (status, headers, body)}."""

    def __init__(self, routes=None) -> None:
        self.routes = routes or {}
        self.log: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self):
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length).decode("utf-8") if length else ""
                path = urlsplit(self.path).path
                outer.log.append({"method": self.command, "path": path, "headers": dict(self.headers),
                                  "body": body})
                status, headers, payload = outer.answer(self.command, path, self.headers, body)
                data = payload.encode("utf-8")
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = _serve
            do_POST = _serve

            def log_message(self, *_args):
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.host = f"127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def answer(self, method, path, headers, body):
        return self.routes.get((method, path), (404, {"Content-Type": "text/plain"}, "not found"))

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._httpd.shutdown()
        self._httpd.server_close()


class _Portal(_Server):
    """The captured flow, with the checks a real portal would make: the
    XHR header and exact bodies, and the selection cookie set by the
    mission-open 302 required on the index request."""

    def __init__(self, trap_origin: str, override=None) -> None:
        super().__init__()
        html = {"Content-Type": "text/html; charset=UTF-8"}
        self.routes = {
            ("GET", replay.SEARCH_PAGE): (200, html, "<html><body>FrontExpert"
                                          f'<script src="/SinAuto_MCMA/js/front.js"></script>'
                                          f'<img src="{trap_origin}/pixel.png"></body></html>'),
            ("POST", replay.SEARCH): (200, html, replay.search_body([replay.matching_row(), *replay.decoy_rows()])),
            ("GET", replay.OPEN): (302, {"Location": replay.INDEX, "Set-Cookie": f"{SESSION_COOKIE}; Path=/"}, ""),
            ("GET", replay.INDEX): (200, html, "<html><body><div id='mission'></div>"
                                    '<script src="/SinAuto_MCMA/js/gestionExpert.js"></script></body></html>'),
            ("POST", replay.FORM): (200, html, replay.form_fragment()),
            ("GET", TRAP_PATH): (200, html, "<form>login</form>"),
        }
        if override:
            self.routes.update(override)

    def answer(self, method, path, headers, body):
        xrw = headers.get("X-Requested-With")
        if (method, path) == ("POST", replay.SEARCH):
            fields = dict(parse_qsl(body, keep_blank_values=True))
            if xrw != "XMLHttpRequest" or set(fields) != {"ReferenceCie", "TypeMission", "Modereparation",
                                                          "Matricule"}:
                return 400, {}, "bad search"
        if (method, path) == ("POST", replay.FORM) and (xrw != "XMLHttpRequest" or body):
            return 400, {}, "bad form load"
        if (method, path) == ("GET", replay.INDEX) and SESSION_COOKIE not in (headers.get("Cookie") or ""):
            return 403, {}, "no selection cookie"
        return super().answer(method, path, headers, body)


def _expected() -> ExpectedIdentity:
    return ExpectedIdentity(
        registration=RegistrationPlate(replay.DOSSIER_PLATE),
        id_sinistre=IdSinistre(replay.ID_SINISTRE),
        mission_reference=MissionReference(replay.MISSION_REF),
        claim_reference=ClaimReference(replay.CLAIM_REF),
    )


async def _read(portal: _Portal) -> None:
    async with launch_browser(headless=True) as browser:
        await read_mission_identity(
            browser, storage_state={"cookies": [], "origins": []}, expected=_expected(),
            search_contracts=identity_read_contracts(portal.host), host=portal.host,
        )


def _paths(server) -> list[tuple[str, str]]:
    return [(entry["method"], entry["path"]) for entry in server.log]


def test_positive_control_the_full_read_succeeds_and_the_trap_stays_silent():
    with _Server() as trap:
        trap_origin = f"http://{trap.host}"
        with _Portal(trap_origin) as portal:
            asyncio.run(_read(portal))
    assert _paths(portal) == [
        ("GET", replay.SEARCH_PAGE),
        ("POST", replay.SEARCH),
        ("GET", replay.OPEN),
        ("GET", replay.INDEX),   # requested as its own step, carrying the 302's cookie
        ("POST", replay.FORM),
    ]
    assert trap.log == []        # the page's foreign image was denied before it left


_STEPS = [("GET", replay.SEARCH_PAGE), ("POST", replay.SEARCH), ("GET", replay.INDEX), ("POST", replay.FORM)]


@pytest.mark.parametrize("step", _STEPS, ids=["search-page", "search", "index", "form"])
@pytest.mark.parametrize("status", [302, 307])
@pytest.mark.parametrize("foreign", [True, False], ids=["foreign-trap", "same-host-trap"])
def test_an_unexpected_redirect_reaches_no_destination(step, status, foreign):
    with _Server() as trap:
        trap_origin = f"http://{trap.host}"
        destination = f"{trap_origin}/trap" if foreign else TRAP_PATH
        with _Portal(trap_origin, {step: (status, {"Location": destination}, "")}) as portal:
            with pytest.raises(UnexpectedRedirect):
                asyncio.run(_read(portal))
    assert trap.log == [], "the redirect's foreign destination was contacted"
    assert ("GET", TRAP_PATH) not in _paths(portal), "the redirect's same-host destination was contacted"
    assert ("POST", TRAP_PATH) not in _paths(portal)
    assert _paths(portal)[-1] == step  # nothing was requested after the refused step


@pytest.mark.parametrize("location", ["{trap}/SinAuto_MCMA/expertise/gestionExpert/index", TRAP_PATH,
                                      replay.INDEX + "?x=1"])
def test_a_mission_open_redirect_to_anywhere_but_the_index_reaches_no_destination(location):
    with _Server() as trap:
        trap_origin = f"http://{trap.host}"
        target = location.format(trap=trap_origin)
        with _Portal(trap_origin, {("GET", replay.OPEN): (302, {"Location": target}, "")}) as portal:
            with pytest.raises(UnexpectedRedirect):
                asyncio.run(_read(portal))
    assert trap.log == []
    assert _paths(portal)[-1] == ("GET", replay.OPEN)
