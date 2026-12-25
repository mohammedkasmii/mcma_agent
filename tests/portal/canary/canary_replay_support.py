"""A fake Playwright browser for the supervised canary, replaying the
captured SinAuto MCMA flow (sanitized, synthetic values only).

Every request -- the search page, the canary's own search and saved-row
reads, the mission open and its 302, the index, the page's own form and
table loads, and the portal's row save fired by the checkmark -- goes
through the REAL installed route handler (the guard shared with the DRY_RUN
reader). The fake answers route.fetch(max_redirects=0) from a small
in-memory portal and records every request the portal actually received,
so a test can assert what was (and was never) sent.

The golden DOM primitives themselves are covered elsewhere
(tests/portal/writer/test_golden_driver_parity.py); FakeDriver records the
order in which the canary calls them and performs the save through the
guard, as the real checkmark handler would."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

from mcma.portal.mission import _DETECT_WORKFLOW_JS
from mcma.portal.mode_normal_canary import (
    EDITING_ROW_COUNT_JS,
    FIELD_TAG_JS,
    PROBE_CALCULATIONS_JS,
    READ_EDITING_ROW_JS,
    READ_FIELD_JS,
    READ_TOTALS_JS,
)
from mcma.portal.mode_normal_live import ID_RUBRIQUE_SELECTOR, MONTANT_HT_SELECTOR, TAXE_SELECTOR
from mcma.portal.sinauto_mission_read import LIVE_FORM_JS, SAVED_ROWS_JS, SEARCH_JS

HOST = "sinauto.mamda-mcma.ma"
ORIGIN = f"https://{HOST}"
SEARCH_PAGE = "/SinAuto_MCMA/expertise/frontexpert"
SEARCH = "/SinAuto_MCMA/expertise/FrontExpert/listeMissions"
INDEX = "/SinAuto_MCMA/expertise/gestionExpert/index"
ROWS = "/SinAuto_MCMA/expertise/gestionExpert/listeRapportDefDet"
SAVE = "/SinAuto_MCMA/expertise/gestionExpert/fixtureSaveRow"  # a fixture path; the canary never names it
ID_SINISTRE = "4810275"
ID_MISSION = "5193346"
OPEN = (f"/SinAuto_MCMA/expertise/gestionExpert/getSinistre/idSinistre/{ID_SINISTRE}"
        f"/idMission/{ID_MISSION}/rubrique/gestionExpert-index")
FORM = f"/SinAuto_MCMA/expertise/gestionExpert/getMission/idMission/{ID_MISSION}"
DOSSIER_PLATE = "11111-A-1"
PORTAL_PLATE = "11111-A-01"
MISSION_REF = "MCMTEST00001"
CLAIM_REF = "SIN-TEST-0001"


def matching_row(**overrides) -> dict:
    row = {"IdSinistre": ID_SINISTRE, "IdMission": ID_MISSION, "ReferenceCie": CLAIM_REF,
           "ReferenceMission": MISSION_REF + "   ", "Matricule": PORTAL_PLATE}
    row.update(overrides)
    return row


def decoy_rows() -> list:
    return [
        {"IdSinistre": "4810001", "IdMission": "5190001", "ReferenceCie": "SIN-TEST-0777",
         "ReferenceMission": "MCMTEST00777   ", "Matricule": "11111-B-01"},
        {"IdSinistre": "4810002", "IdMission": "5190002", "ReferenceCie": "SIN-TEST-0888",
         "ReferenceMission": "MCMTEST00888   ", "Matricule": "111112-A-1"},
    ]


def api_amount(value) -> str:
    return f"{Decimal(value):.4f}"


def saved_row(row_id: int, rubrique: str, ht, taxe, *, ttc=None, vetuste="0") -> dict:
    ht, taxe = Decimal(ht), Decimal(taxe)
    return {"IdRapportDefDet": str(row_id), "IdRubrique": rubrique, "LibRubrique": f"LIB {rubrique}",
            "MontantHT": api_amount(ht), "Taxe": api_amount(taxe),
            "MontantTTC": api_amount(ht + taxe if ttc is None else Decimal(ttc)),
            "TauxVetuste": ".0000", "MontantVetuste": api_amount(vetuste)}


class Portal:
    """The server side. `received` lists every request that reached it."""

    def __init__(self) -> None:
        self.search_rows: list = [matching_row(), *decoy_rows()]
        self.form = {"id_sinistre": ID_SINISTRE, "id_mission": ID_MISSION,
                     "reference_mission": MISSION_REF + "  ", "matricule": PORTAL_PLATE}
        self.saved: list = []
        self.next_row_id = 900
        self.received: list = []
        self.overrides: dict = {}         # (method, path) -> (status, headers, body)
        self.saved_rows_body: Optional[str] = None
        self.store_override: dict = {}    # rubrique -> dict of field overrides when saved
        self.drop_save = False
        self.on_save = None               # callable(portal) after a stored save

    def answer(self, method: str, url: str, body: Optional[str]) -> tuple:
        path = urlsplit(url).path
        self.received.append((method, path))
        if (method, path) in self.overrides:
            return self.overrides[(method, path)]
        html = {"content-type": "text/html; charset=UTF-8"}
        if (method, path) == ("GET", SEARCH_PAGE):
            return 200, html, "<html>FrontExpert</html>"
        if (method, path) == ("POST", SEARCH):
            return 200, html, json.dumps({"sEcho": 1, "aaData": self.search_rows})
        if (method, path) == ("GET", OPEN):
            return 302, {"location": INDEX, "set-cookie": "SEL=1; Path=/"}, ""
        if (method, path) == ("GET", INDEX):
            return 200, html, "<html>index</html>"
        if (method, path) == ("POST", FORM):
            return 200, html, "<form>fragment</form>"
        if (method, path) == ("POST", ROWS):
            if self.saved_rows_body is not None:
                return 200, html, self.saved_rows_body
            return 200, html, json.dumps({"aaData": self.saved})
        if (method, path) == ("POST", SAVE):
            if not self.drop_save:
                fields = dict(parse_qsl(body or ""))
                rubrique = fields["IdRubrique"]
                row = saved_row(self.next_row_id, rubrique, fields["MontantHT"], fields.get("Taxe") or "0")
                row.update(self.store_override.get(rubrique, {}))
                self.saved.append(row)
                self.next_row_id += 1
                if self.on_save is not None:
                    self.on_save(self)
            return 200, {"content-type": "application/json"}, '{"result":"OK"}'
        return 404, {"content-type": "text/plain"}, "not found"

    def writes(self) -> list:
        return [r for r in self.received if r == ("POST", SAVE)]


class FakeFrame:
    parent_frame = None


class FakeRequest:
    def __init__(self, url, method, resource_type, *, navigation, frame, headers=None, body=None):
        self.url, self.method, self.resource_type = url, method, resource_type
        self._navigation, self.frame, self.post_data = navigation, frame, body
        self.headers = dict(headers or {})
        self.redirected_from = None

    def is_navigation_request(self):
        return self._navigation


class FakeAPIResponse:
    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body


class FakeRoute:
    def __init__(self, request, portal: Portal):
        self.request = request
        self.portal = portal
        self.outcome: Optional[str] = None
        self.fetched: Optional[FakeAPIResponse] = None
        self.fulfilled: Any = None

    async def fetch(self, *, max_redirects=None):
        assert max_redirects == 0, "the guard must never let route.fetch follow a redirect"
        status, headers, body = self.portal.answer(self.request.method, self.request.url, self.request.post_data)
        self.fetched = FakeAPIResponse(status, headers, body)
        return self.fetched

    async def fulfill(self, *, response=None, status=None, content_type=None, body=None):
        self.outcome = "fulfill"
        if response is not None:
            self.fulfilled = (response.status, response.headers, response.body)
        else:
            self.fulfilled = (status, {"content-type": content_type}, body)

    async def abort(self, code=None):
        self.outcome = "abort"

    async def continue_(self):  # pragma: no cover - asserted never to happen
        self.outcome = "continue"


class FakeResponse:
    def __init__(self, status, url, request):
        self.status, self.url, self.request = status, url, request


class FakePage:
    def __init__(self, context: "FakeContext"):
        self.context = context
        self.portal = context.portal
        self.main_frame = FakeFrame()
        self.handlers: dict = {}
        self.calls: list = []
        self.goto_urls: list = []
        # DOM state
        self.dom_form: Any = None
        self.editing: Any = None
        self.fields: dict = {}
        self.workflow = {"normal": True, "pec": False}
        self.form_loads_by_script = True
        self.extra_index_xhr = False
        # The live index's own background requests, sent before getMission.
        self.index_background = False
        self.missing_calc: list = []
        self.totals_override: Optional[dict] = None
        self.ajouter_request = False
        self.calc_request = False
        self.save_requests = 1
        self.on_checkmark = None

    # -- the network, through the real handler --
    async def send(self, url, method="GET", rtype="xhr", *, navigation=False, headers=None, body=None, frame=None):
        request = FakeRequest(url, method, rtype, navigation=navigation,
                              frame=self.main_frame if frame is None else frame, headers=headers, body=body)
        route = FakeRoute(request, self.portal)
        await self.context.route_handler(route)
        self.context.routes.append(route)
        return route

    async def goto(self, url):
        self.goto_urls.append(url)
        route = await self.send(url, "GET", "document", navigation=True)
        if route.outcome != "fulfill":
            raise RuntimeError("net::ERR_BLOCKED_BY_CLIENT")
        status = route.fulfilled[0]
        if urlsplit(url).path == INDEX and status == 200:
            await self._index_scripts()
        return FakeResponse(status, url, route.request)

    async def _index_scripts(self):
        """What the real index page's own script does after load."""
        if self.index_background:
            xrw = {"X-Requested-With": "XMLHttpRequest"}
            await self.send(ORIGIN + "/SinAuto_MCMA/expertise/gestionExpert/listeMissionExpert", "POST",
                            headers={**xrw, "content-type": "application/x-www-form-urlencoded"}, body="sEcho=1")
            await self.send(ORIGIN + "/SinAuto_MCMA/expertise/notification/ged", "GET", headers=xrw)
            await self.send(ORIGIN + "/SinAuto_MCMA/expertise/notification/alerte", "GET", "fetch", headers=xrw)
        if self.extra_index_xhr:
            await self.send(ORIGIN + "/SinAuto_MCMA/expertise/notification/count", "POST",
                            headers={"X-Requested-With": "XMLHttpRequest"}, body="a=1")
        if self.form_loads_by_script:
            route = await self.send(ORIGIN + FORM, "POST", headers={"X-Requested-With": "XMLHttpRequest"})
            if route.outcome == "fulfill" and route.fulfilled[0] == 200:
                self.dom_form = dict(self.portal.form)
        await self.send(ORIGIN + ROWS, "POST", headers={
            "X-Requested-With": "XMLHttpRequest",
            "content-type": "application/x-www-form-urlencoded; charset=UTF-8"},
            body=f"IdMission={ID_MISSION}")

    async def _fetch_script(self, url, body, ctype):
        headers = {"X-Requested-With": "XMLHttpRequest"}
        if ctype:
            headers["content-type"] = ctype
        route = await self.send(url, "POST", "fetch", headers=headers, body=body)
        if route.outcome != "fulfill":
            raise RuntimeError("TypeError: Failed to fetch")
        status, _headers, text = route.fulfilled
        return {"status": status, "redirected": False, "url": url, "text": text}

    async def wait_for_timeout(self, ms):
        await asyncio.sleep(0)

    def on(self, event, cb):
        self.handlers.setdefault(event, []).append(cb)

    def employee_closes(self):
        for cb in self.handlers.get("close", []):
            cb()
        self.context.fire_close()

    async def evaluate(self, script, arg=None):
        form_ct = "application/x-www-form-urlencoded; charset=UTF-8"
        if script is SEARCH_JS:
            url, fields = arg
            return await self._fetch_script(url, urlencode([tuple(pair) for pair in fields]), form_ct)
        if script is SAVED_ROWS_JS:
            url, id_mission = arg
            return await self._fetch_script(url, urlencode([("IdMission", id_mission)]), form_ct)
        if script is LIVE_FORM_JS:
            counts, values = {}, {}
            for name, _selector in arg:
                present = self.dom_form is not None and name in self.dom_form
                counts[name] = 1 if present else 0
                values[name] = self.dom_form[name] if present else None
            return {"counts": counts, "values": values}
        if script is _DETECT_WORKFLOW_JS:
            return dict(self.workflow)
        if script is EDITING_ROW_COUNT_JS:
            n = 1 if self.editing is not None else 0
            return {"ht": n, "rub": n}
        if script is READ_EDITING_ROW_JS:
            e = self.editing or {}
            return {"rubrique": e.get("rubrique"), "ht": e.get("ht"), "taxe": e.get("taxe")}
        if script is PROBE_CALCULATIONS_JS:
            return list(self.missing_calc)
        if script is READ_TOTALS_JS:
            if self.totals_override is not None:
                return dict(self.totals_override)
            ht = sum((Decimal(r["MontantHT"]) for r in self.portal.saved), Decimal("0"))
            tva = sum((Decimal(r["Taxe"]) for r in self.portal.saved), Decimal("0"))
            return {"total_tva": f"{tva:.2f}", "total_ttc": f"{ht + tva:.2f}"}
        if script is FIELD_TAG_JS:
            return "input"
        if script is READ_FIELD_JS:
            return self.fields.get(arg)
        if isinstance(script, str) and script.startswith("() => document.querySelectorAll('#"):
            return 1
        raise AssertionError(f"unexpected script: {str(script)[:60]}")


