"""
mcma.portal.sinauto_mission_read -- the read-only MCMA mission identity
read, as the real SinAuto portal performs it.

Source: LIVE_WRITE_EVIDENCE_MATRIX.md, "MCMA Mode Normal read evidence"
(manual network capture, 2026-12-21). The generic ReadCapability search/
open pair was written against mock_server.py and differs from the capture
in three independent ways (two search fields instead of four, a `data`
array instead of `aaData`, and the mission ID placed in the sinistre slot
of a one-ID link). That pair stays as it is for the mock and pilot flows;
this module is the production path for the workstation DRY_RUN identity
gate.

The flow, each step exact and single-use:

  1. GET  /SinAuto_MCMA/expertise/frontexpert                   (document)
       fetched by the guard but given to the browser as an inert
       placeholder (INERT_SEARCH_HTML): the real page's scripts, images
       and background requests (mission lists, notifications, GED) never
       run, so the exact search below is the only search sent.
  2. POST /SinAuto_MCMA/expertise/FrontExpert/listeMissions     (XHR)
       ReferenceCie, TypeMission, Modereparation blank; Matricule = the
       plate's serial number. The body is JSON under `aaData` although
       the portal labels it text/html.
  3. Select exactly one row matching the FULL plate and both dossier
     references (a serial search may return several rows).
  4. GET  .../getSinistre/idSinistre/{S}/idMission/{M}/rubrique/gestionExpert-index
       must answer exactly 302 -> /SinAuto_MCMA/expertise/gestionExpert/index.
  5. GET  /SinAuto_MCMA/expertise/gestionExpert/index           (document)
  6. POST .../getMission/idMission/{M}  (empty body, XHR) -> HTML fragment,
       parsed inert (DOMParser: no script runs, nothing loads).
  7. The form's #IdSinistre__I, #IdMission, #ReferenceMission__S and
     #MatriculeVeh must agree with the selected row and the dossier.

Network policy: default-deny, installed on the context before the first
page exists. Each phase admits only its own exact step. A denied static
sub-resource (the pages' own scripts, styles, images, fonts) is expected
and harmless; any other denied request -- another document, an XHR, a
frame, a popup, a websocket -- is a violation and the read fails closed.

Redirects never reach the browser. Playwright shows a route handler only
the FIRST request of a redirect chain and lets the browser follow every
hop on its own, unguarded. So the guard performs each admitted step
itself with route.fetch(max_redirects=0) and inspects the raw answer
before anything else is sent:

  * a 3xx on any step is refused (the request is aborted, the hop is
    never made), except the one captured redirect of step 4, which must
    be exactly 302 to the index path;
  * that captured 302 is not handed to the browser either. The guard
    records it and gives the navigation a fixed inert landing page; the
    reader then requests the index itself as step 5, through the same
    guard, so the destination of the redirect is policy-checked like any
    other request;
  * every other answer is passed to the browser as fetched.

Cookies the portal sets on any step land in the context's cookie jar,
which route.fetch shares with the browser context.

Identity: the dossier references come from the extracted report
(numero_dossier -> ReferenceMission, numero_sinistre -> ReferenceCie). The
editable #ReferenceDossier is empty on the real form and is not read.
`insurer_reference` (the Wexia reference) has no portal counterpart in the
capture and is not compared here.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import TYPE_CHECKING, Optional, Sequence
from urllib.parse import urljoin

from mcma.domain.values import RegistrationPlate
from mcma.portal.canonical import canonicalize_request
from mcma.portal.capabilities import portal_origin
from mcma.portal.contracts import Decision, RouteContract, evaluate_request
from mcma.portal.final_endpoints import is_permanently_blocked
from mcma.portal.identity import ExpectedIdentity
from mcma.portal.interception import hardened_context_options
from mcma.portal.sinauto_contracts import (
    MISSION_SEARCH_BODY_FIELDS, SAVED_ROWS_ROUTE, mission_read_contracts,
    sinauto_allowed_host,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from playwright.async_api import Route, WebSocketRoute


# --------------------------------------------------------------------- #
# Outcomes
# --------------------------------------------------------------------- #


class IdentityNotConfirmed(Exception):
    """The read worked but did not positively confirm the dossier: no
    candidate, several, conflicting evidence, missing evidence, or a form
    that disagrees. Carries a fixed reason code only, never a value."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SinAutoReadFailed(Exception):
    """The read itself failed. Subclasses name the stage; messages are
    fixed and never quote portal content."""


