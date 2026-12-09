import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

from t5_reconciliation import _read, read_summary


def fixture():
    return dict(schema_version=1, generated_at=1500, cursor=109, has_more=False,
                release="23607c29d606cdad", invocation="a" * 32, stages={"matched": 1},
                attention=["t5-example-01"], truncated=False, mode="observe",
                latest=dict(job_id="t5-example-01", event_id="event-example-01", version=1,
                            result_hash="a" * 64))


class ReconciliationTest(unittest.TestCase):
    def setUp(self):
        self.record = fixture()
        self.page = {"events": [], "has_more": False, "next_cursor": 109}
        self.now = self.enterContext(patch("t5_reconciliation.time", return_value=1500))
        self.path = Path("/fixture/summary.json")

    def read(self):
        with patch("t5_reconciliation._read", return_value=self.record):
            return read_summary(self.path, self.page)

    def test_only_whitelisted_metadata_is_exposed(self):
        expected = {"status": "current", **fixture()}
        self.record["raw_payload"] = "private"
        self.record["latest"]["source_body"] = "private"
        self.assertEqual(self.read(), expected)
        self.assertEqual(self.page, {"events": [], "has_more": False, "next_cursor": 109})

    def test_cross_project_summary_exposes_only_exceptions_and_coverage(self):
        exception = {"job_id": "t5-pilot", "project_id": str(UUID(int=1)), "kind": "decision"}
        self.record["exceptions"] = [{**exception, "scope": "private"}]
        self.record["coverage"] = dict(managed=4, observe=5, drain=1, unmanaged=8)
        self.record["attention"] = []
        result = self.read()
        self.assertEqual(result["exceptions"], [exception])
        self.assertEqual(result["coverage"], self.record["coverage"])
        self.assertEqual(result["attention"], [])
        self.record["exceptions"] *= 21
        self.assertEqual(self.read(), {"status": "unknown", "reason": "invalid"})

    def test_incomplete_or_behind(self):
        self.page["has_more"] = True
        self.assertEqual(self.read(), {"status": "unknown", "reason": "incomplete"})
        self.page["has_more"] = False
        self.record["has_more"] = True
        self.assertEqual(self.read(), {"status": "unknown", "reason": "incomplete"})
        self.record["has_more"] = False
        self.record["cursor"] = 108
        self.assertEqual(self.read(), {"status": "unknown", "reason": "behind"})

    def test_future_or_expired(self):
        self.now.return_value = 1499
        self.assertEqual(self.read(), {"status": "unknown", "reason": "stale"})
        self.now.return_value = 2221
        self.assertEqual(self.read(), {"status": "unknown", "reason": "stale"})
        self.now.return_value = 2220
        self.assertEqual(self.read()["status"], "current")

    def test_bad_types_and_hidden_text(self):
        for key, value in (("schema_version", True), ("has_more", 0), ("cursor", True),
                           ("stages", {"credentials": 1}), ("stages", {"review": True}),
                           ("latest", {"job_id": "t5-example-01"}),
                           ("attention", ["t5-example-01/private"]),
                           ("attention", [f"t5-example-{i}" for i in range(21)])):
            with self.subTest(key=key, value=value):
                self.record = fixture()
                self.record[key] = value
                self.assertEqual(self.read(), {"status": "unknown", "reason": "invalid"})

    def test_missing_path_and_symlink_cannot_bypass_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "summary"
            self.assertEqual(read_summary(path, self.page), {"status": "unknown", "reason": "unavailable"})
            target = path.with_name("target")
            target.write_text(json.dumps(fixture()))
            target.chmod(0o666)
            self.assertEqual(read_summary(target, self.page), {"status": "unknown", "reason": "invalid"})
            path.symlink_to(target)
            self.assertEqual(read_summary(path, self.page), {"status": "unknown", "reason": "unavailable"})

    @unittest.skipUnless(os.geteuid() == 0, "requires the production summary owner")
    def test_regular_root_owned_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "summary"
            path.write_text(json.dumps(fixture()))
            path.chmod(0o640)
            self.assertEqual(_read(path), fixture())
