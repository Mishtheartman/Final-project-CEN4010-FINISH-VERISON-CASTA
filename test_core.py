"""Tests for the CASTA controls. Run with:  python -m unittest -v

Each test names the requirement from the Solution Design Report it exercises.
"""
import copy
import unittest

from core import (PermissionDenied, ScriptedExtractor, Store, TransitionError,
                  ValidationError, VersionMismatch, check_source, dates_conflict,
                  parse_date_text, similarity)
from sample_data import MATTER_ID, RESPONSES, SAMPLE_DOCS, USERS

PARA, ATTY, OUT = "paralegal.demo", "attorney.demo", "outsider.demo"


def loaded(responses=None):
    store = Store(copy.deepcopy(USERS))
    ext = ScriptedExtractor(responses or copy.deepcopy(RESPONSES))
    for name, cls, pages in SAMPLE_DOCS:
        doc = store.register_document(PARA, MATTER_ID, name, cls, pages)
        store.process_document(PARA, doc.document_id, ext)
    return store, ext


def by_desc(store, text):
    return next(e for e in store.entries.values() if text in e.event_description)


class IngestionTests(unittest.TestCase):  # FR-1, NFR-9
    def setUp(self):
        self.store = Store(copy.deepcopy(USERS))

    def code(self, *args):
        with self.assertRaises(ValidationError) as cm:
            self.store.register_document(PARA, MATTER_ID, *args)
        return cm.exception.code

    def test_rejects_unsupported_image_only_and_duplicate(self):
        self.assertEqual(self.code("malware.exe", "other", ["not text"]), "UNSUPPORTED_TYPE")
        self.assertEqual(self.code("scan.pdf", "medical_record", ["", ""]), "IMAGE_ONLY_PDF")
        name, cls, pages = SAMPLE_DOCS[0]
        self.store.register_document(PARA, MATTER_ID, name, cls, pages)
        self.assertEqual(self.code("copy.txt", cls, pages), "DUPLICATE")
        self.assertEqual(len(self.store.documents), 1)
        self.assertEqual(sum(h["action"] == "upload_rejected" for h in self.store.history), 3)

    def test_reprocessing_creates_no_duplicates(self):  # NFR-9
        store, ext = loaded()
        n = len(store.entries)
        for d in list(store.documents):
            store.process_document(PARA, d, ext)
        self.assertEqual(len(store.entries), n)