class MalformedSearchResponse(SinAutoReadFailed):
    pass


class MalformedMissionId(SinAutoReadFailed):
    pass


class UnexpectedRedirect(SinAutoReadFailed):
    pass


class UnexpectedResponse(SinAutoReadFailed):
    pass


class NetworkPolicyViolation(SinAutoReadFailed):
    pass


# --------------------------------------------------------------------- #
# Plates and references
# --------------------------------------------------------------------- #

# serial digits, series letter(s), region code: "12345-H-6", "12345 | H | 06".
# The series may be Latin or Arabic; the tatweel that renders some Arabic
# letters is dropped before comparison.
_PLATE_PARTS = re.compile(r"^\s*(\d{1,7})\s*[-/|]?\s*([^\W\d_]{1,3})\s*[-/|]?\s*(\d{1,2})\s*$")
_TATWEEL = "\u0640"


def _plate_parts(raw: object) -> Optional[tuple[str, str, int]]:
    if not isinstance(raw, str):
        return None
    match = _PLATE_PARTS.match(raw.replace(_TATWEEL, ""))
    if match is None:
        return None
    serial, series, region = match.groups()
    nfkd = unicodedata.normalize("NFKD", series)
    series = "".join(c for c in nfkd if not unicodedata.combining(c)).upper()
    return serial, series, int(region)


def plates_match(observed: object, expected: RegistrationPlate) -> bool:
    """True only for the same plate. The one tolerated difference is the
    region code's zero padding (H-6 versus H-06, observed on SinAuto); the
    serial and series must be identical. A plate that does not split into
    those three parts is compared on its normalized form, exactly."""
    if not isinstance(observed, str) or not observed.strip():
        return False
    left, right = _plate_parts(observed), _plate_parts(expected.raw)
    if left is not None and right is not None:
        return left == right
    try:
        return RegistrationPlate(observed) == expected
    except ValueError:
        return False


def plate_search_prefix(plate: RegistrationPlate) -> Optional[str]:
    """The serial number the portal's own search used as Matricule."""
    parts = _plate_parts(plate.raw)
    return parts[0] if parts is not None else None


def _stripped(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


_PORTAL_ID = re.compile(r"^[1-9][0-9]{0,8}$")


def parse_portal_id(value: object) -> int:
    """SinAuto sends IdSinistre/IdMission as digit strings. Accepts a
    canonical positive digit string (or a positive int) and nothing else:
    no sign, no spaces, no leading zero, at most nine digits."""
    if isinstance(value, bool):
        raise MalformedMissionId("malformed SinAuto id")
    if isinstance(value, int):
        if 0 < value <= 999_999_999:
            return value
        raise MalformedMissionId("malformed SinAuto id")
    if isinstance(value, str) and _PORTAL_ID.match(value):
        return int(value)
    raise MalformedMissionId("malformed SinAuto id")


# --------------------------------------------------------------------- #
# Search results
# --------------------------------------------------------------------- #

_MAX_RESPONSE_CHARS = 2_000_000


@dataclass(frozen=True)
class SinAutoCandidate:
    id_sinistre: int
    id_mission: int
    reference_mission: str
    reference_cie: str
    matricule: str


def parse_search_rows(text: object) -> tuple[dict, ...]:
    if not isinstance(text, str) or len(text) > _MAX_RESPONSE_CHARS:
        raise MalformedSearchResponse("search response is not a bounded text body")
    try:
        payload = json.loads(text)
    except ValueError:
        raise MalformedSearchResponse("search response is not JSON") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("aaData"), list):
        raise MalformedSearchResponse("search response has no aaData array")
    rows = payload["aaData"]
    if not all(isinstance(row, dict) for row in rows):
        raise MalformedSearchResponse("search response rows are not objects")
    return tuple(rows)


def require_complete_identity(expected: ExpectedIdentity) -> None:
    if expected.mission_reference is None:
        raise IdentityNotConfirmed("MISSION_REFERENCE_MISSING")
    if expected.claim_reference is None:
        raise IdentityNotConfirmed("CLAIM_REFERENCE_MISSING")
    if plate_search_prefix(expected.registration) is None:
        raise IdentityNotConfirmed("PLATE_NOT_SEARCHABLE")


