import fcntl
import json
import os
from pathlib import Path
import tempfile
import unittest
from uuid import UUID

from mailbox_store import _hash, _json
from t5_routing import TARGET_FIELDS, RoutingUnavailable, binding_receipt, hold_binding, matches_job, matches_result, parse_binding


def fixture(job_id="t5-fixture", base=10):
    binding = dict(zip(("workspace_id", "project_id", "issue_id", "thread_id", "parent_id", "target_id",
                        "request_id"), (str(UUID(int=base+n)) for n in range(7))))
    binding.update(schema_version=2, job_id=job_id, instance_id="workspace-test", target_type="agent",
                   approval_id="test-approval", mode="prepared", generation=1, fingerprint="b" * 64,
                   event_id=f"test-result-{base}", action="3 验证", version="1.1", endpoint="result")
    payload = dict(schema_version=1, sender="author", recipient="cloud-dot", report_route="task-mailbox:original-job",
                   content="Fixture", origin_task_id=binding["issue_id"], request_id=binding["approval_id"],
                   target={field: binding[field] for field in TARGET_FIELDS},
                   **{field: binding[field] for field in ("action", "version", "endpoint")})
    binding["payload_hash"] = _hash(_json(payload))
    result = dict(source_job_payload_sha256=binding["payload_hash"], request_id=binding["approval_id"],
                  handoff_id=binding["request_id"], issue_id=binding["issue_id"], action=binding["action"],
                  version=binding["version"])
    return binding, payload, result


def create_root(path):
    path.mkdir()
    path.chmod(0o750)
    lock = path / "routing.lock"
    lock.touch()
    lock.chmod(0o644)
    (path / "bindings").mkdir()
    (path / "bindings").chmod(0o750)
    return lock


def save_binding(path, binding):
    with (path / "routing.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        next_file = path / "temp-binding"
        next_file.write_text(_json(binding))
        next_file.chmod(0o644)
        dest = path / "bindings" / (_hash(binding["job_id"]) + ".json")
        os.replace(next_file, dest)
    return dest


class RoutingTest(unittest.TestCase):
    def test_contract_and_scope(self):
        binding, payload, result = fixture()
        job = dict(job_id=binding["job_id"], payload_hash=binding["payload_hash"], payload=payload)
        self.assertEqual(parse_binding(_json(binding), job["job_id"]), binding)
        self.assertEqual(binding_receipt(binding)["sha256"], _hash(_json(binding)))
        self.assertTrue(matches_job(binding, job))
        self.assertTrue(matches_result(binding, binding["event_id"], result))
        self.assertFalse(matches_result(binding, "changed-event", result))
        self.assertFalse(matches_result(binding, binding["event_id"], {**result, "request_id": "other-approval"}))
        payload["target"]["issue_id"] = str(UUID(int=42))
        self.assertFalse(matches_job(binding, job))

    def test_malformed_binding_fails_closed(self):
        binding, _, _ = fixture()
        for key, value in (("generation", True), ("mode", "unknown"), ("job_id", "t5-foreign"),
                           ("event_id", "submitted:fake"), ("action", "line\nbreak"),
                           ("approval_id", []), ("workspace_id", "wrong"), ("endpoint", "wrong")):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    parse_binding(json.dumps({**binding, key: value}), binding["job_id"])
        with self.assertRaises(ValueError):
            parse_binding(_json(binding)[:-1] + ',"mode":"managed"}', binding["job_id"])

    @unittest.skipUnless(os.getuid() == 0 and os.getgid() == 0, "requires root-owned deployed fixtures")
    def test_file_lock_and_invalid_file(self):
        binding, _, _ = fixture()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "routing"
            lock = create_root(path)
            with hold_binding(path, binding["job_id"]) as missing:
                self.assertIsNone(missing)
            dest = save_binding(path, binding)
            with hold_binding(path, binding["job_id"]) as current:
                self.assertEqual(current, binding)
                with lock.open("rb") as other, self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with lock.open("rb") as other:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(RoutingUnavailable), hold_binding(path, binding["job_id"]):
                    self.fail("exclusive lock bypass")
            dest.chmod(0o666)
            with self.assertRaises(RoutingUnavailable), hold_binding(path, binding["job_id"]):
                self.fail("writable binding bypass")
            dest.unlink()
            dest.symlink_to(lock)
            with self.assertRaises(RoutingUnavailable), hold_binding(path, binding["job_id"]):
                self.fail("symlink bypass")


class ReportAuthorityTest(unittest.TestCase):
    def test_report_revoked_after_delivery(self):
        from t5_routing import check_report_grant
        import time
        binding, _, _ = fixture()
        binding.update(action="business.approval-relay", endpoint="accepted", mode="managed")
        grant = {k:binding[k] for k in ("instance_id","workspace_id","project_id")}
        grant.update(source="explicit", recipient="cloud-dot", actions={binding["action"]:{"endpoint":"accepted"}})
        authority = dict(schema_version=1, expires_at=int(time.time())+300, projects={binding["project_id"]:grant})
        check_report_grant(authority, binding)
        for bad in (dict(authority,projects={}),dict(authority,expires_at=0),{},
                    dict(authority,projects={binding["project_id"]:dict(grant,workspace_id="other")})):
            with self.assertRaises(RoutingUnavailable):
                check_report_grant(bad,binding)

    @unittest.skipUnless(os.getuid()==0 and os.getgid()==0, "requires root-owned deployed fixtures")
    def test_original_read_survives_loss_of_report_right(self):
        binding, _, _ = fixture()
        binding.update(action="business.approval-relay",endpoint="accepted",mode="drain")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)/"registry"
            create_root(root)
            save_binding(root,binding)
            with hold_binding(root,binding["job_id"]) as saved:
                self.assertEqual(saved,binding)
            with self.assertRaises(RoutingUnavailable):
                with hold_binding(root,binding["job_id"],publishing=True):
                    self.fail("no live grant")

    def test_workspace_report_requires_live_job_and_separate_report_right(self):
        from t5_routing import check_report_grant
        import time
        binding, _, _ = fixture()
        binding.update(action="business.approval-relay", endpoint="accepted", mode="drain")
        grant = {k: binding[k] for k in ("instance_id","workspace_id","project_id")}
        grant.update(source="workspace", recipient="cloud-dot", actions={binding["action"]:{"endpoint":"accepted"}},
                     eligible_after="2026-01-01T00:00:00Z", delegation_id="test", relay_enabled=False,
                     report_enabled=True, active_jobs=[binding["job_id"]])
        def check(item):
            check_report_grant(dict(schema_version=1, expires_at=int(time.time())+300,
                                    projects={binding["project_id"]:item}),binding)
        check(grant)
        for bad in (dict(report_enabled=False),dict(active_jobs=["foreign"]),dict(delegation_id=""),
                    dict(eligible_after="invalid"),dict(eligible_after="2099-01-01T00:00:00Z")):
            with self.assertRaises(RoutingUnavailable):
                check({**grant,**bad})