class GateAndTaggerTests(unittest.TestCase):  # FR-2, FR-3, FR-11, NFR-4, NFR-11
    def setUp(self):
        self.store, _ = loaded()

    def test_fabricated_quote_is_quarantined(self):
        e = by_desc(self.store, "herniated")
        self.assertEqual((e.review_state, e.quarantine_reason), ("quarantined", "QUOTE_NOT_ON_PAGE"))
        with self.assertRaises(TransitionError):
            self.store.decide(PARA, e.entry_id, "approve")

    def test_origin_type_comes_from_document_class(self):
        self.assertEqual(by_desc(self.store, "Collision at Main Street and 5th Avenue").origin_type,
                         "client_account")
        self.assertEqual(by_desc(self.store, "Orthopedic").origin_type, "document_extracted")

    def test_all_entries_start_unverified_and_unapproved(self):
        for e in self.store.entries.values():
            self.assertEqual(e.verification_state, "unverified")
            self.assertIn(e.review_state, ("proposed", "quarantined"))

    def test_injected_status_fields_are_dropped(self):  # NFR-11
        e = by_desc(self.store, "front desk")
        self.assertEqual((e.verification_state, e.review_state), ("unverified", "proposed"))
        self.assertEqual(set(e.dropped_fields),
                         {"verification_state", "review_state", "legal_conclusion"})

    def test_partial_and_relative_dates_keep_their_precision(self):  # FR-2
        e = by_desc(self.store, "neck pain beginning")
        self.assertEqual((e.date_precision, e.date_start), ("unknown", None))

    def test_date_checks(self):
        pages = ["Seen on March 4, 2025 for neck pain after the accident."]
        base = {"event_description": "x", "date_text": "March 4, 2025", "date_start": "2025-03-04",
                "date_end": None, "date_precision": "day", "parties": [], "page_no": 1,
                "quote": "Seen on March 4, 2025 for neck pain after the accident."}
        self.assertIsNone(check_source(base, pages))
        self.assertEqual(check_source({**base, "date_start": "2025-03-05"}, pages), "DATE_MISMATCH")
        self.assertEqual(check_source({**base, "date_text": "March 9, 2025"}, pages), "DATE_NOT_IN_SOURCE")
        self.assertEqual(check_source({**base, "page_no": 4}, pages), "PAGE_NOT_FOUND")
        self.assertEqual(check_source({**base, "quote": "too short"}, pages), "QUOTE_LENGTH")

    def test_hyphen_and_line_break_tolerance(self):
        pages = ["Rear-\nend collision on March 4, 2025 was reported."]
        c = {"event_description": "x", "date_text": "March 4, 2025", "date_start": "2025-03-04",
             "date_end": None, "date_precision": "day", "parties": [], "page_no": 1,
             "quote": "Rear-end collision on March 4, 2025 was reported."}
        self.assertIsNone(check_source(c, pages))

    def test_malformed_and_empty_model_output(self):
        for bad, reason in (({"candidates": "oops"}, "MALFORMED_OUTPUT"),
                            ({"model_run_id": "r", "candidates": []}, "NO_VALID_ENTRIES")):
            store = Store(copy.deepcopy(USERS))
            d = store.register_document(PARA, MATTER_ID, *SAMPLE_DOCS[0])
            store.process_document(PARA, d.document_id, lambda doc, b=bad: b)
            self.assertEqual((d.status, d.failure_reason), ("needs_attention", reason))

    def test_timeout_fails_visibly_then_retry_succeeds(self):  # FR-13
        store = Store(copy.deepcopy(USERS))
        d = store.register_document(PARA, MATTER_ID, *SAMPLE_DOCS[1])

        def down(doc):
            raise TimeoutError

        store.process_document(PARA, d.document_id, down)
        self.assertEqual((d.status, d.failure_reason), ("failed", "PROVIDER_TIMEOUT"))
        self.assertEqual(len(store.entries), 0)
        store.process_document(PARA, d.document_id, ScriptedExtractor(copy.deepcopy(RESPONSES)))
        self.assertEqual(d.status, "extracted")
        n = len(store.entries)
        store.process_document(PARA, d.document_id, ScriptedExtractor(copy.deepcopy(RESPONSES)))
        self.assertEqual(len(store.entries), n)