def select_candidate(rows: Sequence[dict], expected: ExpectedIdentity) -> SinAutoCandidate:
    """Exactly one row must match the full plate AND both references.
    Another row carrying the same mission reference with any other plate
    or claim reference is conflicting evidence, never a tie-break."""
    require_complete_identity(expected)
    assert expected.mission_reference is not None and expected.claim_reference is not None
    mission_ref = expected.mission_reference.value
    claim_ref = expected.claim_reference.value
    full, conflicting = [], 0
    for row in rows:
        same_mission = _stripped(row.get("ReferenceMission")) == mission_ref
        same_claim = _stripped(row.get("ReferenceCie")) == claim_ref
        same_plate = plates_match(row.get("Matricule"), expected.registration)
        if same_mission and same_claim and same_plate:
            full.append(row)
        elif same_mission:
            conflicting += 1
    if not full:
        raise IdentityNotConfirmed("NO_MATCHING_CANDIDATE")
    if len(full) > 1:
        raise IdentityNotConfirmed("AMBIGUOUS_CANDIDATES")
    if conflicting:
        raise IdentityNotConfirmed("CONFLICTING_CANDIDATES")
    row = full[0]
    return SinAutoCandidate(
        id_sinistre=parse_portal_id(row.get("IdSinistre")),
        id_mission=parse_portal_id(row.get("IdMission")),
        reference_mission=mission_ref,
        reference_cie=claim_ref,
        matricule=row["Matricule"],
    )


# --------------------------------------------------------------------- #
# The opened form
# --------------------------------------------------------------------- #

FORM_FIELDS = {
    "id_sinistre": "#IdSinistre__I",
    "id_mission": "#IdMission",
    "reference_mission": "#ReferenceMission__S",
    "matricule": "#MatriculeVeh",
}


def verify_form(form: object, candidate: SinAutoCandidate, expected: ExpectedIdentity) -> None:
    """Every field must be present exactly once and agree. A field that is
    absent, blank or duplicated is missing evidence, never agreement."""
    counts = form.get("counts") if isinstance(form, dict) else None
    values = form.get("values") if isinstance(form, dict) else None
    if not isinstance(counts, dict) or not isinstance(values, dict):
        raise IdentityNotConfirmed("FORM_UNREADABLE")
    for name in FORM_FIELDS:
        if counts.get(name) != 1:
            raise IdentityNotConfirmed("FORM_FIELD_MISSING_OR_DUPLICATED")
    try:
        form_sinistre = parse_portal_id(_stripped(values.get("id_sinistre")))
        form_mission = parse_portal_id(_stripped(values.get("id_mission")))
    except MalformedMissionId:
        raise IdentityNotConfirmed("FORM_ID_UNREADABLE") from None
    if form_sinistre != candidate.id_sinistre:
        raise IdentityNotConfirmed("FORM_SINISTRE_MISMATCH")
    if form_mission != candidate.id_mission:
        raise IdentityNotConfirmed("FORM_MISSION_MISMATCH")
    if _stripped(values.get("reference_mission")) != candidate.reference_mission:
        raise IdentityNotConfirmed("FORM_MISSION_REFERENCE_MISMATCH")
    if not plates_match(values.get("matricule"), expected.registration):
        raise IdentityNotConfirmed("FORM_PLATE_MISMATCH")
    if expected.id_sinistre is not None:
        try:
            dossier_sinistre = parse_portal_id(expected.id_sinistre.value.strip())
        except MalformedMissionId:
            raise IdentityNotConfirmed("DOSSIER_SINISTRE_UNREADABLE") from None
        if dossier_sinistre != candidate.id_sinistre:
            raise IdentityNotConfirmed("DOSSIER_SINISTRE_MISMATCH")


# --------------------------------------------------------------------- #
# Network policy
# --------------------------------------------------------------------- #

# Sub-resources a page may try to load. Denying them is expected and is
# not a violation: the reader needs no portal script to run.
STATIC_RESOURCE_TYPES = frozenset({"script", "stylesheet", "image", "font", "media", "manifest", "texttrack"})
_XHR_TYPES = frozenset({"xhr", "fetch"})


class ReadPhase(Enum):
    SEARCH_PAGE = "SEARCH_PAGE"
    SEARCH = "SEARCH"
    OPEN = "OPEN"
    INDEX = "INDEX"
    FORM = "FORM"
    CLOSED = "CLOSED"


