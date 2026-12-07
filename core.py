"""CASTA core: the deterministic parts of the Solution Design Report.

Everything here is plain Python (standard library only) so it can be tested
without Streamlit or a model. The mapping to the report is:

  C1/C3  register_document        (R1, R2)
  C4     process_document         (job status, retries, idempotency)
  C6     check_source             (R4 Source-Quote Gate)
  C7     tagging in _store_candidate (R5)
  C8     Store.decide / edit_entry / verify_entry (R8, R9, R10 state machine)
  C9     _detect_conflicts        (R7 Stage A only; Stage B is not built)
  C11    build_draft / accept_snapshot (R11)
  X1     Store._auth              (matter assignment + role, fails closed)
  X2     Store._log               (append-only history)

All documents are synthetic. Do not load real client data.
"""
from __future__ import annotations

import csv
import hashlib
import io
import itertools
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

# ---------------------------------------------------------------- constants
DOC_CLASSES = {
    "intake_note": "client_account",
    "client_statement": "client_account",
    "medical_record": "document_extracted",
    "insurer_correspondence": "document_extracted",
    "witness_statement": "document_extracted",
    "court_or_expert_filing": "document_extracted",
    "other": "document_extracted",
}
ALLOWED_EXT = (".pdf", ".txt")
MIN_PAGE_CHARS = 20
MIN_QUOTE, MAX_QUOTE = 20, 300
SIMILARITY_THRESHOLD = 0.5  # initial value; tune on the evaluation set
PRECISIONS = ("day", "month", "year", "unknown")
LEGAL_TERMS = ("fault", "negligen", "liab", "caused by", "causation",
               "damages", "settlement value")
STOPWORDS = {"a", "an", "and", "at", "after", "for", "in", "of", "on", "the",
             "to", "with", "by", "is", "was"}
ROLES_REVIEW = ("paralegal", "attorney")
EDITABLE = ("event_description", "date_text", "date_start", "date_precision",
            "parties")
AI_NOTICE = "AI-proposed, unverified until reviewed"
EXPORT_NOTICE = ("Prepared with AI assistance; entries are human-approved; "
                 "not a legal conclusion")

# (current review_state, action) -> new review_state     (report Section 7.5)
TRANSITIONS = {
    ("proposed", "approve"): "approved",
    ("proposed", "reject"): "rejected",
    ("proposed", "needs_info"): "needs_info",
    ("needs_info", "reopen"): "proposed",
    ("needs_info", "reject"): "rejected",
    ("quarantined", "reject"): "rejected",
    ("rejected", "restore"): "proposed",
}


# --------------------------------------------------------------- exceptions
class CastaError(Exception):
    code = "ERROR"

    def __init__(self, message: str = "", code: Optional[str] = None):
        super().__init__(message or (code or self.code))
        if code:
            self.code = code


class PermissionDenied(CastaError):
    code = "FORBIDDEN"


class ValidationError(CastaError):
    code = "INVALID"


class TransitionError(CastaError):
    code = "INVALID_TRANSITION"


class VersionMismatch(CastaError):
    code = "VERSION_MISMATCH"


# ------------------------------------------------------------------ records
@dataclass
class Document:
    document_id: str
    matter_id: str
    filename: str
    doc_class: str
    pages: list
    sha256: str
    uploaded_by: str
    uploaded_at: str
    status: str = "registered"
    failure_reason: str = ""
    warnings: list = field(default_factory=list)


@dataclass
class Entry:
    entry_id: str
    matter_id: str
    document_id: str
    page_no: int
    quote: str
    event_description: str
    date_text: Optional[str]
    date_start: Optional[str]
    date_end: Optional[str]
    date_precision: str
    parties: list
    origin_type: str
    verification_state: str = "unverified"
    verification_basis: str = ""
    verified_by: str = ""
    verified_at: str = ""
    review_state: str = "proposed"
    conflict_state: str = "none"
    conflict_check_pending: bool = False
    warnings: list = field(default_factory=list)
    quarantine_reason: str = ""
    dropped_fields: list = field(default_factory=list)
    model_run_id: str = ""
    entry_key: str = ""
    version: int = 1


