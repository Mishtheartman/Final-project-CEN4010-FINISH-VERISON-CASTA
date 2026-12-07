"""Bridge between this workbench (core.Store) and the prostasia-casta package (`casta`).

It lets the workbench open a prostasia-casta case folder (manifest.json + .txt files):

  casta.ingest.load_case        data-origin policy, page split, unreadable-file findings
  casta.verify.sanitize_document  C7 prompt-injection screen
  casta RuleBasedExtractor      candidate events (offline, no model)
  casta.verify.verify_candidate   C1-C5 controls
  casta.verify.detect_conflicts   C6 cross-document conflicts

and then hands every result to core.Store, so the workbench's own controls still
apply on top: the Source-Quote Gate re-checks every quote, the tagger sets origin,
and only a human decision moves an entry into the record.

Mapping of casta results onto the workbench:
  BLOCKED (C1/C2/C3)        -> quarantined, reason CASTA_<block_reason>
  ESCALATED flags (C4/C5)   -> warnings CASTA_<flag> that must be acknowledged to approve
  CONFLICTING_DATES (C6)    -> conflict flags (Conflicts tab)
  document findings         -> document warnings + audit log entries

Where prostasia-casta is found (first match wins):
  1. the casta_home argument, or the CASTA_HOME environment variable
  2. an importable `casta` package (e.g. after `pip install -e <prostasia-casta>`)
  3. a sibling folder next to this project: ../../prostasia-casta*/prostasia-casta
     or ../../prostasia-casta

Standard library only. Synthetic data only.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from core import Document as CoreDocument
from core import ValidationError

# doc_type text in a casta manifest -> workbench document class (first keyword match wins).
# A manifest entry may also give "doc_class" explicitly.
_CLASS_KEYWORDS = (
    ("intake", "intake_note"),
    ("client statement", "client_statement"),
    ("witness", "witness_statement"),
    ("insur", "insurer_correspondence"),
    ("court", "court_or_expert_filing"),
    ("expert", "court_or_expert_filing"),
    ("emergency", "medical_record"),
    ("medical", "medical_record"),
    ("care", "medical_record"),
    ("therapy", "medical_record"),
    ("consult", "medical_record"),
    ("radiology", "medical_record"),
    ("clinic note", "medical_record"),
)


# ----------------------------------------------------------- locating casta
def _looks_like_home(path: Path) -> bool:
    return (path / "casta" / "__init__.py").is_file()


def find_casta_home(casta_home: Optional[str] = None) -> Optional[Path]:
    """Return the prostasia-casta project folder, or None if only an installed package exists."""
    explicit = casta_home or os.environ.get("CASTA_HOME")
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if not _looks_like_home(p):
            raise ValidationError(f"{p} is not a prostasia-casta folder (no casta/__init__.py)",
                                  "CASTA_NOT_FOUND")
        return p
    here = Path(__file__).resolve().parent
    for base in (here.parent.parent, here.parent):
        for pattern in ("prostasia-casta*/prostasia-casta", "prostasia-casta*"):
            for p in sorted(base.glob(pattern)):
                if _looks_like_home(p):
                    return p
    return None


def load_casta(casta_home: Optional[str] = None):
    """Import the casta package. Returns (namespace of casta modules, home folder or None)."""
    home = find_casta_home(casta_home)
    if home is not None and str(home) not in sys.path:
        sys.path.insert(0, str(home))
    try:
        mods = {name: importlib.import_module(f"casta.{name}")
                for name in ("config", "errors", "ingest", "extract_rules", "verify", "models", "text")}
    except ImportError as exc:
        raise ValidationError(
            "prostasia-casta not found: set CASTA_HOME to its folder, or pip install -e it "
            f"({exc})", "CASTA_NOT_FOUND") from exc
    if home is None:  # installed package: its project folder is the parent of casta/
        cand = Path(mods["config"].__file__).resolve().parent.parent
        home = cand if (cand / "config").is_dir() else None
    return type("Casta", (), mods), home


def casta_config(casta, home: Optional[Path]):
    path = home / "config" / "casta.json" if home else None
    return casta.config.load_config(str(path) if path and path.is_file() else None)


def default_case_dir(casta_home: Optional[str] = None) -> Optional[Path]:
    try:
        home = find_casta_home(casta_home)
    except ValidationError:
        return None
    if home is None:
        return None
    p = home / "data" / "synthetic" / "case-001"
    return p if p.is_dir() else None


def case_id_of(case_dir) -> str:
    """Read the case id from a casta manifest (without processing anything)."""
    path = Path(case_dir) / "manifest.json"
    try:
        return str(json.loads(path.read_text(encoding="utf-8"))["case_id"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValidationError(f"Cannot read case id from {path}: {exc}", "MANIFEST_INVALID") from exc


def doc_class_for(entry: dict) -> str:
    from core import DOC_CLASSES
    explicit = entry.get("doc_class")
    if explicit in DOC_CLASSES:
        return explicit
    t = str(entry.get("doc_type", "")).casefold()
    for keyword, cls in _CLASS_KEYWORDS:
        if keyword in t:
            return cls
    return "other"


def pages_as_list(pages: dict) -> list:
    """casta pages {1: text, 2: text} -> workbench pages [text, text]; gaps become ''."""
    if not pages:
        return []
    return [pages.get(i, "") for i in range(1, max(pages) + 1)]


# ---------------------------------------------------------------- extractor
class CastaExtractor:
    """A core.Store extractor that runs the prostasia-casta per-document pipeline.

    Call it like any workbench extractor: extractor(core_document) -> result dict.
    Verified casta events are remembered (self.events) so cross-document
    conflicts (C6) can be found once every document has been processed.
    """

    def __init__(self, casta, cfg):
        self.casta, self.cfg = casta, cfg
        self.name = casta.extract_rules.RuleBasedExtractor.name
        self.events = []      # (core document_id, casta Event)
        self.findings = {}    # core document_id -> [casta Finding]

    def __call__(self, doc: CoreDocument) -> dict:
        c = self.casta
        cdoc = c.models.Document(doc.document_id, doc.filename, doc.doc_class, "synthetic",
                                 doc.sha256, {i: t for i, t in enumerate(doc.pages, 1)})
        clean, findings = c.verify.sanitize_document(cdoc)
        try:
            cands = c.extract_rules.RuleBasedExtractor().extract(clean)
        except c.errors.ExtractionError as exc:
            findings.append(c.models.Finding(doc.document_id, "EXTRACTION_FAILED", str(exc)))
            cands = []
        if not cands:
            findings.append(c.models.Finding(doc.document_id, "NO_DATED_EVENTS",
                                             "no dated events were found in this document"))
        self.findings[doc.document_id] = findings
        self.events = [(d, e) for d, e in self.events if d != doc.document_id]  # retry-safe

        candidates, checks = [], []
        for n, cand in enumerate(cands, 1):
            # verify against the ORIGINAL text, never the sanitized copy (as casta.pipeline does)
            ev = c.verify.verify_candidate(cand, cdoc, self.cfg, f"{doc.document_id}/EVT-{n:03d}")
            self.events.append((doc.document_id, ev))
            candidates.append({
                "event_description": ev.description, "quote": ev.quote, "page_no": ev.page,
                "date_text": ev.date_text or None, "date_start": ev.date_iso, "date_end": None,
                "date_precision": "day" if ev.date_iso else "unknown", "parties": []})
            if ev.status.value == "BLOCKED":
                checks.append({"quarantine": f"CASTA_{ev.block_reason}"})
            else:
                checks.append({"warnings": [f"CASTA_{f}" for f in ev.flags]})
        return {"model_run_id": f"CASTA-{self.name}-{self.cfg.digest()}",
                "candidates": candidates, "upstream_checks": checks}


# ------------------------------------------------------------------- import
@dataclass
class ImportReport:
    case_id: str
    matter_id: str
    documents: list = field(default_factory=list)   # (document_id, filename, status)
    skipped: list = field(default_factory=list)     # (filename, reason)
    findings: list = field(default_factory=list)    # "doc: KIND - detail"
    conflicts: list = field(default_factory=list)   # flag ids

    def summary(self) -> str:
        return (f"Imported {self.case_id} into {self.matter_id}: {len(self.documents)} documents, "
                f"{len(self.skipped)} skipped, {len(self.findings)} findings, "
                f"{len(self.conflicts)} conflict flags")


def _entry_for(store, document_id, ev):
    for e in store.entries.values():
        if e.document_id == document_id and e.page_no == ev.page and e.quote == ev.quote:
            return e
    return None


def import_case(store, user, matter_id, case_dir, casta_home=None) -> ImportReport:
    """Load a prostasia-casta case folder into the workbench matter `matter_id`.

    The user must be assigned to the matter (checked before any file is read).
    Re-importing the same case is safe: identical documents are skipped as duplicates.
    """
    store.check_access(user, matter_id)
    casta, home = load_casta(casta_home)
    cfg = casta_config(casta, home)
    case_dir = Path(case_dir)
    try:
        case_id, docs, findings = casta.ingest.load_case(case_dir, cfg)
        manifest = json.loads((case_dir / "manifest.json").read_text(encoding="utf-8"))
    except casta.errors.CastaError as exc:   # e.g. origin policy refusal: nothing is loaded
        store._log("case_import_refused", user, note=f"{case_dir.name}: {exc}")
        raise ValidationError(str(exc), "CASE_REFUSED") from exc
    classes = {m.get("doc_id"): doc_class_for(m) for m in manifest.get("documents", [])}

    report = ImportReport(case_id, matter_id)
    store._log("case_import_started", user,
               note=f"{case_id} from {case_dir.name} via prostasia-casta ({len(docs)} readable documents)")
    for f in findings:  # e.g. a manifest file that is missing or not UTF-8
        report.findings.append(f"{f.doc_id}: {f.kind} - {f.detail}")
        store._log("case_import_finding", "system", note=f"{f.doc_id}: {f.kind} - {f.detail}",
                   actor_type="rule")

    extractor = CastaExtractor(casta, cfg)
    for d in docs:
        try:
            core_doc = store.register_document(user, matter_id, Path(d.filename).name,
                                               classes.get(d.doc_id, "other"),
                                               pages_as_list(d.pages))
        except ValidationError as err:
            report.skipped.append((d.filename, f"{err.code}: {err}"))
            continue
        store.process_document(user, core_doc.document_id, extractor)
        for f in extractor.findings.get(core_doc.document_id, []):
            where = f" (page {f.page})" if f.page else ""
            core_doc.warnings.append(f"{f.kind}{where}: {f.detail}")
            report.findings.append(f"{d.doc_id}: {f.kind}{where} - {f.detail}")
            store._log("case_import_finding", "system",
                       note=f"{core_doc.document_id} ({d.doc_id}): {f.kind}{where}",
                       actor_type="rule")
        report.documents.append((core_doc.document_id, d.filename, core_doc.status))

    report.conflicts = flag_casta_conflicts(store, extractor)
    store._log("case_import_completed", user, note=report.summary())
    return report


def flag_casta_conflicts(store, extractor: CastaExtractor) -> list:
    """Run casta's C6 over every event the extractor has seen and open workbench flags."""
    events = [e for _, e in extractor.events]
    extractor.casta.verify.detect_conflicts(events, extractor.cfg)
    owner = {e.event_id: d for d, e in extractor.events}
    by_id = {e.event_id: e for e in events}
    flagged = []
    for d, ev in extractor.events:
        a = _entry_for(store, d, ev)
        for other_id in ev.conflict_with:
            b = _entry_for(store, owner[other_id], by_id[other_id])
            if a is None or b is None or a.review_state == "quarantined" or b.review_state == "quarantined":
                continue
            ta, tb = (extractor.casta.text.tokens(x.quote) for x in (ev, by_id[other_id]))
            score = len(ta & tb) / len(ta | tb) if ta | tb else 0.0
            f = store.flag_conflict(a.entry_id, b.entry_id, "date", score,
                                    f"prostasia-casta C6: {ev.date_iso} vs {by_id[other_id].date_iso}")
            if f:
                flagged.append(f.flag_id)
    return flagged