@dataclass
class _Step:
    contract: RouteContract
    kind: str  # "document" or "xhr"
    redirect_to: Optional[str] = None
    # Serve the answer as INERT_SEARCH_HTML: the real page never reaches
    # the browser, so none of its scripts, images or background requests
    # run. Only the agent's own exact steps follow.
    inert: bool = False
    used: bool = False


@dataclass(frozen=True)
class RequestFacts:
    url: str
    method: str
    resource_type: str
    is_navigation: bool
    is_main_frame: bool
    content_type: Optional[str]
    post_data: Optional[str]
    requested_with: Optional[str]


@dataclass(frozen=True)
class PolicyDecision:
    allow: bool
    redirect_to: Optional[str] = None
    # Opaque to the route handler: handed back to the policy's optional
    # note_status(token, status) once the admitted request was answered.
    token: object = None
    # The admitted document is fetched (the server sees the visit) but the
    # browser is given INERT_SEARCH_HTML instead of the page.
    inert: bool = False
    # The policy wants the answer's text (note_body(token, text)) before the
    # browser gets it unchanged -- the canary's row creates and its table
    # reloads only.
    capture_body: bool = False


class SinAutoMissionReadPolicy:
    """One read, one candidate, each step admitted once in its phase:

      SEARCH_PAGE -> SEARCH -> OPEN -> INDEX -> FORM -> CLOSED

    There is no write phase and no way to add a contract from outside
    except authorize_candidate(), which builds the per-candidate routes
    from validated integers itself.

    The host is the production SinAuto host or an explicit loopback
    address (sinauto_allowed_host's own rule, used by the isolated
    browser test). The workstation entry point takes no host at all and
    always passes the production one."""

    def __init__(self, host: str, search_contracts: Sequence[RouteContract]) -> None:
        self._host = sinauto_allowed_host(host)
        page, search = _split_search_contracts(search_contracts, self._host)
        self._steps = {
            ReadPhase.SEARCH_PAGE: _Step(page, "document", inert=True),
            ReadPhase.SEARCH: _Step(search, "xhr"),
        }
        self._phase = ReadPhase.SEARCH_PAGE
        self._violations: list[str] = []
        self.redirect_verified = False

    @property
    def phase(self) -> ReadPhase:
        return self._phase

    @property
    def search_page_route(self) -> str:
        return self._steps[ReadPhase.SEARCH_PAGE].contract.route

    @property
    def search_route(self) -> str:
        return self._steps[ReadPhase.SEARCH].contract.route

    @property
    def violations(self) -> tuple[str, ...]:
        return tuple(self._violations)

    @property
    def index_loaded(self) -> bool:
        """The verified index document has been admitted (step 5)."""
        step = self._steps.get(ReadPhase.INDEX)
        return self._phase is ReadPhase.INDEX and step is not None and step.used

    def record_violation(self, reason: str) -> None:
        self._violations.append(reason)

    def _advance(self, expected: ReadPhase, nxt: ReadPhase) -> None:
        if self._phase is not expected:
            self.close()
            raise NetworkPolicyViolation("read steps ran out of order")
        self._phase = nxt

    def begin_search(self) -> None:
        self._advance(ReadPhase.SEARCH_PAGE, ReadPhase.SEARCH)

    def authorize_candidate(self, candidate: SinAutoCandidate) -> tuple[str, str, str]:
        if not isinstance(candidate, SinAutoCandidate):
            raise TypeError("authorize_candidate() requires a SinAutoCandidate")
        open_contract, index_contract, form_contract = mission_read_contracts(
            self._host, candidate.id_sinistre, candidate.id_mission,
        )
        for contract in (open_contract, index_contract, form_contract):
            if is_permanently_blocked(contract.route):  # pragma: no cover - fixed templates
                raise NetworkPolicyViolation("a permanently blocked route was requested")
        self._advance(ReadPhase.SEARCH, ReadPhase.OPEN)
        self._steps[ReadPhase.OPEN] = _Step(open_contract, "document", redirect_to=index_contract.route)
        self._steps[ReadPhase.INDEX] = _Step(index_contract, "document")
        self._steps[ReadPhase.FORM] = _Step(form_contract, "xhr")
        return open_contract.route, index_contract.route, form_contract.route

    def begin_index(self) -> None:
        if not self.redirect_verified:
            self.close()
            raise UnexpectedRedirect("the mission open redirect was not verified")
        self._advance(ReadPhase.OPEN, ReadPhase.INDEX)

    def begin_form(self) -> None:
        self._advance(ReadPhase.INDEX, ReadPhase.FORM)

    def close(self) -> None:
        self._phase = ReadPhase.CLOSED

    def decide(self, facts: RequestFacts) -> PolicyDecision:
        """Never raises. Anything unexpected is a deny."""
        try:
            return self._decide(facts)
        except Exception:
            self._violations.append("POLICY_ERROR")
            return PolicyDecision(False)

    def _decide(self, facts: RequestFacts) -> PolicyDecision:
        canonical = canonicalize_request(
            raw_url=facts.url, raw_method=facts.method,
            raw_content_type=facts.content_type, raw_body=facts.post_data,
        )
        step = self._steps.get(self._phase)
        if (
            step is not None
            and not step.used
            and evaluate_request(canonical, (step.contract,), self._host) is Decision.ALLOW
            and self._shape_matches(step, facts)
        ):
            step.used = True
            return PolicyDecision(True, step.redirect_to, inert=step.inert)
        if facts.resource_type in STATIC_RESOURCE_TYPES and facts.method == "GET":
            return PolicyDecision(False)
        self._violations.append(f"UNEXPECTED_{facts.resource_type.upper() or 'REQUEST'}")
        return PolicyDecision(False)

    @staticmethod
    def _shape_matches(step: _Step, facts: RequestFacts) -> bool:
        if not facts.is_main_frame:
            return False
        if step.kind == "document":
            return facts.resource_type == "document" and facts.is_navigation
        return (
            facts.resource_type in _XHR_TYPES
            and not facts.is_navigation
            and facts.requested_with == "XMLHttpRequest"
        )


