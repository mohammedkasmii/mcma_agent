"""A sanitized replay of the captured SinAuto MCMA read flow
(LIVE_WRITE_EVIDENCE_MATRIX.md, "MCMA Mode Normal read evidence").

Every identifier, plate and reference below is synthetic. The shapes are
the captured ones: a JSON `aaData` body labelled text/html, digit-string
IdSinistre/IdMission, a space-padded ReferenceMission, the H-06 region
padding, the two-ID open answering 302 to /gestionExpert/index, and the
empty-body getMission POST returning an HTML fragment.

No socket is opened. The fakes stand in for the Playwright objects the
reader touches and reproduce the documented semantics the reader relies
on:

  * a context route handler sees only the FIRST request of a redirect
    chain; hops after a 3xx (continued or fulfilled) are followed without
    the handler (playwright.dev, "How request interception works >
    Redirects"). Such hops are logged with via="redirect-hop", so a test
    can prove none was ever made;
  * response.request.redirected_from walks the chain back;
  * route.fetch(max_redirects=0) returns the raw 3xx;
  * an aborted fetch() rejects, so page.evaluate raises.

The two in-page scripts are not executed here: the fake page recognizes
each fixed script and performs what it does (build the same request,
parse the same fields). Their JavaScript is syntax-checked separately.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import urlencode, urljoin, urlsplit

from mcma.portal import sinauto_mission_read as reader

HOST = "sinauto.mamda-mcma.ma"
ORIGIN = f"https://{HOST}"
SEARCH_PAGE = "/SinAuto_MCMA/expertise/frontexpert"
SEARCH = "/SinAuto_MCMA/expertise/FrontExpert/listeMissions"
INDEX = "/SinAuto_MCMA/expertise/gestionExpert/index"

ID_SINISTRE = "4810275"
ID_MISSION = "5193346"
OPEN = (f"/SinAuto_MCMA/expertise/gestionExpert/getSinistre/idSinistre/{ID_SINISTRE}"
        f"/idMission/{ID_MISSION}/rubrique/gestionExpert-index")
FORM = f"/SinAuto_MCMA/expertise/gestionExpert/getMission/idMission/{ID_MISSION}"

DOSSIER_PLATE = "12345-H-6"
PORTAL_PLATE = "12345-H-06"
MISSION_REF = "MCMTEST00001"
CLAIM_REF = "SIN-TEST-0001"


def matching_row(**overrides) -> dict:
    row = {
        "IdSinistre": ID_SINISTRE, "IdMission": ID_MISSION, "ReferenceCie": CLAIM_REF,
        "ReferenceMission": MISSION_REF + "   ", "Matricule": PORTAL_PLATE, "Modereparation": "Normal",
    }
    row.update(overrides)
    return row


def decoy_rows() -> list[dict]:
    """Other rows a serial-number search returns for the same prefix."""
    return [
        {"IdSinistre": "4810001", "IdMission": "5190001", "ReferenceCie": "SIN-TEST-0777",
         "ReferenceMission": "MCMTEST00777   ", "Matricule": "12345-B-06", "Modereparation": "Normal"},
        {"IdSinistre": "4810002", "IdMission": "5190002", "ReferenceCie": "SIN-TEST-0888",
         "ReferenceMission": "MCMTEST00888   ", "Matricule": "123456-H-6", "Modereparation": "Garage"},
    ]


def search_body(rows) -> str:
    return json.dumps({"sEcho": 1, "iTotalRecords": len(rows), "iTotalDisplayRecords": len(rows), "aaData": rows})


def form_fragment(*, id_sinistre=ID_SINISTRE, id_mission=ID_MISSION, reference=MISSION_REF + "   ",
                  plate=PORTAL_PLATE, extra="") -> str:
    parts = ['<form id="formMission">']
    if id_mission is not None:
        parts.append(f'<input type="hidden" id="IdMission" value="{id_mission}">')
    if id_sinistre is not None:
        parts.append(f'<input id="IdSinistre__I" value="{id_sinistre}">')
    if reference is not None:
        parts.append(f'<span id="ReferenceMission__S">{reference}</span>')
    if plate is not None:
        parts.append(f'<input id="MatriculeVeh" value="{plate}">')
    parts.append('<input id="ReferenceDossier" value="">')
    parts.append("<script>window.shouldNeverRun()</script>")
    parts.append(extra)
    parts.append("</form>")
    return "".join(parts)


@dataclass
class Reply:
    status: int = 200
    headers: dict = field(default_factory=lambda: {"content-type": "text/html; charset=UTF-8"})
    body: str = ""


def redirect(location: str, status: int = 302) -> Reply:
    return Reply(status=status, headers={"location": location, "content-type": "text/html"})


def happy_routes(overrides: Optional[dict] = None) -> dict:
    routes = {
        ("GET", SEARCH_PAGE): Reply(body="<html><body>FrontExpert</body></html>"),
        ("POST", SEARCH): Reply(body=search_body([matching_row(), *decoy_rows()])),
        ("GET", OPEN): redirect(INDEX),
        ("GET", INDEX): Reply(body="<html><body><div id='mission'></div></body></html>"),
        ("POST", FORM): Reply(body=form_fragment()),
    }
    routes.update(overrides or {})
    return routes


# Sub-resources each document tries to load once it has arrived.
DEFAULT_SUBRESOURCES = {
    SEARCH_PAGE: [(f"{ORIGIN}/SinAuto_MCMA/js/front.js", "script"), (f"{ORIGIN}/SinAuto_MCMA/css/site.css", "stylesheet")],
    INDEX: [(f"{ORIGIN}/SinAuto_MCMA/js/gestionExpert.js", "script"), ("https://cdn.example.test/lib.js", "script"),
            (f"{ORIGIN}/SinAuto_MCMA/img/logo.png", "image")],
}


@dataclass
class Hit:
    method: str
    url: str
    via: str  # "network", "route.fetch" or "redirect-hop"
    headers: dict
    body: Optional[str]


class ReplayPortal:
    def __init__(self, routes: Optional[dict] = None, subresources: Optional[dict] = None,
                 page_requests: Optional[dict] = None) -> None:
        self.routes = routes if routes is not None else happy_routes()
        self.subresources = DEFAULT_SUBRESOURCES if subresources is None else subresources
        # Requests a loaded document issues on its own (e.g. a portal XHR).
        self.page_requests = page_requests or {}
        self.hits: list[Hit] = []
        self.denied: list[tuple[str, str]] = []

    def respond(self, request: "FakeRequest", via: str) -> Reply:
        self.hits.append(Hit(request.method, request.url, via, dict(request.headers), request.post_data))
        parts = urlsplit(request.url)
        if f"{parts.scheme}://{parts.netloc}" != ORIGIN:
            return Reply(status=599, body="foreign host")
        return self.routes.get((request.method, parts.path), Reply(status=404, body="not found"))

    def paths(self, via: Optional[str] = None) -> list[tuple[str, str]]:
        return [(h.method, urlsplit(h.url).path) for h in self.hits if via is None or h.via == via]


class FakeFrame:
    def __init__(self, parent=None) -> None:
        self.parent_frame = parent


MAIN_FRAME = FakeFrame()


class FakeRequest:
    def __init__(self, url, method="GET", *, resource_type="document", navigation=True, headers=None,
                 post_data=None, frame=MAIN_FRAME, redirected_from=None) -> None:
        self.url = url
        self.method = method
        self.resource_type = resource_type
        self._navigation = navigation
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.post_data = post_data
        self.frame = frame
        self.redirected_from = redirected_from
        self.redirected_to = None

    def is_navigation_request(self) -> bool:
        return self._navigation


class FakeAPIResponse:
    def __init__(self, reply: Reply) -> None:
        self.status = reply.status
        self.headers = dict(reply.headers)
        self.reply = reply


class FakeRoute:
    def __init__(self, request: FakeRequest, portal: ReplayPortal) -> None:
        self.request = request
        self._portal = portal
        self.outcome: Optional[str] = None
        self.fulfilled: Optional[Reply] = None
        self.fetch_max_redirects = "unset"

    async def continue_(self) -> None:
        self.outcome = "continue"

    async def abort(self, error_code=None) -> None:
        self.outcome = "abort"

    async def fetch(self, *, max_redirects=None) -> FakeAPIResponse:
        self.fetch_max_redirects = max_redirects
        if max_redirects != 0:
            raise AssertionError("the reader must fetch the redirecting step without following it")
        return FakeAPIResponse(self._portal.respond(self.request, "route.fetch"))

    async def fulfill(self, *, response: Optional[FakeAPIResponse] = None, status=None, content_type=None,
                      body=None) -> None:
        self.outcome = "fulfill"
        if response is not None:
            self.fulfilled = response.reply
        else:
            self.fulfilled = Reply(status=status, headers={"content-type": content_type}, body=body)


class BlockedByClient(Exception):
    """What a page sees when the guard aborts its request."""


class FakeResponse:
    def __init__(self, url, status, request) -> None:
        self.url = url
        self.status = status
        self.request = request


class FakeContext:
    def __init__(self, portal: ReplayPortal, options: dict) -> None:
        self.portal = portal
        self.options = options
        self.handler = None
        self.ws_handler = None
        self.closed_count = 0
        self.listeners: dict[str, list] = {}
        self.pages: list[FakePage] = []

    async def route(self, pattern, handler) -> None:
        assert pattern == "**/*"
        self.handler = handler

    async def route_web_socket(self, pattern, handler) -> None:
        assert pattern == "**/*"
        self.ws_handler = handler

    def on(self, event, callback) -> None:
        self.listeners.setdefault(event, []).append(callback)

    async def new_page(self) -> "FakePage":
        page = FakePage(self)
        self.pages.append(page)
        return page

    async def close(self) -> None:
        self.closed_count += 1

    async def send(self, request: FakeRequest) -> tuple[FakeRequest, Reply]:
        if self.handler is None:
            raise AssertionError("a request was sent before the guard was installed")
        route = FakeRoute(request, self.portal)
        await self.handler(route)
        if route.outcome == "abort":
            self.portal.denied.append((request.method, request.url))
            raise BlockedByClient("net::ERR_BLOCKED_BY_CLIENT")
        if route.outcome == "continue":
            reply = self.portal.respond(request, "network")
        elif route.outcome == "fulfill":
            reply = route.fulfilled
        else:
            raise AssertionError("the guard left a request unresolved")
        # Playwright follows redirects itself; the handler never sees a hop.
        hops = 0
        while reply.status in (301, 302, 303, 307, 308):
            hops += 1
            assert hops < 10
            target = urljoin(request.url, reply.headers["location"])
            method = "GET" if reply.status in (301, 302, 303) else request.method
            nxt = FakeRequest(target, method, resource_type=request.resource_type,
                              navigation=request.is_navigation_request(), headers=request.headers,
                              frame=request.frame, redirected_from=request)
            request.redirected_to = nxt
            reply = self.portal.respond(nxt, "redirect-hop")
            request = nxt
        return request, reply


class _FieldReader(HTMLParser):
    """querySelectorAll('#id') for the four form fields, inert."""

    _VOID = {"input", "br", "img", "meta", "link", "hr"}

    def __init__(self, wanted: dict) -> None:
        super().__init__()
        self.ids = {selector[1:]: name for name, selector in wanted.items()}
        self.counts = {name: 0 for name in wanted}
        self.values: dict = {}
        self._open: list = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        name = self.ids.get(attrs.get("id"))
        if name is not None:
            self.counts[name] += 1
            if tag in ("input", "select", "textarea"):
                self.values[name] = attrs.get("value", "")
            elif tag not in self._VOID:
                self.values[name] = ""
                self._open.append((tag, name))
                return
        if tag not in self._VOID:
            self._open.append((tag, None))

    def handle_endtag(self, tag):
        while self._open:
            open_tag, _ = self._open.pop()
            if open_tag == tag:
                break

    def handle_data(self, data):
        for _tag, name in self._open:
            if name is not None:
                self.values[name] += data


class FakePage:
    def __init__(self, context: FakeContext) -> None:
        self.context = context
        self.url = "about:blank"
        self.evaluated: list[str] = []

    def on(self, *_args) -> None:
        return None

    async def goto(self, url) -> FakeResponse:
        request = FakeRequest(url)
        final, reply = await self.context.send(request)
        self.url = final.url
        await self._load_subresources(urlsplit(final.url).path)
        return FakeResponse(final.url, reply.status, final)

    async def _load_subresources(self, path) -> None:
        for url, kind in self.context.portal.subresources.get(path, []):
            try:
                await self.context.send(FakeRequest(url, resource_type=kind, navigation=False))
            except BlockedByClient:
                pass
        for spec in self.context.portal.page_requests.get(path, []):
            try:
                await self.context.send(FakeRequest(**spec))
            except BlockedByClient:
                pass

    async def evaluate(self, script, arg=None):
        if script == reader.SEARCH_JS:
            url, fields = arg
            self.evaluated.append("search")
            request = FakeRequest(url, "POST", resource_type="fetch", navigation=False, headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            }, post_data=urlencode([tuple(pair) for pair in fields]))
            final, reply = await self.context.send(request)
            return {"status": reply.status, "redirected": final is not request, "url": final.url, "text": reply.body}
        if script == reader.FORM_JS:
            url, fields = arg
            self.evaluated.append("form")
            request = FakeRequest(url, "POST", resource_type="fetch", navigation=False, headers={
                "X-Requested-With": "XMLHttpRequest", "Accept": "text/html, */*; q=0.01",
            })
            final, reply = await self.context.send(request)
            parser = _FieldReader(dict(fields))
            parser.feed(reply.body)
            values = {name: (parser.values.get(name) if parser.counts[name] == 1 else None)
                      for name in parser.counts}
            return {"status": reply.status, "redirected": final is not request, "url": final.url,
                    "counts": parser.counts, "values": values}
        raise AssertionError("the reader evaluated a script the replay does not know")


class FakeBrowser:
    def __init__(self, portal: ReplayPortal) -> None:
        self.portal = portal
        self.contexts: list[FakeContext] = []

    async def new_context(self, **options) -> FakeContext:
        context = FakeContext(self.portal, options)
        self.contexts.append(context)
        return context


class LaunchRecorder:
    def __init__(self, browser: FakeBrowser) -> None:
        self.browser = browser
        self.headless_calls: list[bool] = []

    def __call__(self, *, headless=False):
        @asynccontextmanager
        async def _launch():
            self.headless_calls.append(headless)
            yield self.browser
        return _launch()
