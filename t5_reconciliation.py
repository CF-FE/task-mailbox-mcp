"""Read the Worker summary through the existing authorized mailbox event feed."""

import json
import os
from pathlib import Path
import re
import stat
from time import time

from t5_routing import is_uuid

MAX_BYTES = 8192
MAX_AGE = 12 * 60
MAX_CURSOR = (1 << 63) - 1
SUMMARY_FIELDS = (
    "schema_version", "generated_at", "cursor", "has_more", "release", "invocation",
    "stages", "attention", "truncated", "mode",
)
STAGES = {"pending", "approved", "delivered", "signed", "matched", "review"}
JOB_ID = re.compile(r"t5-[A-Za-z0-9._:-]{1,125}\Z")
EVENT_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
RELEASE = re.compile(r"[0-9a-f]{7,64}\Z")
INVOCATION = re.compile(r"[0-9a-f]{32}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
RECEIPT_FIELDS = ("job_id", "event_id", "version", "result_hash")
EXCEPTION_FIELDS = ("project_id", "job_id", "kind")
COVERAGE_FIELDS = {"managed", "observe", "drain", "unmanaged"}


def _read(path: Path) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o640
                or info.st_uid != 0 or info.st_gid != os.getegid()):
            raise ValueError("summary owner or mode mismatch")
        body = stream.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("summary exceeds size limit")
    return json.loads(body)


def read_summary(path: Path, page: dict) -> dict:
    """Expose only fixed metadata from a fresh summary covering the drained page."""
    def unknown(reason):
        return {"status": "unknown", "reason": reason}

    try:
        record = _read(path)
    except OSError:
        return unknown("unavailable")
    except (ValueError, RecursionError):
        return unknown("invalid")

    def matches(value, pattern):
        return isinstance(value, str) and pattern.fullmatch(value) is not None

    if not isinstance(record, dict) or not all(key in record for key in SUMMARY_FIELDS):
        return unknown("invalid")
    cursor, stamp = record["cursor"], record["generated_at"]
    stages, attention = record["stages"], record["attention"]
    if (type(record["schema_version"]) is not int or record["schema_version"] != 1
            or type(cursor) is not int or not 0 <= cursor <= MAX_CURSOR
            or type(stamp) is not int or stamp <= 0
            or type(record["has_more"]) is not bool or type(record["truncated"]) is not bool
            or record["mode"] not in ("observe", "managed")
            or not matches(record["release"], RELEASE) or not matches(record["invocation"], INVOCATION)
            or not isinstance(stages, dict)
            or not all(key in STAGES and type(value) is int and 0 <= value <= MAX_CURSOR
                       for key, value in stages.items())
            or not isinstance(attention, list) or len(attention) > 20
            or not all(matches(job_id, JOB_ID) for job_id in attention)
            or len(set(attention)) != len(attention)):
        return unknown("invalid")

    latest = record.get("latest")
    if latest is not None:
        if (not isinstance(latest, dict) or not all(key in latest for key in RECEIPT_FIELDS)
                or not matches(latest["job_id"], JOB_ID) or not matches(latest["event_id"], EVENT_ID)
                or type(latest["version"]) is not int or not 1 <= latest["version"] <= MAX_CURSOR
                or not matches(latest["result_hash"], SHA256)):
            return unknown("invalid")
        latest = {key: latest[key] for key in RECEIPT_FIELDS}

    extra = {}
    if "exceptions" in record:
        exceptions = record["exceptions"]
        if (not isinstance(exceptions, list) or len(exceptions) > 20
                or not all(isinstance(item, dict) and is_uuid(item.get("project_id"))
                           and matches(item.get("job_id"), JOB_ID)
                           and item.get("kind") in ("decision", "coordinate", "review") for item in exceptions)):
            return unknown("invalid")
        extra["exceptions"] = [{key: item[key] for key in EXCEPTION_FIELDS} for item in exceptions]
    if "coverage" in record:
        coverage = record["coverage"]
        if (not isinstance(coverage, dict) or set(coverage) != COVERAGE_FIELDS
                or not all(type(value) is int and 0 <= value <= MAX_CURSOR for value in coverage.values())):
            return unknown("invalid")
        extra["coverage"] = coverage

    age = int(time()) - stamp
    if not 0 <= age <= MAX_AGE:
        return unknown("stale")
    if page["has_more"] or record["has_more"]:
        return unknown("incomplete")
    if cursor < page["next_cursor"]:
        return unknown("behind")
    summary = {"status": "current", **{key: record[key] for key in SUMMARY_FIELDS}, **extra}
    if "latest" in record:
        summary["latest"] = latest
    return summary
