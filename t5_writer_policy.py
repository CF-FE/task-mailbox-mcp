"""Load the single managed result writer from a root-owned policy file."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat


DEFAULT_PATH = Path("/etc/task-mailbox/t5-writer.json")
MAX_BYTES = 2048
JOB_ID = re.compile(r"t5-[A-Za-z0-9._:-]{1,125}\Z")
CLIENT_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")


@dataclass(frozen=True)
class WriterPolicy:
    job_id: str | None
    client_id: str


def load_writer_policy(path=DEFAULT_PATH):
    """An absent file leaves all jobs on the original authorization path."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError("T5 writer policy unavailable") from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o640
                or info.st_uid != 0 or info.st_gid != os.getegid()):
            raise ValueError("T5 writer policy owner or mode mismatch")
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("T5 writer policy exceeds size limit")

    def reject_duplicates(pairs):
        mapping = dict(pairs)
        if len(pairs) != len(mapping):
            raise ValueError("T5 writer policy has duplicate fields")
        return mapping

    try:
        data = json.loads(raw, object_pairs_hook=reject_duplicates)
    except (ValueError, RecursionError):
        raise ValueError("invalid T5 writer policy") from None
    if (not isinstance(data, dict) or set(data) != {"schema_version", "job_id", "client_id"}
            or type(data["schema_version"]) is not int or data["schema_version"] != 1
            or (data["job_id"] is not None
                and (not isinstance(data["job_id"], str) or not JOB_ID.fullmatch(data["job_id"])))
            or not isinstance(data["client_id"], str) or not CLIENT_ID.fullmatch(data["client_id"])):
        raise ValueError("invalid T5 writer policy")
    return WriterPolicy(data["job_id"], data["client_id"])