def _split_search_contracts(contracts: Sequence[RouteContract], host: str) -> tuple[RouteContract, RouteContract]:
    contracts = tuple(contracts)
    pages = [c for c in contracts if c.operation_type == "search_page"]
    searches = [c for c in contracts if c.operation_type == "search"]
    if len(contracts) != 2 or len(pages) != 1 or len(searches) != 1:
        raise ValueError("the reader takes exactly one search-page and one search contract")
    page, search = pages[0], searches[0]
    for contract in contracts:
        if contract.capability != "read" or contract.host != host:
            raise ValueError("search contracts must be read contracts for the pinned host")
    if page.method != "GET" or search.method != "POST":
        raise ValueError("unexpected search contract methods")
    if search.body_fields != frozenset(MISSION_SEARCH_BODY_FIELDS):
        raise ValueError("the search contract must name the captured four-field body")
    return page, search


# --------------------------------------------------------------------- #
# Playwright adapter
# --------------------------------------------------------------------- #

_DENY = "blockedbyclient"

# What the browser is given for the mission-open navigation once its 302 is
# verified: an inert placeholder, so the redirect itself is never followed.
OPEN_LANDING_HTML = '<!doctype html><meta charset="utf-8"><title>SinAuto</title>'

# What the browser is given for the search landing page: the real page is
# fetched (the portal sees the visit and sets its cookies through the
# context) but never rendered, so its scripts, images and background
# requests (mission lists, notifications, GED) never run. The page exists
# only as the same-origin document the exact four-field search is sent from.
INERT_SEARCH_HTML = '<!doctype html><meta charset="utf-8"><title>SinAuto</title>'


def _header(headers: object, name: str) -> Optional[str]:
    if not isinstance(headers, dict):
        return None
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == name:
            return value
    return None


def _facts_of(request, main_frame=None) -> RequestFacts:
    """`main_frame`, when given, is the one page's main frame: a request
    from any other frame -- a popup's included -- is never main-frame."""
    headers = request.headers
    frame = request.frame
    if main_frame is not None:
        is_main = frame is not None and frame is main_frame
    else:
        is_main = frame is not None and frame.parent_frame is None
    return RequestFacts(
        url=request.url,
        method=request.method,
        resource_type=request.resource_type or "",
        is_navigation=bool(request.is_navigation_request()),
        is_main_frame=is_main,
        content_type=_header(headers, "content-type"),
        post_data=request.post_data,
        requested_with=_header(headers, "x-requested-with"),
    )


