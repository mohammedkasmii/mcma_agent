"""
mcma.portal.canary_network -- the network policy for the supervised Mode
Normal golden canary ONLY (docs/implementation/execution/
MODE_NORMAL_GOLDEN_CANARY.md).

Why a separate policy exists at all. Every agent-driven context elsewhere
is exact-contract default-deny (mcma.portal.contracts.evaluate_request).
The real SinAuto mission page cannot work under that alone: it loads its
own jQuery/Select2/DataTables/calculation scripts, and the golden row save
(the 7th-column checkmark, 9a2c57c) fires an AJAX request whose path,
method and body were never captured (LIVE_WRITE_EVIDENCE_MATRIX.md:
UNCONFIRMED_NETWORK_DETAIL). The owner explicitly authorized this bounded
policy for the canary alone; it is never installed by the generic writer,
DRY_RUN, login, PEC or notification paths, which keep their own guards
unchanged.

The mission lookup is the DRY_RUN reader's, not a copy of it: while the
canary is looking the mission up, every document and XHR is decided by an
embedded mcma.portal.sinauto_mission_read.SinAutoMissionReadPolicy (the
four-field search, one candidate, the two-ID open and its exact 302, the
index), and the guard is that module's route handler, which fetches every
admitted request itself with max_redirects=0. No redirect hop is ever
followed by the browser: a 3xx anywhere is refused before the hop, except
the one captured mission-open 302, which is verified and never followed.

The policy, phase by phase (anything not listed is DENIED and recorded as
a VIOLATION, which the canary turns into WRITE_ABORTED or, before any
mutation, IDENTITY_FAILED):

  ALWAYS       the pinned host only (https on the production host; the
               isolated browser test's loopback host over http); final
               endpoints and charge-split paths denied at every moment; no
               websocket, no sub-frame request, no popup, no other host.
  SEARCH       the lookup steps above, each exact and single-use, plus
               same-host static GETs (script/stylesheet/image/font). The
               search landing page is fetched but rendered inert, so its
               own scripts and background requests never run; the
               verified index document is the real page, with its scripts.
               Once it is admitted, also the mission page's own reads
               (below).
               While that index initializes (index admitted, mission not
               yet entered), the three known background requests of
               INDEX_INIT_BACKGROUND are denied and recorded but NOT fatal.
               They are blocked (never sent) in every phase, and fatal in
               every other phase or shape.
  MISSION      the mission page's own reads for the ONE authorized
               candidate -- the empty-body getMission form load and
               listeRapportDefDet with IdMission equal to that candidate --
               plus same-host static GETs. No other XHR/fetch.
  ROW_WINDOW   MISSION, plus same-host XHR/fetch from the top-level page,
               GET/POST only, non-navigation, non-multipart, at most
               ROW_WINDOW_MAX_REQUESTS requests and ROW_WINDOW_MAX_SECONDS
               long. Opened for one planned row immediately before its
               golden checkmark click; closed right after exact read-back.
  REVIEW       after READY_FOR_HUMAN_REVIEW: same-host static GETs only.
  ABORTED      deny everything.

Native calculation never gets a window: it runs in MISSION, so any
request it would emit is denied and becomes a violation.

Evidence. Every decision is recorded as SAFE METADATA only: phase, row
index, method, a normalized path (numeric/opaque segments replaced, query
dropped), resource type, decision, reason code, relative timing, response
status, and request body FIELD NAMES plus a hash of those names. Never a
value, cookie, header, credential, claimant datum or raw body.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Optional, Sequence
from urllib.parse import parse_qsl, urlsplit

from mcma.portal.canonical import canonicalize_request
from mcma.portal.capabilities import portal_origin
from mcma.portal.contracts import Decision, RouteContract, evaluate_request
from mcma.portal.final_endpoints import is_permanently_blocked
from mcma.portal.sinauto_contracts import (
    DEFAULT_SINAUTO_HOST,
    mission_saved_rows_contract,
    sinauto_allowed_host,
)
from mcma.portal.sinauto_mission_read import (
    PolicyDecision,
    RequestFacts,
    SinAutoCandidate,
    SinAutoMissionReadPolicy,
    make_route_handler,
)

ROW_WINDOW_MAX_REQUESTS = 6
ROW_WINDOW_MAX_SECONDS = 20.0
MAX_EVIDENCE_RECORDS = 500

STATIC_RESOURCE_TYPES = frozenset({"script", "stylesheet", "image", "font"})
WINDOW_RESOURCE_TYPES = frozenset({"xhr", "fetch"})
WINDOW_METHODS = frozenset({"GET", "POST"})

# The verified mission index page's own background requests while it
# initializes, seen live (2026-12-25) before its getMission form load. They
# are ALWAYS blocked -- never sent, in any phase. Only while that index is
# initializing (index admitted, mission not yet entered), and only as
# non-navigation XHR/fetch, is their denial recorded without being fatal.
# Anywhere else, in any other shape, they are violations like any other
# unexpected request.
INDEX_INIT_BACKGROUND = frozenset({
    ("POST", "/SinAuto_MCMA/expertise/gestionExpert/listeMissionExpert"),
    ("GET", "/SinAuto_MCMA/expertise/notification/ged"),
    ("GET", "/SinAuto_MCMA/expertise/notification/alerte"),
})
INDEX_INIT_BACKGROUND_DENIED = "INDEX_INIT_BACKGROUND_DENIED"
BLOCKED_BACKGROUND_REQUEST = "BLOCKED_BACKGROUND_REQUEST"

# Charge-split fields are the portal's to compute (BUSINESS_RULES.md B.3).
# Any request whose path names them is denied in every phase.
_CHARGE_SPLIT_PATH_MARKERS = ("chargemutuelle", "chargesocietaire", "montantcharge")


class CanaryPhase(Enum):
    SEARCH = "SEARCH"
    MISSION = "MISSION"
    ROW_WINDOW = "ROW_WINDOW"
    REVIEW = "REVIEW"
    ABORTED = "ABORTED"


class CanaryPolicyError(RuntimeError):
    """A phase transition the policy does not permit (programming error or
    an attempt to widen it out of order). Always fails closed."""


@dataclass
class EvidenceRecord:
    phase: str
    row_index: Optional[int]
    method: str
    path: str
    resource_type: str
    decision: str
    reason: str
    t_ms: int
    body_field_names: tuple = ()
    body_fields_hash: Optional[str] = None
    status: Optional[int] = None

    def as_dict(self) -> dict:
        return {
            "phase": self.phase, "row_index": self.row_index, "method": self.method,
            "path": self.path, "resource_type": self.resource_type, "decision": self.decision,
            "reason": self.reason, "t_ms": self.t_ms, "body_field_names": list(self.body_field_names),
            "body_fields_hash": self.body_fields_hash, "status": self.status,
        }


# --------------------------------------------------------------------- #
# Safe-metadata helpers
# --------------------------------------------------------------------- #

_SAFE_SEGMENT = re.compile(r"^[A-Za-z_-]{1,64}$")
_SAFE_FIELD_NAME = re.compile(r"^[A-Za-z0-9_.\[\]-]{1,64}$")
_METHOD_RE = re.compile(r"^[A-Z]{1,10}$")

# Dynamic route values are not necessarily numeric.  In particular, a
# portal may use an opaque alphabetic mission/reference value after one of
# these route labels.  The evidence must retain the route *shape*, never
# that value.
_IDENTIFIER_PATH_MARKERS = frozenset({
    "id", "idsinistre", "idmission", "iddossier", "mission", "missions",
    "dossier", "dossiers", "matricule", "immatriculation", "reference",
    "ref", "numero", "number",
})


def normalize_evidence_path(path: str) -> str:
    """Retains route words while replacing a numeric/opaque segment, or a
    value immediately following an identifier route marker, with ``{v}``.

    The second rule matters for values such as ``idSinistre/ABCD``: an
    identifier need not contain a digit to be sensitive.
    """
    segments = [s for s in (path or "").split("/") if s]
    normalized: list[str] = []
    previous_was_identifier_marker = False
    for segment in segments:
        if previous_was_identifier_marker or not _SAFE_SEGMENT.match(segment):
            normalized.append("{v}")
        else:
            normalized.append(segment)
        previous_was_identifier_marker = segment.lower() in _IDENTIFIER_PATH_MARKERS
    return "/" + "/".join(normalized)


def body_field_names(content_type: Optional[str], body: Optional[str]) -> tuple:
    """Top-level field NAMES only, never values. Unparseable or unsafe names
    are dropped (counted as `{unsafe}` once)."""
    if not body:
        return ()
    ctype = (content_type or "").split(";")[0].strip().lower()
    names: list = []
    try:
        if ctype == "application/json":
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                names = [str(k) for k in parsed.keys()]
        elif ctype in ("application/x-www-form-urlencoded", ""):
            names = [k for k, _ in parse_qsl(body, keep_blank_values=True)]
    except Exception:
        return ("{unparsed}",)
    safe = sorted({n for n in names if _SAFE_FIELD_NAME.match(n)})
    if len(safe) != len(set(names)):
        safe.append("{unsafe}")
    return tuple(safe[:50])


def _names_hash(names: tuple) -> Optional[str]:
    if not names:
        return None
    return hashlib.sha256("\n".join(names).encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------- #
# The policy
# --------------------------------------------------------------------- #


class ModeNormalCanaryNetworkPolicy:
    """Phased decision engine. Transitions only ever move forward:
    SEARCH -> MISSION -> (ROW_WINDOW <-> MISSION)* -> REVIEW, and any phase
    -> ABORTED (terminal). While in SEARCH it is also the lookup policy the
    shared open_verified_mission() drives: search_page_route, search_route,
    begin_search(), authorize_candidate(), begin_index() and
    redirect_verified are the embedded DRY_RUN policy's own."""

    def __init__(
        self,
        search_contracts: Sequence[RouteContract],
        *,
        host: str = DEFAULT_SINAUTO_HOST,
        clock: Callable[[], float] = time.monotonic,
        max_window_requests: int = ROW_WINDOW_MAX_REQUESTS,
        max_window_seconds: float = ROW_WINDOW_MAX_SECONDS,
    ) -> None:
        try:
            host = sinauto_allowed_host(host)
            self._lookup = SinAutoMissionReadPolicy(host, search_contracts)
        except ValueError as exc:
            raise CanaryPolicyError(f"the canary policy refuses this host or these contracts: {exc}") from None
        origin = urlsplit(portal_origin(host))
        self._host = host
        self._scheme = origin.scheme
        self._hostname = (origin.hostname or "").lower()
        self._port = origin.port
        self._candidate: Optional[SinAutoCandidate] = None
        self._form_route: Optional[str] = None
        self._saved_rows_contract = mission_saved_rows_contract(host)
        self._phase = CanaryPhase.SEARCH
        self._clock = clock
        self._t0 = clock()
        self._max_window_requests = max_window_requests
        self._max_window_seconds = max_window_seconds
        self._window_row: Optional[int] = None
        self._window_opened_at = 0.0
        self._window_count = 0
        self._violations: list = []
        self._evidence: list = []
        self._last_record: Optional[EvidenceRecord] = None
        self._form_read_completed = False

    # -- state -----------------------------------------------------------

    @property
    def phase(self) -> CanaryPhase:
        return self._phase

    @property
    def host(self) -> str:
        return self._host

    @property
    def violations(self) -> tuple:
        return tuple(self._violations)

    @property
    def last_record(self) -> Optional[EvidenceRecord]:
        return self._last_record

    @property
    def has_violation(self) -> bool:
        return bool(self._violations)

    @property
    def form_read_completed(self) -> bool:
        """The mission page's own getMission load was admitted and the
        portal answered it 200."""
        return self._form_read_completed

    @property
    def candidate(self) -> Optional[SinAutoCandidate]:
        return self._candidate

    def evidence(self) -> tuple:
        return tuple(r.as_dict() for r in self._evidence)

    def record_violation(self, reason: str) -> None:
        """Out-of-band violations (popup, websocket, refused redirect,
        route error)."""
        self._violations.append(reason)
        self._append(EvidenceRecord(
            phase=self._phase.value, row_index=self._window_row, method="-", path="-",
            resource_type="-", decision="VIOLATION", reason=reason, t_ms=self._elapsed_ms(),
        ))

    # -- the shared lookup (SEARCH only) ----------------------------------

    def _require_search(self) -> None:
        if self._phase is not CanaryPhase.SEARCH:
            raise CanaryPolicyError("the mission lookup runs in SEARCH only")

    @property
    def search_page_route(self) -> str:
        return self._lookup.search_page_route

    @property
    def search_route(self) -> str:
        return self._lookup.search_route

    @property
    def redirect_verified(self) -> bool:
        return self._lookup.redirect_verified

    @redirect_verified.setter
    def redirect_verified(self, value: bool) -> None:
        # Set by the shared route handler only when the captured 302 was
        # exactly the one the embedded lookup expected.
        self._lookup.redirect_verified = bool(value)

    def begin_search(self) -> None:
        self._require_search()
        self._lookup.begin_search()

    def authorize_candidate(self, candidate: SinAutoCandidate) -> tuple:
        self._require_search()
        routes = self._lookup.authorize_candidate(candidate)
        self._candidate = candidate
        self._form_route = routes[2]
        return routes

    def begin_index(self) -> None:
        self._require_search()
        self._lookup.begin_index()

    def enter_mission(self) -> None:
        """After the index page loaded and the live form confirmed the
        identity. The lookup is closed for good."""
        if (
            self._phase is not CanaryPhase.SEARCH or self.has_violation
            or not self._lookup.index_loaded or self._candidate is None
        ):
            raise CanaryPolicyError("MISSION may be entered only from a clean, completed lookup")
        self._lookup.close()
        self._phase = CanaryPhase.MISSION

    # -- transitions -----------------------------------------------------

    def open_row_window(self, row_index: int) -> None:
        if self._phase is not CanaryPhase.MISSION:
            raise CanaryPolicyError("a row window may open only from MISSION")
        if self.has_violation:
            raise CanaryPolicyError("a row window may not open after a violation")
        self._phase = CanaryPhase.ROW_WINDOW
        self._window_row = row_index
        self._window_opened_at = self._clock()
        self._window_count = 0

    def close_row_window(self) -> None:
        if self._phase is CanaryPhase.ROW_WINDOW:
            self._phase = CanaryPhase.MISSION
        self._window_row = None

    def enter_review(self) -> None:
        if self._phase is not CanaryPhase.MISSION or self.has_violation:
            raise CanaryPolicyError("review may be entered only from a clean MISSION phase")
        self._phase = CanaryPhase.REVIEW

    def abort(self) -> None:
        self._phase = CanaryPhase.ABORTED
        self._window_row = None
        self._lookup.close()

    # -- the decision ----------------------------------------------------

    def decide(self, facts: RequestFacts) -> PolicyDecision:
        """Never raises. Every denial is recorded; every denial outside
        REVIEW/ABORTED is also a violation."""
        try:
            allowed, reason, path, lookup = self._evaluate(facts)
        except Exception:
            allowed, reason, path, lookup = False, "POLICY_ERROR", "", None
        names = body_field_names(facts.content_type, facts.post_data) if facts.post_data else ()
        method = facts.method.upper() if _METHOD_RE.match((facts.method or "").upper()) else "{v}"
        resource_type = facts.resource_type if _SAFE_SEGMENT.match(facts.resource_type or "") else "{v}"
        record = EvidenceRecord(
            phase=self._phase.value, row_index=self._window_row, method=method,
            path=normalize_evidence_path(path), resource_type=resource_type,
            decision="ALLOW" if allowed else "DENY", reason=reason, t_ms=self._elapsed_ms(),
            body_field_names=names, body_fields_hash=_names_hash(names),
        )
        self._append(record)
        if (
            not allowed and self._phase not in (CanaryPhase.REVIEW, CanaryPhase.ABORTED)
            and reason != INDEX_INIT_BACKGROUND_DENIED
        ):
            self._violations.append(reason)
        self._last_record = record
        if not (allowed and isinstance(lookup, PolicyDecision)):
            lookup = PolicyDecision(False)
        return PolicyDecision(allowed, lookup.redirect_to, record, inert=lookup.inert)

    def _evaluate(self, facts: RequestFacts) -> tuple:
        """(allowed, reason, path, lookup decision or None). Only a lookup
        step carries a redirect to verify or an inert search page."""
        try:
            parsed = urlsplit(facts.url)
            port = parsed.port
        except ValueError:
            return False, "UNPARSEABLE_URL", "", None
        raw_path = parsed.path or "/"
        if parsed.scheme != self._scheme:
            return False, "SCHEME", raw_path, None
        if parsed.username is not None or parsed.password is not None:
            return False, "USERINFO", raw_path, None
        default_port = 443 if self._scheme == "https" else 80
        if (
            (parsed.hostname or "").lower() != self._hostname
            or (port or default_port) != (self._port or default_port)
        ):
            return False, "CROSS_ORIGIN", raw_path, None
        # Path-only canonicalization (query and body are judged separately
        # below), so the blocklist sees the same canonical path the rest of
        # the portal layer does.
        canonical = canonicalize_request(
            raw_url=f"{self._scheme}://{self._host}{raw_path}", raw_method="GET",
            raw_content_type=None, raw_body=None,
        )
        if canonical is None:
            return False, "UNCANONICAL_PATH", raw_path, None
        path = canonical.path
        if is_permanently_blocked(path):
            return False, "FINAL_ENDPOINT", path, None
        if any(marker in path.lower() for marker in _CHARGE_SPLIT_PATH_MARKERS):
            return False, "CHARGE_SPLIT", path, None
        if self._phase is CanaryPhase.ABORTED:
            return False, "ABORTED", path, None
        if not facts.is_main_frame:
            return False, "SUB_FRAME", path, None
        method = (facts.method or "").upper()

        # The index page's known background requests: never sent.
        if (method, path) in INDEX_INIT_BACKGROUND:
            if (
                self._phase is CanaryPhase.SEARCH and self._lookup.index_loaded
                and not facts.is_navigation and facts.resource_type in WINDOW_RESOURCE_TYPES
            ):
                return False, INDEX_INIT_BACKGROUND_DENIED, path, None
            return False, BLOCKED_BACKGROUND_REQUEST, path, None

        # Same-host static resources: allowed in every live phase.
        if (
            method == "GET" and facts.resource_type in STATIC_RESOURCE_TYPES
            and not facts.is_navigation and not facts.post_data
        ):
            return True, "STATIC", path, None
        if self._phase is CanaryPhase.REVIEW:
            return False, "REVIEW_ONLY_STATIC", path, None

        mission_page_live = self._phase in (CanaryPhase.MISSION, CanaryPhase.ROW_WINDOW) or (
            self._phase is CanaryPhase.SEARCH and self._lookup.index_loaded
        )
        if mission_page_live:
            reason = self._mission_read(facts, method)
            if reason is not None:
                return True, reason, path, None

        if self._phase is CanaryPhase.SEARCH:
            decision = self._lookup.decide(facts)
            if decision.allow:
                return True, "LOOKUP_STEP", path, decision
            if facts.is_navigation or facts.resource_type == "document":
                return False, "UNEXPECTED_NAVIGATION", path, None
            return False, "UNEXPECTED_REQUEST", path, None

        if self._phase is CanaryPhase.ROW_WINDOW:
            allowed, reason = self._evaluate_window(facts, method)
            return allowed, reason, path, None
        if facts.is_navigation or facts.resource_type == "document":
            return False, "UNEXPECTED_NAVIGATION", path, None
        if facts.resource_type in WINDOW_RESOURCE_TYPES:
            return False, "XHR_OUTSIDE_WINDOW", path, None
        return False, "UNEXPECTED_REQUEST", path, None

    def _mission_read(self, facts: RequestFacts, method: str) -> Optional[str]:
        """The mission page's own reads for the one authorized candidate.
        Either may run several times (the page reloads its table after
        every save); neither is a write."""
        if (
            self._candidate is None or facts.is_navigation
            or facts.resource_type not in WINDOW_RESOURCE_TYPES or method != "POST"
        ):
            return None
        try:
            parsed = urlsplit(facts.url)
        except ValueError:
            return None
        if parsed.query:
            return None
        ctype = (facts.content_type or "").split(";")[0].strip().lower()
        # getMission: the captured empty-body form load. A page that labels
        # its empty POST as a form is still sending nothing.
        if (
            parsed.path == self._form_route and not facts.post_data
            and ctype in ("", "application/x-www-form-urlencoded")
            and facts.requested_with == "XMLHttpRequest"
        ):
            return "MISSION_FORM_READ"
        # listeRapportDefDet: exactly IdMission, equal to this candidate's.
        canonical = canonicalize_request(
            raw_url=facts.url, raw_method=method, raw_content_type=facts.content_type,
            raw_body=facts.post_data,
        )
        if canonical is None or evaluate_request(canonical, (self._saved_rows_contract,), self._host) is not Decision.ALLOW:
            return None
        try:
            fields = parse_qsl(facts.post_data or "", keep_blank_values=True, strict_parsing=True)
        except ValueError:
            return None
        if fields != [("IdMission", str(self._candidate.id_mission))]:
            return None
        return "MISSION_SAVED_ROWS_READ"

    def _evaluate_window(self, facts: RequestFacts, method: str) -> tuple:
        if facts.is_navigation or facts.resource_type == "document":
            return False, "UNEXPECTED_NAVIGATION"
        if facts.resource_type not in WINDOW_RESOURCE_TYPES:
            return False, "WINDOW_NON_XHR"
        if method not in WINDOW_METHODS:
            return False, "WINDOW_METHOD"
        ctype = (facts.content_type or "").split(";")[0].strip().lower()
        if ctype.startswith("multipart/"):
            return False, "WINDOW_UPLOAD"
        if self._clock() - self._window_opened_at > self._max_window_seconds:
            return False, "WINDOW_EXPIRED"
        if self._window_count >= self._max_window_requests:
            return False, "WINDOW_CAP"
        self._window_count += 1
        return True, "ROW_WINDOW"

    # -- evidence bookkeeping ---------------------------------------------

    def _elapsed_ms(self) -> int:
        return int((self._clock() - self._t0) * 1000)

    def _append(self, record: EvidenceRecord) -> None:
        if len(self._evidence) < MAX_EVIDENCE_RECORDS:
            self._evidence.append(record)

    def note_status(self, record: object, status: object) -> None:
        if isinstance(record, EvidenceRecord) and isinstance(status, int) and not isinstance(status, bool):
            record.status = status
            if record.reason == "MISSION_FORM_READ" and record.decision == "ALLOW" and status == 200:
                self._form_read_completed = True


# --------------------------------------------------------------------- #
# Playwright adapter (structural; no playwright import at module load)
# --------------------------------------------------------------------- #


async def install_canary_guard(context, policy: ModeNormalCanaryNetworkPolicy, main_page) -> None:
    """Installs the shared route handler (mcma.portal.sinauto_mission_read:
    every admitted request fetched by the guard with max_redirects=0, never
    continued), websocket denial and popup refusal on `context`. Must run
    BEFORE the first navigation. On any installation failure the context
    is closed."""

    async def deny_websocket(ws_route) -> None:
        policy.record_violation("WEBSOCKET")
        try:
            await ws_route.close()
        except Exception:
            pass

    def on_page(page) -> None:
        if page is main_page:
            return
        policy.record_violation("POPUP")
        try:
            # Fire-and-forget close of an unexpected popup/tab.
            asyncio.ensure_future(page.close())
        except Exception:
            pass

    try:
        handler = make_route_handler(policy, portal_origin(policy.host), main_frame=lambda: main_page.main_frame)
        await context.route("**/*", handler)
        await context.route_web_socket("**/*", deny_websocket)
        context.on("page", on_page)
    except Exception:
        try:
            await context.close()
        except Exception:
            pass
        raise