class FakeDriver:
    def __init__(self, page: FakePage):
        self.page = page

    async def ensure_vehicle_repairable(self):
        self.page.calls.append("veh")
        return True

    async def click_ajouter(self):
        self.page.calls.append("ajouter")
        if self.page.ajouter_request:
            await self.page.send(ORIGIN + "/SinAuto_MCMA/expertise/gestionExpert/addRow", "POST",
                                 headers={"X-Requested-With": "XMLHttpRequest"}, body="x=1")
        self.page.editing = {"rubrique": None, "ht": None, "taxe": None}

    async def safe_select_option(self, selector, value):
        self.page.calls.append(("select", selector, value))
        if selector == ID_RUBRIQUE_SELECTOR:
            self.page.editing["rubrique"] = value
        else:
            self.page.fields[selector] = value
        return True

    async def safe_fill_input(self, selector, value):
        self.page.calls.append(("fill", selector, value))
        if selector == MONTANT_HT_SELECTOR:
            self.page.editing["ht"] = value
        elif selector == TAXE_SELECTOR:
            self.page.editing["taxe"] = value
        else:
            self.page.fields[selector] = value
        return True

    async def click_row_checkmark(self):
        page = self.page
        page.calls.append("checkmark")
        if page.on_checkmark is not None:
            await page.on_checkmark(page)
        e = page.editing or {}
        body = urlencode({"IdMission": ID_MISSION, "IdRubrique": e.get("rubrique") or "",
                          "MontantHT": e.get("ht") or "", "Taxe": e.get("taxe") or "0"})
        saved = False
        for _ in range(page.save_requests):
            route = await page.send(ORIGIN + SAVE, "POST", headers={
                "X-Requested-With": "XMLHttpRequest",
                "content-type": "application/x-www-form-urlencoded; charset=UTF-8"}, body=body)
            saved = saved or route.outcome == "fulfill"
        if saved:
            page.editing = None
            # the table's success callback reloads it
            await page.send(ORIGIN + ROWS, "POST", headers={
                "X-Requested-With": "XMLHttpRequest",
                "content-type": "application/x-www-form-urlencoded; charset=UTF-8"},
                body=f"IdMission={ID_MISSION}")

    async def trigger_native_calculations(self):
        self.page.calls.append("calc")
        if self.page.calc_request:
            await self.page.send(ORIGIN + "/SinAuto_MCMA/expertise/gestionExpert/calculer", "POST",
                                 headers={"X-Requested-With": "XMLHttpRequest"}, body="a=1")
        return {}