async def _abort(route) -> None:
    try:
        await route.abort(_DENY)
    except Exception:
        pass


def make_route_handler(policy, origin: str, *, main_frame=None):
    """The guard shared by the DRY_RUN reader and the supervised canary.

    `policy` needs decide(facts) -> PolicyDecision, record_violation(reason)
    and a settable redirect_verified; note_status(token, status) is
    optional. `main_frame` is a callable returning the one page's main
    frame (None: any top-level frame counts as main)."""
    note_status = getattr(policy, "note_status", None)
    note_body = getattr(policy, "note_body", None)

    async def handler(route: "Route") -> None:
        try:
            facts = _facts_of(route.request, main_frame() if main_frame is not None else None)
        except Exception:
            policy.record_violation("UNREADABLE_REQUEST")
            await _abort(route)
            return
        decision = policy.decide(facts)
        if not decision.allow:
            await _abort(route)
            return
        try:
            # Never route.continue_(): the browser would follow any redirect
            # on its own, and no handler would see the hop.
            response = await route.fetch(max_redirects=0)
            status = response.status
            if note_status is not None:
                note_status(decision.token, status)
            if decision.redirect_to is not None:
                location = _header(response.headers, "location")
                if status == 302 and location and urljoin(facts.url, location) == origin + decision.redirect_to:
                    policy.redirect_verified = True
                    await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=OPEN_LANDING_HTML)
                    return
                policy.record_violation("UNEXPECTED_REDIRECT")
                await _abort(route)
                return
            if 300 <= status < 400:
                policy.record_violation("UNEXPECTED_REDIRECT")
                await _abort(route)
                return
            if decision.inert:
                # Same status (a refused visit still fails the step); never
                # the page itself.
                await route.fulfill(status=status, content_type="text/html; charset=utf-8", body=INERT_SEARCH_HTML)
                return
            if decision.capture_body and note_body is not None:
                note_body(decision.token, await response.text())
            await route.fulfill(response=response)
        except Exception:
            policy.record_violation("ROUTE_ERROR")
            await _abort(route)

    return handler


async def _deny_websocket(ws_route: "WebSocketRoute") -> None:
    try:
        await ws_route.close()
    except Exception:
        pass


# Both scripts take only serialized arguments; nothing is interpolated.
SEARCH_JS = """async ([url, fields]) => {
    const body = new URLSearchParams();
    for (const [name, value] of fields) body.append(name, value);
    const r = await fetch(url, {
        method: 'POST',
        credentials: 'same-origin',
        redirect: 'follow',
        headers: {
            'X-Requested-With': 'XMLHttpRequest',
            'Accept': 'application/json, text/javascript, */*; q=0.01',
            'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8'
        },
        body: body.toString()
    });
    return {status: r.status, redirected: r.redirected, url: r.url, text: await r.text()};
}"""

FORM_JS = """async ([url, fields]) => {
    const r = await fetch(url, {
        method: 'POST',
        credentials: 'same-origin',
        redirect: 'follow',
        headers: {'X-Requested-With': 'XMLHttpRequest', 'Accept': 'text/html, */*; q=0.01'}
    });
    const text = await r.text();
    const doc = new DOMParser().parseFromString(text, 'text/html');
    const counts = {}, values = {};
    for (const [name, selector] of fields) {
        const found = doc.querySelectorAll(selector);
        counts[name] = found.length;
        if (found.length !== 1) { values[name] = null; continue; }
        const el = found[0];
        const tag = el.tagName.toLowerCase();
        values[name] = (tag === 'input' || tag === 'select' || tag === 'textarea') ? el.value : el.textContent;
    }
    return {status: r.status, redirected: r.redirected, url: r.url, counts, values};
}"""


def _require_plain_200(result: object, expected_url: str) -> dict:
    if not isinstance(result, dict):
        raise UnexpectedResponse("the portal answer could not be read")
    if result.get("redirected") is not False or result.get("url") != expected_url:
        raise UnexpectedRedirect("a read request was redirected")
    if result.get("status") != 200:
        raise UnexpectedResponse("the portal did not answer 200")
    return result


def _require_no_redirect(response, expected_url: str) -> None:
    """Defence in depth: the guard already refuses every unexpected 3xx
    before a hop is made, so a document here is always the one asked for."""
    if response is None or response.status != 200 or response.url != expected_url:
        raise UnexpectedRedirect("a page did not load directly")
    if response.request.redirected_from is not None:
        raise UnexpectedRedirect("a page was redirected")


