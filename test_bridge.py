"""Tests for casta_bridge: the workbench opening a prostasia-casta case folder.

Skipped when prostasia-casta cannot be found (set CASTA_HOME to its folder).
Run with:  python -m unittest -v
"""
import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import casta_bridge as bridge
from core import PermissionDenied, Store, ValidationError
from sample_data import USERS

PARA, ATTY, OUT = "paralegal.demo", "attorney.demo", "outsider.demo"
CASE = bridge.default_case_dir()


def team_store(matter):
    store = Store(copy.deepcopy(USERS))
    for u in (PARA, ATTY):
        store.users[u]["matters"].add(matter)
    return store


@unittest.skipIf(CASE is None, "prostasia-casta not found; set CASTA_HOME")
class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.matter = bridge.case_id_of(CASE)
        self.store = team_store(self.matter)
        self.report = bridge.import_case(self.store, PARA, self.matter, CASE)
        self.entries = list(self.store.entries.values())

    def by_quote(self, text):
        return next(e for e in self.entries if text in e.quote)

    def test_case_loads_with_casta_counts(self):
        # same numbers as `python -m casta demo`: 18 candidates, 1 blocked, 3 findings
        self.assertEqual(self.matter, "SYN-2025-0001")
        self.assertEqual(len(self.entries), 18)
        self.assertEqual(len(self.report.documents), 9)
        self.assertEqual(len(self.report.findings), 3)
        self.assertTrue(all(e.matter_id == self.matter for e in self.entries))

    def test_blocked_event_is_quarantined(self):  # casta C2 -> workbench quarantine
        e = self.by_quote("at fault")
        self.assertEqual(e.review_state, "quarantined")
        self.assertEqual(e.quarantine_reason, "CASTA_OUT_OF_SCOPE")

    def test_escalation_flags_must_be_acknowledged(self):  # casta C4/C5 -> warnings
        e = self.by_quote("next Tuesday")
        self.assertIn("CASTA_RELATIVE_DATE", e.warnings)
        with self.assertRaises(ValidationError) as cm:
            self.store.decide(PARA, e.entry_id, "approve")
        self.assertEqual(cm.exception.code, "WARNING_NOT_CLEARED")

    def test_cross_document_conflict_is_flagged(self):  # casta C6 -> workbench flag
        self.assertEqual(len(self.report.conflicts), 1)
        f = self.store.flags[self.report.conflicts[0]]
        dates = {self.store.entries[x].date_start for x in (f.entry_a, f.entry_b)}
        self.assertEqual(dates, {"2025-04-09", "2025-04-10"})
        self.assertEqual(self.store.entries[f.entry_a].conflict_state, "open")

    def test_injection_and_missing_file_are_reported(self):
        text = " ".join(self.report.findings)
        self.assertIn("PROMPT_INJECTION", text)
        self.assertIn("UNREADABLE", text)
        self.assertFalse(any("IGNORE PREVIOUS" in e.quote for e in self.entries))

    def test_clean_entry_goes_through_review_and_snapshot(self):
        e = self.by_quote("Orthopedic consultation took place")
        self.assertEqual(e.origin_type, "document_extracted")
        self.store.decide(PARA, e.entry_id, "approve")
        snap = self.store.build_draft(PARA, self.matter)
        self.store.accept_snapshot(ATTY, snap.snapshot_id)
        self.assertIn("Orthopedic consultation", self.store.export_csv(ATTY, snap.snapshot_id))

    def test_reimport_is_idempotent(self):
        again = bridge.import_case(self.store, PARA, self.matter, CASE)
        self.assertEqual(again.documents, [])
        self.assertEqual(len(again.skipped), 9)
        self.assertEqual(len(self.store.entries), 18)

    def test_unassigned_user_is_denied_and_logged(self):
        with self.assertRaises(PermissionDenied):
            bridge.import_case(self.store, OUT, self.matter, CASE)
        self.assertEqual(self.store.history[-1]["action"], "access_denied")

    def test_origin_policy_refuses_whole_case(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            shutil.copytree(CASE, tmp / "case", dirs_exist_ok=True)
            m = json.loads((tmp / "case" / "manifest.json").read_text(encoding="utf-8"))
            m["documents"][0]["origin"] = "client-upload"
            (tmp / "case" / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
            store = team_store(self.matter)
            with self.assertRaises(ValidationError) as cm:
                bridge.import_case(store, PARA, self.matter, tmp / "case")
            self.assertEqual(cm.exception.code, "CASE_REFUSED")
            self.assertEqual(store.entries, {})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class UpstreamCheckTests(unittest.TestCase):  # core hook used by the bridge
    def test_upstream_checks_cannot_rescue_a_gate_failure(self):
        store = team_store("M-X")
        page = "Patient was seen in clinic on March 4, 2025 for neck pain."
        doc = store.register_document(PARA, "M-X", "a.txt", "medical_record", [page])
        bad = {"event_description": "Seen", "quote": "a quote that is not on the page",
               "page_no": 1, "date_text": None, "date_start": None, "date_end": None,
               "date_precision": "unknown", "parties": []}
        good = dict(bad, quote="Patient was seen in clinic on March 4, 2025")
        store.process_document(PARA, doc.document_id, lambda d: {
            "candidates": [bad, good],
            "upstream_checks": [{"warnings": []}, {"quarantine": "UPSTREAM_BLOCK"}]})
        states = sorted((e.quarantine_reason for e in store.entries.values()))
        self.assertEqual(states, ["QUOTE_NOT_ON_PAGE", "UPSTREAM_BLOCK"])


if __name__ == "__main__":
    unittest.main()