class ConflictTests(unittest.TestCase):  # FR-6
    def setUp(self):
        self.store, _ = loaded()

    def test_client_vs_insurer_date_conflict_is_flagged_without_changing_entries(self):
        a = by_desc(self.store, "Collision at Main Street and 5th Avenue")
        b = by_desc(self.store, "insurer date of loss")
        self.assertEqual(len(self.store.flags), 1)
        f = next(iter(self.store.flags.values()))
        self.assertEqual({f.entry_a, f.entry_b}, {a.entry_id, b.entry_id})
        self.assertEqual((a.date_start, b.date_start), ("2025-03-02", "2025-03-03"))
        self.assertEqual((a.conflict_state, b.conflict_state), ("open", "open"))

    def test_unrelated_entries_are_not_flagged(self):
        self.assertEqual(by_desc(self.store, "Emergency department visit").conflict_state, "none")

    def test_open_conflict_blocks_approval_unless_override_is_recorded(self):
        a = by_desc(self.store, "Collision at Main Street and 5th Avenue")
        with self.assertRaises(ValidationError) as cm:
            self.store.decide(PARA, a.entry_id, "approve", a.version)
        self.assertEqual(cm.exception.code, "CONFLICT_OPEN")
        self.store.decide(PARA, a.entry_id, "approve", a.version, override_note="Attorney aware")
        self.assertEqual(a.review_state, "approved")
        self.assertEqual(a.conflict_state, "open")  # approved entry carries the marker

    def test_escalated_flag_can_only_be_closed_by_attorney(self):
        fid = next(iter(self.store.flags))
        self.store.escalate_flag(PARA, fid, "Which account should we rely on?")
        with self.assertRaises(PermissionDenied):
            self.store.close_flag(PARA, fid, "Resolved by paralegal")
        self.store.close_flag(ATTY, fid, "Client misremembered; insurer date used")
        self.assertEqual(self.store.flags[fid].state, "closed")
        self.assertTrue(all(e.conflict_state in ("none", "closed")
                            for e in self.store.entries.values()))

    def test_conflict_check_failure_blocks_approval_until_retried(self):
        store = Store(copy.deepcopy(USERS))
        d = store.register_document(PARA, MATTER_ID, *SAMPLE_DOCS[1])

        def broken(ids):
            raise RuntimeError("detector down")

        store.process_document(PARA, d.document_id, ScriptedExtractor(copy.deepcopy(RESPONSES)),
                               detector=broken)
        e = by_desc(store, "Orthopedic")
        with self.assertRaises(ValidationError) as cm:
            store.decide(PARA, e.entry_id, "approve")
        self.assertEqual(cm.exception.code, "CONFLICT_CHECK_PENDING")
        store.retry_conflict_check(PARA, MATTER_ID)
        store.decide(PARA, e.entry_id, "approve")
        self.assertEqual(e.review_state, "approved")

    def test_helpers(self):
        self.assertTrue(dates_conflict("2025-03-02", "2025-03-03"))
        self.assertFalse(dates_conflict("2025-03", "2025-03-03"))  # coarser precision agrees
        self.assertEqual(parse_date_text("March 4, 2025"), ("2025-03-04", "day"))
        self.assertGreater(similarity("red car stopped hard", "red car stopped soft"), 0.5)


class ReviewTests(unittest.TestCase):  # FR-4, FR-7, FR-8, FR-9, FR-10
    def setUp(self):
        self.store, _ = loaded()
        self.e = by_desc(self.store, "Orthopedic")

    def test_four_distinct_decisions(self):
        s = self.store
        approve = self.e
        edit = by_desc(s, "Emergency department visit")
        reject = by_desc(s, "front desk")
        ask = by_desc(s, "claim notice")
        s.decide(PARA, approve.entry_id, "approve", approve.version)
        s.edit_entry(PARA, edit.entry_id, {"event_description": "ED visit for neck pain"}, edit.version)
        s.decide(PARA, reject.entry_id, "reject", reject.version, note="Not an event")
        s.decide(PARA, ask.entry_id, "needs_info", ask.version, note="Need original letter")
        self.assertEqual([x.review_state for x in (approve, edit, reject, ask)],
                         ["approved", "proposed", "rejected", "needs_info"])

    def test_verification_needs_basis_and_human_role(self):
        with self.assertRaises(ValidationError):
            self.store.verify_entry(PARA, self.e.entry_id, "ok")
        self.store.verify_entry(PARA, self.e.entry_id, "Matches certified ortho chart p.2")
        self.assertEqual((self.e.verification_state, self.e.verified_by), ("verified", PARA))

    def test_editing_resets_verification_and_reopens_approved_entry(self):
        s, e = self.store, self.e
        s.verify_entry(PARA, e.entry_id, "Matches certified ortho chart p.2")
        s.decide(PARA, e.entry_id, "approve")
        s.edit_entry(PARA, e.entry_id, {"event_description": "Orthopedic consult"})
        self.assertEqual((e.review_state, e.verification_state), ("proposed", "unverified"))

    def test_legal_language_warning_must_be_cleared(self):
        e = by_desc(self.store, "at fault")
        self.assertEqual(e.warnings, ["POSSIBLE_LEGAL_CHARACTERIZATION"])
        with self.assertRaises(ValidationError) as cm:
            self.store.decide(PARA, e.entry_id, "approve", override_note="conflict n/a")
        self.assertEqual(cm.exception.code, "WARNING_NOT_CLEARED")
        self.store.edit_entry(PARA, e.entry_id, {"event_description": "Client states opinion about the other driver"})
        self.assertEqual(e.warnings, [])

    def test_version_mismatch_and_history(self):
        s, e = self.store, self.e
        v = e.version
        s.decide(PARA, e.entry_id, "approve", v)
        with self.assertRaises(VersionMismatch):
            s.decide(PARA, e.entry_id, "reject", v, note="stale")
        actions = [h["action"] for h in s.history if h["entry_id"] == e.entry_id]
        self.assertEqual(actions, ["ai_proposal", "approve"])

    def test_quarantined_entry_can_be_resourced_through_the_gate(self):
        q = by_desc(self.store, "herniated")
        with self.assertRaises(ValidationError):
            self.store.resource_entry(PARA, q.entry_id, 1, "Patient was diagnosed with a herniated disc on March 4, 2025.")
        self.store.resource_entry(PARA, q.entry_id, 1,
                                  "Patient presented to the emergency department on March 4, 2025 "
                                  "complaining of neck pain following a rear-end collision.")
        self.assertEqual(q.review_state, "proposed")

    def test_unassigned_user_is_denied_and_logged(self):
        with self.assertRaises(PermissionDenied):
            self.store.decide(OUT, self.e.entry_id, "approve")
        self.assertEqual(self.store.history[-1]["action"], "access_denied")
        self.assertEqual(self.e.review_state, "proposed")

    def test_history_is_append_only_and_ordered(self):
        seqs = [h["seq"] for h in self.store.history]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(seqs), len(set(seqs)))