async def read_mission_identity(
    browser,
    *,
    storage_state: dict,
    expected: ExpectedIdentity,
    search_contracts: Sequence[RouteContract],
    host: str,
) -> None:
    """Returns normally only when the opened mission is the dossier's.
    Raises IdentityNotConfirmed or a SinAutoReadFailed subclass otherwise.
    The context is closed on every exit path, cancellation included."""
    if not isinstance(expected, ExpectedIdentity):
        raise TypeError("read_mission_identity() requires a portal ExpectedIdentity")
    require_complete_identity(expected)
    policy = SinAutoMissionReadPolicy(host, search_contracts)
    origin = portal_origin(host)
    context = await browser.new_context(
        **hardened_context_options({"storage_state": storage_state, "accept_downloads": False})
    )
    try:
        await _read(context, policy, origin, expected)
    except (IdentityNotConfirmed, SinAutoReadFailed):
        raise
    except Exception:
        # A step the guard itself refused surfaces in the page as a
        # generic browser error; report what the guard saw instead.
        if "UNEXPECTED_REDIRECT" in policy.violations:
            raise UnexpectedRedirect("the mission open did not redirect exactly to the index") from None
        if policy.violations:
            raise NetworkPolicyViolation("an unexpected request was blocked during the read") from None
        raise
    finally:
        policy.close()
        try:
            await context.close()
        except Exception:
            pass


@dataclass(frozen=True)
class OpenedMission:
    candidate: SinAutoCandidate
    form_route: str


async def open_verified_mission(page, policy, origin: str, expected: ExpectedIdentity) -> OpenedMission:
    """Steps 1-5, shared by the DRY_RUN reader and the supervised canary:
    the search page, the four-field search, exactly one fully matching
    candidate, the verified two-ID open and the index page. `policy` is a
    SinAutoMissionReadPolicy or a policy exposing the same lookup steps.
    Raises IdentityNotConfirmed or a SinAutoReadFailed subclass; nothing
    is ever written."""
    search_page_url = origin + policy.search_page_route
    _require_no_redirect(await page.goto(search_page_url), search_page_url)

    policy.begin_search()
    search_url = origin + policy.search_route
    fields = [[name, plate_search_prefix(expected.registration) if name == "Matricule" else ""]
              for name in MISSION_SEARCH_BODY_FIELDS]
    result = _require_plain_200(await page.evaluate(SEARCH_JS, [search_url, fields]), search_url)
    candidate = select_candidate(parse_search_rows(result.get("text")), expected)

    open_route, index_route, form_route = policy.authorize_candidate(candidate)
    # The guard verifies the exact 302 and hands the browser a landing page
    # instead of the redirect, then the index is requested as its own step.
    _require_no_redirect(await page.goto(origin + open_route), origin + open_route)
    policy.begin_index()
    _require_no_redirect(await page.goto(origin + index_route), origin + index_route)
    return OpenedMission(candidate, form_route)


# The same four identity fields, read from the LIVE page once its own
# script has loaded the mission form (the supervised canary's view; the
# DRY_RUN reader parses the fragment inert instead).
LIVE_FORM_JS = """(fields) => {
    const counts = {}, values = {};
    for (const [name, selector] of fields) {
        const found = document.querySelectorAll(selector);
        counts[name] = found.length;
        if (found.length !== 1) { values[name] = null; continue; }
        const el = found[0];
        const tag = el.tagName.toLowerCase();
        values[name] = (tag === 'input' || tag === 'select' || tag === 'textarea') ? el.value : el.textContent;
    }
    return {counts, values};
}"""


async def read_live_form(page) -> object:
    return await page.evaluate(LIVE_FORM_JS, [[k, v] for k, v in FORM_FIELDS.items()])


# --------------------------------------------------------------------- #
# Saved repair rows (listeRapportDefDet)
# --------------------------------------------------------------------- #

SAVED_ROWS_JS = """async ([url, idMission]) => {
    const body = new URLSearchParams();
    body.append('IdMission', idMission);
    const r = await fetch(url, {
        method: 'POST',
        credentials: 'same-origin',
        redirect: 'follow',
        headers: {
            'X-Requested-With': 'XMLHttpRequest',
            'Accept': 'application/json, text/javascript, */*; q=0.01',
            'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8'
        },
        body: body.toString()
    });
    return {status: r.status, redirected: r.redirected, url: r.url, text: await r.text()};
}"""

