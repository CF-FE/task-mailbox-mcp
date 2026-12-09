"""Read per-job routing with the same lock the routing operator holds to cut over."""

from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
import fcntl
import json
import os
import stat
import time
from uuid import UUID

from mailbox_store import IDENTIFIER, MAX_SQLITE_INTEGER, SHA256, _client_event_id, _hash, _json
from t5_writer_policy import JOB_ID


TARGET_FIELDS = ("instance_id", "workspace_id", "project_id", "issue_id", "thread_id", "parent_id",
                 "target_type", "target_id")
BINDING_FIELDS = {*TARGET_FIELDS, "schema_version", "job_id", "payload_hash", "request_id", "approval_id",
                  "mode", "generation", "fingerprint", "event_id", "action", "version", "endpoint"}
MAX_BYTES = 8192


class RoutingUnavailable(Exception):
    """The caller must hold the write and reconcile upstream."""


def is_uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def _short_text(value):
    return isinstance(value, str) and 1 <= len(value) <= 128 and bool(value.strip()) and value.isprintable()


def _matches(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def parse_binding(raw, job_id):
    def unique_keys(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("duplicate binding field")
        return fields

    binding = json.loads(raw, object_pairs_hook=unique_keys)
    if (not isinstance(binding, dict) or set(binding) != BINDING_FIELDS
            or type(binding["schema_version"]) is not int or binding["schema_version"] != 2
            or binding["job_id"] != job_id or not _matches(job_id, JOB_ID)
            or not all(_matches(binding[name], SHA256) for name in ("payload_hash", "fingerprint"))
            or not all(is_uuid(binding[name]) for name in (
                "workspace_id", "project_id", "issue_id", "thread_id", "parent_id", "target_id", "request_id"))
            or not all(_matches(binding[name], IDENTIFIER) for name in ("instance_id", "approval_id"))
            or binding["target_type"] not in ("agent", "member")
            or binding["mode"] not in ("prepared", "managed", "drain", "returned")
            or type(binding["generation"]) is not int or not 1 <= binding["generation"] <= MAX_SQLITE_INTEGER
            or binding["endpoint"] not in ("delivered", "accepted", "result")
            or not all(_short_text(binding[name]) for name in ("action", "version"))):
        raise ValueError("invalid job binding")
    _client_event_id(binding["event_id"])
    return binding


def _open_root_owned(stack, path, *, directory=False, dir_fd=None):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags | (os.O_DIRECTORY if directory else 0), dir_fd=dir_fd)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    mode = stat.S_IMODE(info.st_mode)
    safe_mode = not mode & 0o022 if directory else mode == 0o644
    if (not expected_type(info.st_mode) or not safe_mode
            or info.st_uid != 0 or info.st_gid != 0):
        raise ValueError("unexpected routing permissions")
    return fd


@contextmanager
def hold_binding(root, job_id=None, *, publishing=False):
    """Hold LOCK_SH from binding lookup to the end of the protected operation."""
    with ExitStack() as stack:
        try:
            root_fd = _open_root_owned(stack, root, directory=True)
            lock_fd = _open_root_owned(stack, "routing.lock", dir_fd=root_fd)
            fcntl.flock(lock_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            folder_fd = _open_root_owned(stack, "bindings", directory=True, dir_fd=root_fd)
            binding = None
            if job_id is not None:
                try:
                    fd = _open_root_owned(stack, _hash(job_id) + ".json", dir_fd=folder_fd)
                except FileNotFoundError:
                    pass
                else:
                    with os.fdopen(os.dup(fd), "rb") as stream:
                        raw = stream.read(MAX_BYTES + 1)
                    if len(raw) > MAX_BYTES:
                        raise ValueError("job binding exceeds size limit")
                    binding = parse_binding(raw, job_id)
                    if (publishing and binding["mode"] in ("managed", "drain")
                            and binding["action"] == "business.approval-relay"):
                        fd = _open_root_owned(stack, "authority.json", dir_fd=root_fd)
                        with os.fdopen(os.dup(fd), "rb") as stream:
                            check_report_grant(json.loads(stream.read(1048577)), binding)
        except (OSError, ValueError, RecursionError):
            raise RoutingUnavailable("unable to verify the job routing") from None
        yield binding


def check_report_grant(authority, binding):
    """Recheck the report right under the routing lock through SQLite commit."""
    try:
        item = authority["projects"][binding["project_id"]]
        workspace_fields = {"delegation_id", "eligible_after", "active_jobs", "report_enabled", "relay_enabled"}
        if workspace_fields.intersection(item):
            if not (item["source"] == "workspace" and isinstance(item["delegation_id"], str)
                    and item["delegation_id"].strip() and type(item["relay_enabled"]) is bool
                    and item["report_enabled"] is True and isinstance(item["active_jobs"], list)
                    and binding["job_id"] in item["active_jobs"]
                    and datetime.fromisoformat(item["eligible_after"]) < datetime.now(timezone.utc)):
                raise RoutingUnavailable("workspace report unavailable")
        if (authority["schema_version"] == 1 and type(authority["expires_at"]) is int
                and authority["expires_at"] > time.time() and item["recipient"] == "cloud-dot"
                and item["source"] in ("workspace", "explicit")
                and all(item[k] == binding[k] for k in ("instance_id", "workspace_id", "project_id"))
                and item["actions"][binding["action"]]["endpoint"] == binding["endpoint"] == "accepted"):
            return
    except (KeyError, TypeError, ValueError):
        pass
    raise RoutingUnavailable("report grant unavailable")


def matches_job(binding, job):
    payload = job["payload"]
    target = payload["target"]
    return (binding["job_id"] == job["job_id"] and binding["payload_hash"] == job["payload_hash"]
            and payload.get("recipient") == "cloud-dot"
            and payload.get("report_route") == "task-mailbox:original-job"
            and payload.get("request_id") == binding["approval_id"]
            and payload.get("origin_task_id") == binding["issue_id"]
            and all(target.get(name) == binding[name] for name in TARGET_FIELDS)
            and all(payload.get(name) == binding[name] for name in ("action", "version"))
            and payload.get("endpoint", "accepted") == binding["endpoint"])


def matches_result(binding, event_id, result):
    return event_id == binding["event_id"] and all(result.get(field) == binding[source] for field, source in (
        ("source_job_payload_sha256", "payload_hash"), ("request_id", "approval_id"),
        ("handoff_id", "request_id"), ("issue_id", "issue_id"), ("action", "action"), ("version", "version")))


def binding_receipt(binding):
    return {"job_id": binding["job_id"], "generation": binding["generation"], "mode": binding["mode"],
            "sha256": _hash(_json(binding))}