class FakeContext:
    def __init__(self, options, portal: Portal):
        self.options = options
        self.portal = portal
        self.route_handler: Any = None
        self.ws_handler: Any = None
        self.handlers: dict = {}
        self.routes: list = []
        self.closed = False
        self.page = FakePage(self)

    async def new_page(self):
        return self.page

    async def route(self, pattern, handler):
        self.route_handler = handler

    async def route_web_socket(self, pattern, handler):
        self.ws_handler = handler

    def on(self, event, cb):
        self.handlers.setdefault(event, []).append(cb)

    def fire_close(self):
        for cb in self.handlers.get("close", []):
            cb()

    async def close(self):
        if not self.closed:
            self.closed = True
            self.fire_close()


class FakeBrowser:
    def __init__(self, configure):
        self.contexts: list = []
        self.configure = configure
        self.portal = Portal()

    async def new_context(self, **options):
        context = FakeContext(options, self.portal)
        self.configure(context.page)
        self.contexts.append(context)
        return context


class Harness:
    def __init__(self, configure=lambda page: None):
        self.launches: list = []
        self.browser = FakeBrowser(configure)

    @asynccontextmanager
    async def launcher(self, *, headless):
        self.launches.append(headless)
        yield self.browser

    @property
    def portal(self) -> Portal:
        return self.browser.portal

    @property
    def page(self) -> FakePage:
        return self.browser.contexts[0].page

    @property
    def context(self) -> FakeContext:
        return self.browser.contexts[0]

    def route_outcomes(self) -> set:
        return {r.outcome for r in self.context.routes} if self.browser.contexts else set()


def redirect(location: str, status: int = 302) -> tuple:
    return status, {"location": urljoin(ORIGIN + "/", location)}, ""