_API_AMOUNT = re.compile(r"^\d{1,12}(\.\d{1,4})?$")
_RUBRIQUE_ID = re.compile(r"^[1-9][0-9]{0,2}$")


class MalformedSavedRows(SinAutoReadFailed):
    pass


def parse_api_amount(value: object) -> Optional[Decimal]:
    """An amount as listeRapportDefDet sends it: a plain non-negative
    decimal string with at most four decimals ("1500.0000"; the captured
    ".0000" reads as zero) or a non-negative int. Floats, signs,
    separators and blanks are None -- never a guess."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return Decimal(value) if value >= 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.startswith("."):
        text = "0" + text  # the capture shows ".0000" for zero
    if not _API_AMOUNT.match(text):
        return None
    try:
        return Decimal(text)
    except InvalidOperation:  # pragma: no cover - regex already bounds it
        return None


@dataclass(frozen=True)
class SavedRow:
    row_id: str
    rubrique: str
    ht: Decimal
    taxe: Decimal
    ttc: Decimal
    vetuste: Decimal


def _rubrique_of(value: object) -> Optional[str]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        value = str(value)
    if isinstance(value, str) and _RUBRIQUE_ID.match(value.strip()):
        return value.strip()
    return None


def parse_saved_rows(text: object) -> tuple[SavedRow, ...]:
    """Every row must carry its own row id, an IdRubrique and readable
    MontantHT, Taxe, MontantTTC and MontantVetuste. One unreadable row
    makes the whole answer unreadable: reconciliation never skips."""
    if not isinstance(text, str) or len(text) > _MAX_RESPONSE_CHARS:
        raise MalformedSavedRows("saved rows answer is not a bounded text body")
    try:
        payload = json.loads(text)
    except ValueError:
        raise MalformedSavedRows("saved rows answer is not JSON") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("aaData"), list):
        raise MalformedSavedRows("saved rows answer has no aaData array")
    rows = []
    for raw in payload["aaData"]:
        if not isinstance(raw, dict):
            raise MalformedSavedRows("a saved row is not an object")
        row_id = raw.get("IdRapportDefDet")
        if isinstance(row_id, int) and not isinstance(row_id, bool):
            row_id = str(row_id)
        rubrique = _rubrique_of(raw.get("IdRubrique"))
        ht, taxe, ttc, vetuste = (
            parse_api_amount(raw.get(k)) for k in ("MontantHT", "Taxe", "MontantTTC", "MontantVetuste")
        )
        if (
            not isinstance(row_id, str) or not row_id.strip() or rubrique is None
            or ht is None or taxe is None or ttc is None or vetuste is None
        ):
            raise MalformedSavedRows("a saved row is incomplete")
        rows.append(SavedRow(row_id.strip(), rubrique, ht, taxe, ttc, vetuste))
    return tuple(rows)


async def fetch_saved_rows(page, origin: str, id_mission: int) -> tuple[SavedRow, ...]:
    """The mission's saved rows, read through the same exact read the page
    uses. Redirects and non-200 answers fail the read."""
    url = origin + SAVED_ROWS_ROUTE
    result = _require_plain_200(await page.evaluate(SAVED_ROWS_JS, [url, str(int(id_mission))]), url)
    return parse_saved_rows(result.get("text"))


async def _read(context, policy: SinAutoMissionReadPolicy, origin: str, expected: ExpectedIdentity) -> None:
    await context.route("**/*", make_route_handler(policy, origin))
    await context.route_web_socket("**/*", _deny_websocket)
    page = await context.new_page()
    context.on("page", lambda _popup: policy.record_violation("POPUP"))

    opened = await open_verified_mission(page, policy, origin, expected)
    candidate, form_route = opened.candidate, opened.form_route

    policy.begin_form()
    form_url = origin + form_route
    form = _require_plain_200(
        await page.evaluate(FORM_JS, [form_url, [[k, v] for k, v in FORM_FIELDS.items()]]), form_url,
    )
    policy.close()
    if policy.violations:
        raise NetworkPolicyViolation("an unexpected request was blocked during the read")
    verify_form(form, candidate, expected)