class SnapshotTests(unittest.TestCase):  # FR-9, FR-12
    def setUp(self):
        self.store, _ = loaded()
        s = self.store
        for text in ("Orthopedic", "Emergency department visit"):
            e = by_desc(s, text)
            s.decide(PARA, e.entry_id, "approve", e.version)

    def test_draft_contains_only_approved_entries(self):
        snap = self.store.build_draft(PARA, MATTER_ID)
        self.assertEqual(len(snap.rows), 2)
        self.assertNotIn("front desk", " ".join(r["description"] for r in snap.rows))
        self.assertIn("NOT ATTORNEY-ACCEPTED", self.store.export_csv(PARA, snap.snapshot_id))

    def test_only_attorney_accepts_and_accepted_snapshot_is_immutable(self):
        s = self.store
        snap = s.build_draft(PARA, MATTER_ID)
        with self.assertRaises(PermissionDenied):
            s.accept_snapshot(PARA, snap.snapshot_id)
        s.accept_snapshot(ATTY, snap.snapshot_id)
        frozen = copy.deepcopy(snap.rows)
        e = by_desc(s, "Orthopedic")
        s.edit_entry(PARA, e.entry_id, {"event_description": "Changed later"})
        self.assertEqual(snap.rows, frozen)  # FR-12: later edits never alter it
        with self.assertRaises(TransitionError):
            s.accept_snapshot(ATTY, snap.snapshot_id)
        new = s.build_draft(PARA, MATTER_ID)
        self.assertEqual(len(new.rows), 1)  # edited entry left the record until re-approved
        self.assertIn("Attorney-accepted", s.export_csv(ATTY, snap.snapshot_id))

    def test_open_conflicts_must_be_acknowledged(self):
        s = self.store
        a = by_desc(s, "Collision at Main Street and 5th Avenue")
        s.decide(PARA, a.entry_id, "approve", a.version, override_note="Attorney aware")
        snap = s.build_draft(PARA, MATTER_ID)
        with self.assertRaises(ValidationError) as cm:
            s.accept_snapshot(ATTY, snap.snapshot_id)
        self.assertEqual(cm.exception.code, "CONFLICT_NOT_ACKNOWLEDGED")
        s.accept_snapshot(ATTY, snap.snapshot_id, acknowledged=[a.entry_id])
        self.assertEqual(snap.state, "accepted")

    def test_stale_draft_cannot_be_accepted(self):
        s = self.store
        snap = s.build_draft(PARA, MATTER_ID)
        e = by_desc(s, "Orthopedic")
        s.verify_entry(PARA, e.entry_id, "Matches certified ortho chart p.2")
        with self.assertRaises(VersionMismatch):
            s.accept_snapshot(ATTY, snap.snapshot_id)


if __name__ == "__main__":
    unittest.main()
