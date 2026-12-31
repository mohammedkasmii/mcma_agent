"""
mcma.portal.canary_network -- the network policy for the supervised Mode
Normal golden canary ONLY (docs/implementation/execution/
MODE_NORMAL_GOLDEN_CANARY.md).

Why a separate policy exists at all. Every agent-driven context elsewhere
is exact-contract default-deny (mcma.portal.contracts.evaluate_request).
The real SinAuto mission page cannot work under that alone: it loads its
own jQuery/Select2/DataTables/calculation scripts and fires its own row
requests. Those row requests were captured live (2026-12-28,
mcma.portal.mode_normal_row_contracts): the rubrique dropdown read, then
createRapportDefDet, then the table reload. The canary admits exactly
those, each bound to the verified mission and the one planned row. The
owner explicitly authorized this policy for the canary alone; it is never
installed by the generic writer, DRY_RUN, login, PEC or notification
paths, which keep their own guards unchanged.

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
               endpoints, any path naming a final action (enregistrer,
               valider, soumettre, cloturer, a ged segment) and charge-split
               paths denied at every moment; no websocket, no sub-frame
               request, no popup, no other host.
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
               From the index on (and in every later phase), the browser's
               own favicon fetch of the mission page -- exactly
               GET /SinAuto_MCMA/public/images/logo-mcma.ico, resource type
               "other", no query, no body, seen live 2026-12-28 -- is denied
               (never sent) and recorded, but NOT fatal. Only a visible
               (headed) browser sends it.
  MISSION      the mission page's own reads for the ONE authorized
               candidate -- the empty-body getMission form load and
               listeRapportDefDet with IdMission equal to that candidate --
               plus same-host static GETs. Once the adapter has ARMED a
               row (just before its Ajouter click), also ONE captured
               rubrique dropdown read. No other XHR/fetch.
  ROW_WINDOW   MISSION, plus exactly ONE createRapportDefDet for the
               planned row the window was opened for: the captured
               eleven-field urlencoded body, X-Requested-With, an empty
               IdRapportDefDet, IdMission equal to the candidate, the
               planned IdRubrique with the portal's own label, MontantHT,
               Taxe and MontantTTC equal to the plan, no vetuste. Its
               response must say success and name the new row id, which
               the adapter then requires in the reloaded table. At most
               ROW_WINDOW_MAX_SECONDS long; any other request is denied.
               The agent never sends updateRapportDefDet or
               deleteRapportDefDet.
  REVIEW       after READY_FOR_HUMAN_REVIEW: same-host static GETs only.
  MANUAL       after the employee's "Prendre la main" in the runner
               (enter_manual, from a clean REVIEW only; one way). The
               agent no longer acts in the window. Admitted: same-host
               static GETs, the mission page's own reads for the
               candidate, and what the employee herself does in it:
                 - the rubrique dropdown read, as often as she opens it;
                 - her own rubriques (HUMAN_ROW_CREATE/UPDATE/DELETE), in
                   the captured shapes: a create with IdMission equal to
                   the candidate and an empty row id; an update with
                   IdMission equal to the candidate, and an update or a
                   delete only of a row id that this mission's last good
                   table reload (or her own create) named. Her rubriques
                   and amounts are SinAuto's to check, not the agent's;
                 - her own Enregistrer (HUMAN_SAVE: SinAuto's
                   EnregistrerMission() post of #formExpertMission,
                   urlencoded, X-Requested-With, only the captured form's
                   field names, IdMission__I and IdSinistre__I equal to
                   the candidate).
               Everything else -- Valider, Soumettre, Cloturer, GED, any
               other mission or row, the charge-split paths -- stays
               denied.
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
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Callable, Optional, Sequence
from urllib.parse import parse_qsl, urlsplit

from mcma.domain.normalize import normalize_text
from mcma.portal.canonical import canonicalize_request
from mcma.portal.capabilities import portal_origin
from mcma.portal.contracts import Decision, RouteContract, evaluate_request
from mcma.portal.final_endpoints import is_permanently_blocked
from mcma.portal.mode_normal_row_contracts import (
    ROW_CREATE_BODY_FIELDS,
    ROW_CREATE_SUCCESS_STATUT,
    ROW_DELETE_BODY_FIELDS,
    ROW_LABEL_KEYS,
    ROW_UPDATE_BODY_FIELDS,
    row_create_contract,
    row_delete_contract,
    row_update_contract,
    rubrique_list_contract,
)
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

# The mission page's favicon, fetched by the (headed) browser itself after
# the index loads and again later: GET, resource type "other", initiator
# "other" (live capture, 2026-12-28). Always blocked; its denial is recorded
# but not fatal once the verified index is loaded. Any other path, method or
# shape -- or the same request before the index -- stays fatal.
FAVICON_REQUEST = ("GET", "/SinAuto_MCMA/public/images/logo-mcma.ico")
FAVICON_DENIED = "FAVICON_DENIED"
_NON_FATAL_DENIALS = frozenset({INDEX_INIT_BACKGROUND_DENIED, FAVICON_DENIED})

# Charge-split fields are the portal's to compute (BUSINESS_RULES.md B.3).
# Any request whose path names them is denied in every phase.
_CHARGE_SPLIT_PATH_MARKERS = ("chargemutuelle", "chargesocietaire", "montantcharge")

# Final dossier actions stay manual. The permanent blocklist names the
# known endpoints; this also denies, in every phase, any path that merely
# NAMES a final action, so an endpoint nobody has captured yet (Soumettre)
# is denied by name as well as by default-deny.
_FINAL_ACTION_PATH_MARKERS = ("enregistrer", "valider", "soumettre", "soumission", "cloturer", "cloture")
_FINAL_ACTION_SEGMENTS = frozenset({"ged"})
FINAL_ACTION = "FINAL_ACTION"

# The employee's own Enregistrer, in MANUAL only. Read from the captured
# mission page (2026-12-28): EnregistrerMission() re-enables every input of
# #formExpertMission and $.post()s its serialize() to this path, then
# reloads getMission. Its request itself has not been captured yet.
HUMAN_SAVE_PATH = "/SinAuto_MCMA/expertise/gestionExpert/expertEnregistrerMission"
HUMAN_SAVE = "HUMAN_SAVE"
HUMAN_SAVE_MAX_BODY_CHARS = 16384
# The NAMED controls of the captured #formExpertMission -- the only names
# serialize() can send (the locked PartResponsabilite select has no name).
MISSION_FORM_FIELD_NAMES = frozenset({
    "ReferenceDossier__S", "IdSinistre__I", "IdMission__I", "DateRdvSoc__DA", "HeureRdv__S",
    "DateMECVeh__DA", "Kilometrage__I", "DateDevis__DA", "DateValDevis__DA", "Depasse20000__S",
    "AccordAdverse__S", "MotifDesaccord__S", "VehReforme__S", "NbreJourImmobilisation__I",
    "HeureFinTravaux__S", "TvaRecup__S", "RappCarence__S", "MontantReparation__M", "MontantTVA__M",
    "MontantVetuste__M", "MontantFranchise__M", "MontantRemise__M", "MontantChargeSocietaire__M",
    "MontantChargeMutuelle__M", "IsConfirmMTACM__S", "TypeReforme__S", "ValeurVenaleEstime__M",
    "Epaviste__S", "OffreEpave__M", "TelEpaviste__S", "ValeurVenale__M", "MontantEpave__M",
    "MontantDommage__M", "ObservationMission__S",
})

# The employee's own rubriques, in MANUAL only (captured shapes, ma4).
HUMAN_RUBRIQUE_LIST_READ = "HUMAN_RUBRIQUE_LIST_READ"
HUMAN_ROW_CREATE = "HUMAN_ROW_CREATE"
HUMAN_ROW_UPDATE = "HUMAN_ROW_UPDATE"
HUMAN_ROW_DELETE = "HUMAN_ROW_DELETE"
HUMAN_ROW_MAX_BODY_CHARS = 4096
# The table reload's answer is read for its row ids only (never kept).
MISSION_SAVED_ROWS_READ = "MISSION_SAVED_ROWS_READ"
SAVED_ROWS_RESPONSE_MAX_CHARS = 262144
MAX_MISSION_ROWS = 200

ROW_CREATE = "ROW_CREATE"
RUBRIQUE_LIST_READ = "RUBRIQUE_LIST_READ"
# Admitted requests whose answer the policy reads (note_body).
_CAPTURED_ANSWERS = frozenset({ROW_CREATE, MISSION_SAVED_ROWS_READ, HUMAN_ROW_CREATE})
ROW_CREATE_RESPONSE_MAX_CHARS = 4096
_ROW_ID = re.compile(r"^[0-9]{1,12}$")
_PLAIN_AMOUNT = re.compile(r"^[0-9]{1,12}(\.[0-9]{1,4})?$")


@dataclass(frozen=True)
class RowCreateExpectation:
    """What the one create of a row window must carry: the planned row."""
    rubrique: str
    ht: Decimal
    tva: Decimal


def _plain_amount(raw: str) -> Optional[Decimal]:
    if not _PLAIN_AMOUNT.match(raw):
        return None
    try:
        return Decimal(raw)
    except InvalidOperation:
        return None


def row_create_refusal(fields: object, expected: RowCreateExpectation, id_mission: object) -> Optional[str]:
    """The create body against the planned row: None when every bound
    value is exactly the plan's, else a fixed reason code. `fields` is the
    parsed body as (name, value) pairs."""
    if not isinstance(fields, list) or not all(isinstance(p, tuple) and len(p) == 2 for p in fields):
        return "ROW_CREATE_FIELDS"
    names = [name for name, _ in fields]
    if len(names) != len(set(names)) or set(names) != set(ROW_CREATE_BODY_FIELDS):
        return "ROW_CREATE_FIELDS"
    body = dict(fields)
    if body["edit"] != "" or body["delete"] != "":
        return "ROW_CREATE_FIELDS"
    if body["IdMission"] != str(id_mission):
        return "ROW_CREATE_MISSION"
    if body["IdRapportDefDet"] != "":
        return "ROW_CREATE_NOT_NEW"
    if body["IdRubrique"] != expected.rubrique:
        return "ROW_CREATE_RUBRIQUE"
    label_key = ROW_LABEL_KEYS.get(expected.rubrique)
    if label_key is None or normalize_text(body["LibRubrique"]) != label_key:
        return "ROW_CREATE_LABEL"
    ht = _plain_amount(body["MontantHT"])
    taxe = Decimal("0") if body["Taxe"] == "" and expected.tva == 0 else _plain_amount(body["Taxe"])
    ttc = _plain_amount(body["MontantTTC"])
    if ht != expected.ht or taxe != expected.tva or ttc != expected.ht + expected.tva:
        return "ROW_CREATE_AMOUNT"
    for name in ("TauxVetuste", "MontantVetuste"):
        if body[name] != "" and _plain_amount(body[name]) != 0:
            return "ROW_CREATE_VETUSTE"
    return None


def parse_row_create_response(text: object) -> tuple:
    """(new row id, None) for the captured success answer, else
    (None, reason)."""
    if not isinstance(text, str) or len(text) > ROW_CREATE_RESPONSE_MAX_CHARS:
        return None, "ROW_CREATE_RESPONSE_UNREADABLE"
    try:
        payload = json.loads(text)
    except ValueError:
        return None, "ROW_CREATE_RESPONSE_UNREADABLE"
    if not isinstance(payload, dict):
        return None, "ROW_CREATE_RESPONSE_UNREADABLE"
    if payload.get("isError") is not False or payload.get("statut") != ROW_CREATE_SUCCESS_STATUT:
        return None, "ROW_CREATE_REJECTED"
    row_id = payload.get("IdRapportDefDet")
    if isinstance(row_id, int) and not isinstance(row_id, bool):
        row_id = str(row_id)
    if not isinstance(row_id, str) or not _ROW_ID.match(row_id):
        return None, "ROW_CREATE_RESPONSE_UNREADABLE"
    return row_id, None


def parse_saved_row_ids(text: object) -> Optional[frozenset]:
    """The row ids of a listeRapportDefDet answer ({"aaData": [{
    "IdRapportDefDet": ...}, ...]}), or None when it is not exactly that."""
    if not isinstance(text, str) or len(text) > SAVED_ROWS_RESPONSE_MAX_CHARS:
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    rows = payload.get("aaData") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) > MAX_MISSION_ROWS:
        return None
    ids = set()
    for row in rows:
        row_id = row.get("IdRapportDefDet") if isinstance(row, dict) else None
        if isinstance(row_id, int) and not isinstance(row_id, bool):
            row_id = str(row_id)
        if not isinstance(row_id, str) or not _ROW_ID.match(row_id):
            return None
        ids.add(row_id)
    return frozenset(ids)


@dataclass(frozen=True)
class RowCreateOutcome:
    sent: bool
    status: Optional[int]
    row_id: Optional[str]
    refusal: Optional[str]


class CanaryPhase(Enum):
    SEARCH = "SEARCH"
    MISSION = "MISSION"
    ROW_WINDOW = "ROW_WINDOW"
    REVIEW = "REVIEW"
    MANUAL = "MANUAL"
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
    SEARCH -> MISSION -> (ROW_WINDOW <-> MISSION)* -> REVIEW [-> MANUAL], and any phase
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
        self._rubrique_list_contract = rubrique_list_contract(host)
        self._row_create_contract = row_create_contract(host)
        self._row_update_contract = row_update_contract(host)
        self._row_delete_contract = row_delete_contract(host)
        # The rows of this mission's table, from its last good reload: the
        # only rows the employee's update or delete may name.
        self._mission_rows: frozenset = frozenset()
        self._armed_row: Optional[int] = None
        self._dropdown_reads = 0
        self._expected_create: Optional[RowCreateExpectation] = None
        self._create_sent = False
        self._create_status: Optional[int] = None
        self._create_row_id: Optional[str] = None
        self._create_refusal: Optional[str] = None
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

    def arm_row(self, row_index: int) -> None:
        """Just before a planned row's Ajouter click: admits the editing
        row's one rubrique dropdown read."""
        if self._phase is not CanaryPhase.MISSION or self.has_violation:
            raise CanaryPolicyError("a row may be armed only from a clean MISSION phase")
        self._armed_row = row_index
        self._dropdown_reads = 0

    def open_row_window(self, row_index: int, expected: Optional[RowCreateExpectation] = None) -> None:
        """`expected` is the planned row the window's one create must
        carry; without it the window admits no create at all."""
        if self._phase is not CanaryPhase.MISSION:
            raise CanaryPolicyError("a row window may open only from MISSION")
        if self.has_violation:
            raise CanaryPolicyError("a row window may not open after a violation")
        self._phase = CanaryPhase.ROW_WINDOW
        self._armed_row = None
        self._window_row = row_index
        self._window_opened_at = self._clock()
        self._window_count = 0
        self._expected_create = expected
        self._create_sent = False
        self._create_status = None
        self._create_row_id = None
        self._create_refusal = None

    def close_row_window(self) -> None:
        if self._phase is CanaryPhase.ROW_WINDOW:
            self._phase = CanaryPhase.MISSION
        self._window_row = None
        self._armed_row = None
        self._expected_create = None

    def row_create_outcome(self) -> RowCreateOutcome:
        """The current window's create: whether it was sent, the portal's
        status, and the row id its success answer named (or why not)."""
        return RowCreateOutcome(self._create_sent, self._create_status, self._create_row_id, self._create_refusal)

    def enter_review(self) -> None:
        if self._phase is not CanaryPhase.MISSION or self.has_violation:
            raise CanaryPolicyError("review may be entered only from a clean MISSION phase")
        self._phase = CanaryPhase.REVIEW

    def enter_manual(self) -> None:
        """REVIEW -> MANUAL, one way: the employee has taken over the
        window. Never from any other phase, and never after a violation."""
        if self._phase is not CanaryPhase.REVIEW or self.has_violation or self._candidate is None:
            raise CanaryPolicyError("manual mode may be entered only from a clean REVIEW phase")
        self._phase = CanaryPhase.MANUAL

    def abort(self) -> None:
        self._phase = CanaryPhase.ABORTED
        self._window_row = None
        self._armed_row = None
        self._expected_create = None
        self._lookup.close()

    # -- the decision ----------------------------------------------------

    def decide(self, facts: RequestFacts) -> PolicyDecision:
        """Never raises. Every denial is recorded; every denial outside
        REVIEW/MANUAL/ABORTED is also a violation."""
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
            not allowed and self._phase not in (CanaryPhase.REVIEW, CanaryPhase.MANUAL, CanaryPhase.ABORTED)
            and reason not in _NON_FATAL_DENIALS
        ):
            self._violations.append(reason)
        self._last_record = record
        if not (allowed and isinstance(lookup, PolicyDecision)):
            lookup = PolicyDecision(False)
        return PolicyDecision(allowed, lookup.redirect_to, record, inert=lookup.inert,
                              capture_body=allowed and reason in _CAPTURED_ANSWERS)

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
        # The one blocklisted path a person may use, in MANUAL only: the
        # employee's own Enregistrer click. Never the agent's (the agent
        # does not act once MANUAL is entered), never any other phase.
        if self._phase is CanaryPhase.MANUAL and path == HUMAN_SAVE_PATH and self._human_save(facts):
            return True, HUMAN_SAVE, path, None
        if is_permanently_blocked(path):
            return False, "FINAL_ENDPOINT", path, None
        if any(marker in path.lower() for marker in _CHARGE_SPLIT_PATH_MARKERS):
            return False, "CHARGE_SPLIT", path, None
        if self._phase is CanaryPhase.ABORTED:
            return False, "ABORTED", path, None
        if self._is_page_favicon(facts, path):
            return False, FAVICON_DENIED, path, None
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
        lowered = path.lower()
        if any(marker in lowered for marker in _FINAL_ACTION_PATH_MARKERS) or (
            _FINAL_ACTION_SEGMENTS & set(lowered.split("/"))
        ):
            return False, FINAL_ACTION, path, None

        # Same-host static resources: allowed in every live phase.
        if (
            method == "GET" and facts.resource_type in STATIC_RESOURCE_TYPES
            and not facts.is_navigation and not facts.post_data
        ):
            return True, "STATIC", path, None
        if self._phase is CanaryPhase.REVIEW:
            return False, "REVIEW_ONLY_STATIC", path, None

        mission_page_live = self._phase in (CanaryPhase.MISSION, CanaryPhase.ROW_WINDOW, CanaryPhase.MANUAL) or (
            self._phase is CanaryPhase.SEARCH and self._lookup.index_loaded
        )
        if mission_page_live:
            reason = self._mission_read(facts, method)
            if reason is not None:
                return True, reason, path, None
        if self._phase is CanaryPhase.MANUAL:
            reason = self._human_row_change(facts, method)
            if reason is not None:
                return True, reason, path, None
            return False, "MANUAL_NOT_ADMITTED", path, None
        if (
            self._phase is CanaryPhase.MISSION and self._armed_row is not None and self._dropdown_reads < 1
            and self._is_dropdown_read(facts, method)
        ):
            self._dropdown_reads += 1
            return True, RUBRIQUE_LIST_READ, path, None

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
        return MISSION_SAVED_ROWS_READ

    def _human_row_change(self, facts: RequestFacts, method: str) -> Optional[str]:
        """In MANUAL: the employee's own rubrique dropdown read, row create,
        update or delete, each in its captured shape and bound to this
        mission (see the module docstring). None for anything else."""
        candidate = self._candidate
        if (
            candidate is None or facts.is_navigation or facts.resource_type not in WINDOW_RESOURCE_TYPES
            or method != "POST" or facts.requested_with != "XMLHttpRequest"
        ):
            return None
        if self._is_dropdown_read(facts, method):
            return HUMAN_RUBRIQUE_LIST_READ
        if not isinstance(facts.post_data, str) or len(facts.post_data) > HUMAN_ROW_MAX_BODY_CHARS:
            return None
        try:
            if urlsplit(facts.url).query:
                return None
            fields = parse_qsl(facts.post_data, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            return None
        names = [name for name, _ in fields]
        if len(names) != len(set(names)):
            return None
        canonical = canonicalize_request(
            raw_url=facts.url, raw_method=method, raw_content_type=facts.content_type, raw_body=facts.post_data,
        )
        if canonical is None:
            return None
        body = dict(fields)
        mission = str(candidate.id_mission)

        def matches(contract: RouteContract, expected: tuple) -> bool:
            return set(names) == set(expected) and evaluate_request(canonical, (contract,), self._host) is Decision.ALLOW

        if matches(self._row_create_contract, ROW_CREATE_BODY_FIELDS):
            new_row = body["IdRapportDefDet"] == "" and body["edit"] == "" and body["delete"] == ""
            return HUMAN_ROW_CREATE if new_row and body["IdMission"] == mission else None
        if matches(self._row_update_contract, ROW_UPDATE_BODY_FIELDS):
            known = body["IdRapportDefDet"] in self._mission_rows
            return HUMAN_ROW_UPDATE if known and body["IdMission"] == mission else None
        if matches(self._row_delete_contract, ROW_DELETE_BODY_FIELDS):
            return HUMAN_ROW_DELETE if body["IdRapportDefDet"] in self._mission_rows else None
        return None

    def _human_save(self, facts: RequestFacts) -> bool:
        """SinAuto's own EnregistrerMission() post, bound to this mission:
        main-frame XHR, POST, X-Requested-With, urlencoded, no query; only
        names of the captured form, each once; IdMission__I and
        IdSinistre__I equal to the authorized candidate's."""
        candidate = self._candidate
        if (
            candidate is None or not facts.is_main_frame or facts.is_navigation
            or facts.resource_type not in WINDOW_RESOURCE_TYPES or (facts.method or "").upper() != "POST"
            or facts.requested_with != "XMLHttpRequest" or not isinstance(facts.post_data, str)
            or len(facts.post_data) > HUMAN_SAVE_MAX_BODY_CHARS
            or (facts.content_type or "").split(";")[0].strip().lower() != "application/x-www-form-urlencoded"
        ):
            return False
        try:
            if urlsplit(facts.url).query:
                return False
            fields = parse_qsl(facts.post_data, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            return False
        names = [name for name, _ in fields]
        if len(names) != len(set(names)) or not set(names) <= MISSION_FORM_FIELD_NAMES:
            return False
        values = dict(fields)
        return (
            values.get("IdMission__I") == str(candidate.id_mission)
            and values.get("IdSinistre__I") == str(candidate.id_sinistre)
        )

    def _is_page_favicon(self, facts: RequestFacts, path: str) -> bool:
        """The exact favicon fetch, once the verified index is loaded. Not
        tied to a frame: the browser issues it for the page itself, and it
        is denied either way."""
        if not (self._lookup.index_loaded or self._phase is not CanaryPhase.SEARCH):
            return False
        if ((facts.method or "").upper(), path) != FAVICON_REQUEST:
            return False
        if facts.resource_type != "other" or facts.is_navigation or facts.post_data:
            return False
        try:
            return not urlsplit(facts.url).query
        except ValueError:
            return False

    def _is_dropdown_read(self, facts: RequestFacts, method: str) -> bool:
        """The captured rubrique dropdown read: POST, X-Requested-With, no
        query, no content type, no body. (The agent may send one per armed
        row; the employee, in MANUAL, as many as she opens.)"""
        if (
            facts.is_navigation or facts.resource_type not in WINDOW_RESOURCE_TYPES
            or method != "POST" or facts.requested_with != "XMLHttpRequest" or facts.post_data
            or facts.content_type
        ):
            return False
        try:
            if urlsplit(facts.url).query:
                return False
        except ValueError:
            return False
        canonical = canonicalize_request(raw_url=facts.url, raw_method=method, raw_content_type=None, raw_body=None)
        return canonical is not None and evaluate_request(
            canonical, (self._rubrique_list_contract,), self._host) is Decision.ALLOW

    def _evaluate_window(self, facts: RequestFacts, method: str) -> tuple:
        """Exactly one create, bound to the planned row; nothing else."""
        if facts.is_navigation or facts.resource_type == "document":
            return False, "UNEXPECTED_NAVIGATION"
        if facts.resource_type not in WINDOW_RESOURCE_TYPES:
            return False, "WINDOW_NON_XHR"
        if self._clock() - self._window_opened_at > self._max_window_seconds:
            return False, "WINDOW_EXPIRED"
        expected = self._expected_create
        if expected is None or self._candidate is None:
            return False, "WINDOW_NOT_ARMED"
        if self._window_count >= 1:
            return False, "WINDOW_CAP"
        try:
            query = urlsplit(facts.url).query
        except ValueError:
            return False, "WINDOW_NOT_ROW_CREATE"
        canonical = canonicalize_request(
            raw_url=facts.url, raw_method=method, raw_content_type=facts.content_type, raw_body=facts.post_data,
        )
        if (
            method != "POST" or query or facts.requested_with != "XMLHttpRequest" or canonical is None
            or evaluate_request(canonical, (self._row_create_contract,), self._host) is not Decision.ALLOW
        ):
            return False, "WINDOW_NOT_ROW_CREATE"
        try:
            fields = parse_qsl(facts.post_data or "", keep_blank_values=True, strict_parsing=True)
        except ValueError:
            return False, "ROW_CREATE_FIELDS"
        refusal = row_create_refusal(fields, expected, self._candidate.id_mission)
        if refusal is not None:
            return False, refusal
        self._window_count += 1
        self._create_sent = True
        return True, ROW_CREATE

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
            if record.reason == ROW_CREATE and record.decision == "ALLOW":
                self._create_status = status

    def note_body(self, record: object, text: object) -> None:
        """An admitted answer asked for by capture_body: the agent's
        create (for the adapter), the table reload (this mission's row
        ids) and the employee's create (her new row's id). Read in memory
        only -- never in evidence."""
        if not (isinstance(record, EvidenceRecord) and record.decision == "ALLOW"):
            return
        if record.reason == MISSION_SAVED_ROWS_READ:
            # Only a good reload names rows; anything else forgets them all.
            ids = parse_saved_row_ids(text) if record.status == 200 else None
            self._mission_rows = ids if ids is not None else frozenset()
            return
        if record.reason == HUMAN_ROW_CREATE:
            row_id, refusal = parse_row_create_response(text)
            if record.status == 200 and refusal is None and len(self._mission_rows) < MAX_MISSION_ROWS:
                self._mission_rows = self._mission_rows | {row_id}
            return
        if record.reason != ROW_CREATE:
            return
        if self._create_row_id is not None or self._create_refusal is not None:
            return
        row_id, refusal = parse_row_create_response(text)
        if self._create_status != 200:
            refusal = refusal or "ROW_CREATE_REJECTED"
            row_id = None
        self._create_row_id, self._create_refusal = row_id, refusal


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