@dataclass
class Flag:
    flag_id: str
    matter_id: str
    entry_a: str
    entry_b: str
    conflict_type: str
    score: float
    state: str = "open"
    escalated: bool = False
    closed_by: str = ""
    closed_note: str = ""


@dataclass
class Snapshot:
    snapshot_id: str
    matter_id: str
    created_by: str
    pins: dict            # entry_id -> version at draft time
    rows: list            # frozen copies of the exported rows
    state: str = "draft"  # draft | accepted
    accepted_by: str = ""
    accepted_at: str = ""


# ---------------------------------------------------------- pure functions
def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _match_form(text: str) -> str:
    """Form used for the substring test: NFKC, casefold, no whitespace/hyphens."""
    t = unicodedata.normalize("NFKC", text or "")
    t = t.translate({0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"'})
    return re.sub(r"[\s\-]+", "", t.casefold())


def locate(page_text: str, quote: str) -> Optional[tuple]:
    """Find the quote in the original page text (for highlighting)."""
    tokens = quote.split()
    if not tokens:
        return None
    pattern = r"\s+".join(re.escape(t) for t in tokens)
    m = re.search(pattern, page_text, flags=re.IGNORECASE)
    return (m.start(), m.end()) if m else None


_DATE_FORMATS = (("%B %d, %Y", "day"), ("%b %d, %Y", "day"),
                 ("%B %Y", "month"), ("%Y", "year"))


def parse_date_text(text: str) -> Optional[tuple]:
    """'March 4, 2025' -> ('2025-03-04', 'day'); None if the format is unknown."""
    for fmt, prec in _DATE_FORMATS:
        try:
            d = datetime.strptime(text.strip(), fmt)
        except ValueError:
            continue
        iso = {"day": "%Y-%m-%d", "month": "%Y-%m", "year": "%Y"}[prec]
        return d.strftime(iso), prec
    return None


def precision_of(iso: str) -> Optional[str]:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso or ""):
        try:
            datetime.strptime(iso, "%Y-%m-%d")
        except ValueError:
            return None
        return "day"
    if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", iso or ""):
        return "month"
    if re.fullmatch(r"\d{4}", iso or ""):
        return "year"
    return None


def legal_language(text: str) -> bool:
    t = (text or "").casefold()
    return any(term in t for term in LEGAL_TERMS)


def schema_error(c) -> Optional[str]:
    """Schema check on one candidate (report Section 7.3)."""
    if not isinstance(c, dict):
        return "SCHEMA_INVALID"
    d = c.get("event_description")
    if not isinstance(d, str) or not d.strip():
        return "SCHEMA_INVALID"
    if not isinstance(c.get("quote"), str):
        return "SCHEMA_INVALID"
    p = c.get("page_no")
    if isinstance(p, bool) or not isinstance(p, int):
        return "SCHEMA_INVALID"
    if c.get("date_precision") not in PRECISIONS:
        return "SCHEMA_INVALID"
    parties = c.get("parties")
    if not isinstance(parties, list) or not all(isinstance(x, str) for x in parties):
        return "SCHEMA_INVALID"
    for k in ("date_text", "date_start", "date_end"):
        if c.get(k) is not None and not isinstance(c.get(k), str):
            return "SCHEMA_INVALID"
    return None


def check_source(c: dict, pages: list) -> Optional[str]:
    """R4 Source-Quote Gate. Returns a reason code, or None if the candidate passes."""
    page_no = c["page_no"]
    if not 1 <= page_no <= len(pages):
        return "PAGE_NOT_FOUND"
    quote = c["quote"]
    if not MIN_QUOTE <= len(quote.strip()) <= MAX_QUOTE:
        return "QUOTE_LENGTH"
    if _match_form(quote) not in _match_form(pages[page_no - 1]):
        return "QUOTE_NOT_ON_PAGE"
    if c["date_precision"] != "unknown":
        ds, dt = c.get("date_start"), c.get("date_text")
        if not ds or precision_of(ds) != c["date_precision"]:
            return "DATE_INVALID"
        if not dt or _match_form(dt) not in _match_form(quote):
            return "DATE_NOT_IN_SOURCE"
        parsed = parse_date_text(dt)
        if parsed and parsed[0] != ds:
            return "DATE_MISMATCH"
    return None


def _tokens(text: str) -> set:
    return {w for w in re.findall(r"\w+", text.casefold()) if w not in STOPWORDS}


def similarity(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    return len(ta & tb) / len(ta | tb) if ta | tb else 0.0


def dates_conflict(a: Optional[str], b: Optional[str]) -> bool:
    """Compare at the coarser precision of the two dates."""
    if not a or not b:
        return False
    n = min(len(a), len(b))
    return a[:n] != b[:n]


# --------------------------------------------------------------- extractors
class RuleExtractor:
    """No-AI demo extractor: one candidate per sentence containing 'Month D, YYYY'.

    Stands in for C5 so uploaded .txt files work without a model. Parties are
    left empty, so uploaded documents get no conflict flags.
    """
    DATE_RE = re.compile(
        r"\b(January|February|March|April|May|June|July|August|September|"
        r"October|November|December) \d{1,2}, \d{4}\b")

    def __call__(self, doc: Document) -> dict:
        out = []
        for i, page in enumerate(doc.pages, start=1):
            for sent in re.split(r"(?<=[.!?])\s+", page.strip()):
                m = self.DATE_RE.search(sent)
                if not m or not MIN_QUOTE <= len(sent) <= MAX_QUOTE:
                    continue
                iso, prec = parse_date_text(m.group(0))
                out.append({"event_description": sent.rstrip(".!?"),
                            "date_text": m.group(0), "date_start": iso,
                            "date_end": None, "date_precision": prec,
                            "parties": [], "page_no": i, "quote": sent})
        return {"model_run_id": "RULE-DEMO", "candidates": out}


class ScriptedExtractor:
    """Returns canned model output per filename, else falls back to RuleExtractor.

    The canned output includes deliberately bad candidates (fabricated quote,
    injected status fields) so the controls can be seen working.
    """

    def __init__(self, responses: dict, fallback: Optional[Callable] = None):
        self.responses = responses
        self.fallback = fallback or RuleExtractor()

    def __call__(self, doc: Document) -> dict:
        if doc.filename in self.responses:
            return self.responses[doc.filename]
        return self.fallback(doc)


# -------------------------------------------------------------------- store
class Store:
    """In-memory stand-in for C2, C4, C8, C9, C11, X1 and X2."""

    def __init__(self, users: dict):
        self.users = users  # user -> {"role": ..., "matters": {...}}
        self.documents: dict = {}
        self.entries: dict = {}
        self.flags: dict = {}
        self.snapshots: dict = {}
        self.history: list = []  # X2: append-only
        self._doc_n = itertools.count(1)
        self._ent_n = itertools.count(1)
        self._flag_n = itertools.count(1)
        self._snap_n = itertools.count(1)
        self._seq = itertools.count(1)

    # ---- X2 audit log ----------------------------------------------------
    def _log(self, action, actor, entry_id="", before=None, after=None,
             note="", actor_type="user", model_run_id=""):
        self.history.append({
            "seq": next(self._seq), "time": now(), "actor": actor,
            "actor_type": actor_type, "action": action, "entry_id": entry_id,
            "before": before, "after": after, "note": note,
            "model_run_id": model_run_id})

    # ---- X1 access control (fails closed) --------------------------------
    def _auth(self, user, matter_id, action, roles=ROLES_REVIEW, entry_id=""):
        u = self.users.get(user)
        if not u or matter_id not in u["matters"]:
            self._log("access_denied", user, entry_id,
                      note=f"{action} on {matter_id}")
            raise PermissionDenied(f"{user} is not assigned to {matter_id}")
        if u["role"] not in roles:
            self._log("access_denied", user, entry_id,
                      note=f"{action} requires {'/'.join(roles)}")
            raise PermissionDenied(f"{action} requires role: {'/'.join(roles)}")
        return u["role"]

    def check_access(self, user, matter_id):
        """Gate for viewing a matter; denial is logged and raises PermissionDenied."""
        return self._auth(user, matter_id, "view")

    def _entry(self, entry_id) -> Entry:
        if entry_id not in self.entries:
            raise ValidationError(f"No such entry {entry_id}", "NOT_FOUND")
        return self.entries[entry_id]

    # ---- C1 / C3 ingestion -----------------------------------------------
    def register_document(self, user, matter_id, filename, doc_class, pages) -> Document:
        self._auth(user, matter_id, "upload")
        reject = None
        if not filename.lower().endswith(ALLOWED_EXT):
            reject = ("UNSUPPORTED_TYPE", f"{filename}: only PDF and .txt are accepted")
        elif doc_class not in DOC_CLASSES:
            reject = ("UNKNOWN_CLASS", f"Unknown document class {doc_class!r}")
        else:
            textless = [i for i, p in enumerate(pages, 1)
                        if len(p.strip()) < MIN_PAGE_CHARS]
            if not pages or len(textless) * 2 > len(pages):
                reject = ("IMAGE_ONLY_PDF",
                          "Most pages have no text layer; OCR is out of scope")
        sha = hashlib.sha256("\f".join(pages).encode()).hexdigest()
        if not reject:
            for d in self.documents.values():
                if d.matter_id == matter_id and d.sha256 == sha:
                    reject = ("DUPLICATE", f"Identical to {d.document_id} ({d.filename})")
        if reject:
            self._log("upload_rejected", user, note=f"{filename}: {reject[0]}")
            raise ValidationError(reject[1], reject[0])
        doc = Document(f"D-{next(self._doc_n):04d}", matter_id, filename,
                       doc_class, list(pages), sha, user, now())
        if textless:
            doc.warnings.append(f"Pages without text: {textless}")
        self.documents[doc.document_id] = doc
        self._log("document_registered", user, note=f"{doc.document_id} {filename} [{doc_class}]")
        return doc

    # ---- C4 orchestration + C5 call + C6 gate + C7 tagger + C9 -----------
    def process_document(self, user, doc_id, extractor, max_attempts=3, detector=None):
        doc = self.documents[doc_id]
        self._auth(user, doc.matter_id, "process")
        doc.status, doc.failure_reason = "extracting", ""
        result = None
        for attempt in range(1, max_attempts + 1):
            try:
                result = extractor(doc)
                break
            except TimeoutError:
                self._log("extract_retry", "system", note=f"{doc_id} attempt {attempt}",
                          actor_type="rule")
        if result is None:
            return self._fail(doc, "failed", "PROVIDER_TIMEOUT")
        if not isinstance(result, dict) or not isinstance(result.get("candidates"), list):
            return self._fail(doc, "needs_attention", "MALFORMED_OUTPUT")

        run_id = str(result.get("model_run_id", ""))
        # Optional results from an upstream verifier (e.g. the prostasia-casta pipeline),
        # aligned with "candidates". They can only make review stricter: quarantine a
        # candidate or add warnings. They can never pass a candidate the Gate fails.
        checks = result.get("upstream_checks")
        checks = checks if isinstance(checks, list) else []
        new_ids, passed = [], 0
        for i, c in enumerate(result["candidates"]):
            up = checks[i] if i < len(checks) and isinstance(checks[i], dict) else {}
            err = schema_error(c)
            if err is None:
                err = check_source(c, doc.pages)
            if err is None and up.get("quarantine"):
                err = str(up["quarantine"])
            if err is None:
                passed += 1
            eid = self._store_candidate(doc, c, err, run_id, user, up.get("warnings"))
            if eid:
                new_ids.append(eid)
        if passed == 0:
            return self._fail(doc, "needs_attention", "NO_VALID_ENTRIES")
        doc.status = "extracted"
        self._log("document_extracted", "system", note=f"{doc_id}: {passed} passed, "
                  f"{len(result['candidates']) - passed} quarantined", actor_type="rule")
        self._run_conflict_check(new_ids, detector)
        return doc

    def _fail(self, doc, status, reason):
        doc.status, doc.failure_reason = status, reason
        self._log("document_" + status, "system", note=f"{doc.document_id}: {reason}",
                  actor_type="rule")
        return doc

    def _store_candidate(self, doc, c, err, run_id, user, extra_warnings=None) -> Optional[str]:
        raw = c if isinstance(c, dict) else {}
        page_no = raw.get("page_no") if isinstance(raw.get("page_no"), int) else 0
        quote = raw.get("quote") if isinstance(raw.get("quote"), str) else ""
        key = hashlib.sha256(f"{doc.document_id}|{page_no}|{_match_form(quote)}".encode()).hexdigest()
        if any(e.entry_key == key for e in self.entries.values()):
            self._log("duplicate_candidate", "system", note=key[:12], actor_type="rule")
            return None  # idempotent retry: no duplicate entries
        dropped = sorted(k for k in raw if k not in (
            "event_description", "date_text", "date_start", "date_end",
            "date_precision", "parties", "page_no", "quote"))
        desc = raw.get("event_description") if isinstance(raw.get("event_description"), str) else ""
        e = Entry(
            entry_id=f"E-{next(self._ent_n):04d}", matter_id=doc.matter_id,
            document_id=doc.document_id, page_no=page_no, quote=quote,
            event_description=desc, date_text=raw.get("date_text") if isinstance(raw.get("date_text"), str) else None,
            date_start=raw.get("date_start") if isinstance(raw.get("date_start"), str) else None,
            date_end=raw.get("date_end") if isinstance(raw.get("date_end"), str) else None,
            date_precision=raw.get("date_precision") if raw.get("date_precision") in PRECISIONS else "unknown",
            parties=list(raw.get("parties") or []) if isinstance(raw.get("parties"), list) else [],
            origin_type=DOC_CLASSES[doc.doc_class],      # R5: by rule, never from the model
            verification_state="unverified",               # R5
            review_state="quarantined" if err else "proposed",
            quarantine_reason=err or "", dropped_fields=dropped,
            model_run_id=run_id, entry_key=key)
        if not err and legal_language(desc):
            e.warnings.append("POSSIBLE_LEGAL_CHARACTERIZATION")
        if not err and isinstance(extra_warnings, list):
            e.warnings.extend(str(w) for w in extra_warnings if str(w) not in e.warnings)
        self.entries[e.entry_id] = e
        self._log("ai_proposal" if not err else "quarantined", "system", e.entry_id,
                  after={"description": desc, "quote": quote, "reason": err or ""},
                  note=("ignored fields: " + ", ".join(dropped)) if dropped else "",
                  actor_type="ai", model_run_id=run_id)
        return e.entry_id

    # ---- C9 conflict detection (Stage A only) ----------------------------
    def _run_conflict_check(self, entry_ids, detector=None):
        detector = detector or self._detect_conflicts
        try:
            detector(entry_ids)
        except Exception as exc:  # fail toward more review, never silent
            for eid in entry_ids:
                self.entries[eid].conflict_check_pending = True
            self._log("conflict_check_failed", "system", note=str(exc), actor_type="rule")

    def retry_conflict_check(self, user, matter_id, detector=None):
        self._auth(user, matter_id, "conflict_check")
        ids = [e.entry_id for e in self.entries.values()
               if e.matter_id == matter_id and e.conflict_check_pending]
        for eid in ids:
            self.entries[eid].conflict_check_pending = False
        self._run_conflict_check(ids, detector)
        return ids

    def _detect_conflicts(self, entry_ids):
        live = ("proposed", "needs_info", "approved")
        for eid in entry_ids:
            a = self.entries[eid]
            if a.review_state not in live or not a.date_start:
                continue
            for b in self.entries.values():
                if b.entry_id == a.entry_id or b.matter_id != a.matter_id:
                    continue
                if b.review_state not in live or not b.date_start:
                    continue
                pair = tuple(sorted((a.entry_id, b.entry_id)))
                if any((f.entry_a, f.entry_b) == pair for f in self.flags.values()):
                    continue
                if not ({p.casefold() for p in a.parties} & {p.casefold() for p in b.parties}):
                    continue
                score = similarity(a.event_description, b.event_description)
                if score < SIMILARITY_THRESHOLD or not dates_conflict(a.date_start, b.date_start):
                    continue
                self.flag_conflict(a.entry_id, b.entry_id, "date", score,
                                   f"{a.date_start} vs {b.date_start}, similarity {round(score, 2)}")

    def flag_conflict(self, entry_a, entry_b, conflict_type, score, detail="") -> Optional[Flag]:
        """Open a conflict flag between two entries of the same matter (never resolves it).

        Used by Stage A detection and by upstream detectors such as prostasia-casta's C6.
        Returns None if the pair is already flagged.
        """
        a, b = self._entry(entry_a), self._entry(entry_b)
        if a.matter_id != b.matter_id or a.entry_id == b.entry_id:
            raise ValidationError("A conflict needs two different entries in one matter", "INVALID")
        pair = tuple(sorted((a.entry_id, b.entry_id)))
        if any((f.entry_a, f.entry_b) == pair for f in self.flags.values()):
            return None
        f = Flag(f"F-{next(self._flag_n):03d}", a.matter_id, pair[0], pair[1],
                 conflict_type, round(score, 2))
        self.flags[f.flag_id] = f
        for x in (a, b):
            x.conflict_state = "open"  # content is never changed
        self._log("conflict_flagged", "system", note=f"{f.flag_id}: {pair[0]} vs {pair[1]} ({detail})",
                  actor_type="rule")
        return f

    def escalate_flag(self, user, flag_id, note=""):
        f = self.flags[flag_id]
        self._auth(user, f.matter_id, "escalate")
        f.escalated = True
        self._log("flag_escalated", user, note=f"{flag_id}: {note}")

    def close_flag(self, user, flag_id, note):
        f = self.flags[flag_id]
        roles = ("attorney",) if f.escalated else ROLES_REVIEW
        self._auth(user, f.matter_id, "close_flag", roles)
        if len((note or "").strip()) < 5:
            raise ValidationError("A closing note is required", "NOTE_REQUIRED")
        f.state, f.closed_by, f.closed_note = "closed", user, note
        for eid in (f.entry_a, f.entry_b):
            still = any(o.state == "open" and eid in (o.entry_a, o.entry_b)
                        for o in self.flags.values())
            self.entries[eid].conflict_state = "open" if still else "closed"
        self._log("flag_closed", user, note=f"{flag_id}: {note}")

    # ---- C8 review state machine -----------------------------------------
    def _check_version(self, e, expected):
        if expected is not None and e.version != expected:
            raise VersionMismatch(f"{e.entry_id} is at version {e.version}, not {expected}")

    def decide(self, user, entry_id, action, expected_version=None, note="",
               override_note="", ack_warning=False):
        e = self._entry(entry_id)
        self._auth(user, e.matter_id, action, entry_id=entry_id)
        self._check_version(e, expected_version)
        new = TRANSITIONS.get((e.review_state, action))
        if new is None:
            raise TransitionError(f"Cannot {action} an entry in state {e.review_state}")
        if action == "approve":                                   # R10
            doc = self.documents.get(e.document_id)
            if not doc or not 1 <= e.page_no <= len(doc.pages):
                raise ValidationError("Source page unavailable", "SOURCE_UNAVAILABLE")
            if e.conflict_check_pending:
                raise ValidationError("Conflict check pending", "CONFLICT_CHECK_PENDING")
            if e.conflict_state == "open" and len(override_note.strip()) < 5:
                raise ValidationError("Open conflict: close the flag or record an override note",
                                      "CONFLICT_OPEN")
            if e.warnings and not ack_warning:
                raise ValidationError("Edit the entry or acknowledge its warnings: " + ", ".join(e.warnings),
                                      "WARNING_NOT_CLEARED")
        if action in ("reject", "needs_info") and len(note.strip()) < 3:
            raise ValidationError("A reason or question is required", "NOTE_REQUIRED")
        before = e.review_state
        e.review_state, e.version = new, e.version + 1
        self._log(action, user, entry_id, before={"review_state": before},
                  after={"review_state": new}, note=note or override_note)
        return e

    def edit_entry(self, user, entry_id, changes: dict, expected_version=None, note=""):
        e = self._entry(entry_id)
        self._auth(user, e.matter_id, "edit", entry_id=entry_id)
        self._check_version(e, expected_version)
        if e.review_state not in ("proposed", "needs_info", "approved"):
            raise TransitionError(f"Cannot edit an entry in state {e.review_state}")
        bad = [k for k in changes if k not in EDITABLE]
        if bad:
            raise ValidationError(f"Not editable: {bad}", "FIELD_NOT_EDITABLE")
        new = {**{k: getattr(e, k) for k in EDITABLE}, **changes}
        if new["date_precision"] not in PRECISIONS:
            raise ValidationError("Bad date precision", "DATE_INVALID")
        if new["date_precision"] != "unknown" and (
                not new["date_start"] or precision_of(new["date_start"]) != new["date_precision"]):
            raise ValidationError("date_start must match date_precision", "DATE_INVALID")
        before = {k: getattr(e, k) for k in changes}
        for k, v in changes.items():
            setattr(e, k, v)
        if e.review_state == "approved":          # leaves the record until re-approved
            e.review_state = "proposed"
        if e.verification_state == "verified":    # content changed: verification resets
            e.verification_state = "unverified"
            e.verification_basis = e.verified_by = e.verified_at = ""
        e.warnings = ["POSSIBLE_LEGAL_CHARACTERIZATION"] if legal_language(e.event_description) else []
        e.version += 1
        self._log("edit", user, entry_id, before=before, after=changes, note=note)
        self._run_conflict_check([e.entry_id])
        return e

    def verify_entry(self, user, entry_id, basis, expected_version=None):
        e = self._entry(entry_id)
        self._auth(user, e.matter_id, "verify", entry_id=entry_id)
        self._check_version(e, expected_version)
        if e.review_state not in ("proposed", "needs_info", "approved"):
            raise TransitionError(f"Cannot verify an entry in state {e.review_state}")
        if len((basis or "").strip()) < 10:
            raise ValidationError("Name the authoritative source (10+ characters)", "BASIS_REQUIRED")
        e.verification_state, e.verification_basis = "verified", basis.strip()
        e.verified_by, e.verified_at = user, now()
        e.version += 1
        self._log("verify", user, entry_id, before={"verification_state": "unverified"},
                  after={"verification_state": "verified"}, note=basis)
        return e

    def resource_entry(self, user, entry_id, page_no, quote, expected_version=None):
        """Re-source a quarantined entry; the Gate runs again on the new citation."""
        e = self._entry(entry_id)
        self._auth(user, e.matter_id, "resource", entry_id=entry_id)
        self._check_version(e, expected_version)
        if e.review_state != "quarantined":
            raise TransitionError("Only quarantined entries can be re-sourced")
        doc = self.documents[e.document_id]
        cand = {"event_description": e.event_description, "date_text": e.date_text,
                "date_start": e.date_start, "date_end": e.date_end,
                "date_precision": e.date_precision, "parties": e.parties,
                "page_no": page_no, "quote": quote}
        err = check_source(cand, doc.pages)
        if err:
            raise ValidationError(f"Gate still fails: {err}", err)
        e.page_no, e.quote, e.quarantine_reason = page_no, quote, ""
        e.review_state, e.version = "proposed", e.version + 1
        if legal_language(e.event_description):
            e.warnings = ["POSSIBLE_LEGAL_CHARACTERIZATION"]
        self._log("resourced", user, entry_id, after={"page_no": page_no, "quote": quote})
        self._run_conflict_check([e.entry_id])
        return e

    # ---- C11 snapshots and export ----------------------------------------
    def _row(self, e: Entry) -> dict:
        doc = self.documents[e.document_id]
        return {"entry_id": e.entry_id, "date": e.date_start or e.date_text or "undated",
                "description": e.event_description, "origin_type": e.origin_type,
                "verification_state": e.verification_state, "document": doc.filename,
                "page": e.page_no, "quote": e.quote,
                "conflict_marker": "OPEN" if e.conflict_state == "open" else ""}

    def build_draft(self, user, matter_id) -> Snapshot:
        self._auth(user, matter_id, "snapshot")
        ents = sorted((e for e in self.entries.values()
                       if e.matter_id == matter_id and e.review_state == "approved"),
                      key=lambda e: (e.date_start or "9999", e.entry_id))
        s = Snapshot(f"S-{next(self._snap_n):03d}", matter_id, user,
                     {e.entry_id: e.version for e in ents}, [self._row(e) for e in ents])
        self.snapshots[s.snapshot_id] = s
        self._log("snapshot_drafted", user, note=f"{s.snapshot_id}: {len(ents)} entries")
        return s

    def accept_snapshot(self, user, snapshot_id, acknowledged=()):
        s = self.snapshots[snapshot_id]
        self._auth(user, s.matter_id, "accept_snapshot", ("attorney",))
        if s.state != "draft":
            raise TransitionError("Snapshot is already accepted and immutable")
        for eid, ver in s.pins.items():
            e = self.entries[eid]
            if e.version != ver or e.review_state != "approved":
                raise VersionMismatch(f"{eid} changed since the draft; build a new draft")
        open_ids = {eid for eid in s.pins if self.entries[eid].conflict_state == "open"}
        if open_ids - set(acknowledged):
            raise ValidationError("Acknowledge entries with open conflicts: "
                                  + ", ".join(sorted(open_ids - set(acknowledged))),
                                  "CONFLICT_NOT_ACKNOWLEDGED")
        # freeze the rows as they stand at acceptance (copies, never live objects)
        s.rows = [self._row(self.entries[eid]) for eid in s.pins]
        s.state, s.accepted_by, s.accepted_at = "accepted", user, now()
        self._log("snapshot_accepted", user, note=snapshot_id)
        return s

    def log_export(self, user, snapshot_id):
        """Called when a download actually happens (the UI renders CSV with log=False)."""
        self._log("export", user, note=snapshot_id)

    def export_csv(self, user, snapshot_id, log=True) -> str:
        s = self.snapshots[snapshot_id]
        self._auth(user, s.matter_id, "export")
        label = (f"Attorney-accepted by {s.accepted_by} at {s.accepted_at}"
                 if s.state == "accepted" else "NOT ATTORNEY-ACCEPTED (draft)")
        buf = io.StringIO()
        cols = ["notice", "snapshot", "status", "entry_id", "date", "description",
                "origin_type", "verification_state", "document", "page", "quote",
                "conflict_marker"]
        w = csv.DictWriter(buf, fieldnames=cols)
        w.writeheader()
        for r in s.rows:
            w.writerow({"notice": EXPORT_NOTICE, "snapshot": s.snapshot_id,
                        "status": label, **r})
        if log:
            self.log_export(user, snapshot_id)
        return buf.getvalue()
