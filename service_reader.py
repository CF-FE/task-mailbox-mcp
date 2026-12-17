"""Credential and project boundary for the Multica Mailbox reader."""

from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from http.client import HTTPConnection, HTTPException
import json
import os
import re
import socket
from uuid import UUID

from fastmcp.server.auth import AccessToken, TokenVerifier


SUBJECT = "service:multica-mailbox-reader"
TOOLS = frozenset(("whoami", "get_job"))
_SOCKET = "/run/multica-mailbox-project.sock"
_TOKEN = re.compile(r"tmbr-[0-9a-f]{64}")
_MAX_PROJECT_RESPONSE = 4096


class MailboxReaderToken(AccessToken):
    """Only the server-owned reader verifier can emit this token type."""


class MailboxReaderVerifier(TokenVerifier):
    def __init__(self, digest, *, resource, scopes):
        super().__init__(required_scopes=scopes)
        self.digest = digest
        self.resource = resource

    async def verify_token(self, token):
        if not _TOKEN.fullmatch(token) or not compare_digest(sha256(token.encode()).digest(), self.digest):
            return None
        return MailboxReaderToken(
            token=token, client_id=SUBJECT, subject=SUBJECT,
            scopes=self.required_scopes, resource=self.resource,
        )


class ProjectConnection(HTTPConnection):
    def __init__(self):
        super().__init__("localhost", timeout=3)

    def connect(self):
        peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            peer.settimeout(self.timeout)
            peer.connect(_SOCKET)
        except OSError:
            peer.close()
            raise
        self.sock = peer


def _canonical_uuid(value):
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _project_belongs_to_workspace(project_id, workspace_id):
    connection = ProjectConnection()
    try:
        connection.request("GET", f"/api/projects/{project_id}")
        with connection.getresponse() as response:
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                return False
            raw = response.read(_MAX_PROJECT_RESPONSE + 1)
        if len(raw) > _MAX_PROJECT_RESPONSE or response.length not in (0, None):
            return False
        project = json.loads(raw)
        return (isinstance(project, dict) and project.get("id") == project_id
                and project.get("workspace_id") == workspace_id)
    except (OSError, HTTPException, ValueError, RecursionError):
        return False
    finally:
        connection.close()


@dataclass(frozen=True)
class MailboxReaderScope:
    instance_id: str
    workspace_id: str
    recipient: str

    def permits_receipt(self, job):
        return self._matches(job, "cloud-dot")

    def permits(self, job):
        return self._matches(job, self.recipient)

    def _matches(self, job, recipient):
        payload = job.get("payload")
        if not isinstance(payload, dict):
            return False
        if (payload.get("recipient") != recipient
                or payload.get("report_route") != "task-mailbox:original-job"):
            return False
        target = payload.get("target")
        if (not isinstance(target, dict) or target.get("instance_id") != self.instance_id
                or target.get("workspace_id") != self.workspace_id):
            return False
        project_id = target.get("project_id")
        return _canonical_uuid(project_id) and _project_belongs_to_workspace(project_id, self.workspace_id)


def configured_reader(public, required_scopes):
    settings = tuple(os.getenv("TASK_MAILBOX_READER_" + key) for key in (
        "TOKEN_SHA256", "INSTANCE_ID", "WORKSPACE_ID", "RECIPIENT",
    ))
    if all(value is None for value in settings):
        return None, None
    digest, instance_id, workspace_id, recipient = settings
    if (not digest or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not instance_id or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", instance_id)
            or not _canonical_uuid(workspace_id) or not recipient
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_:-]{0,127}", recipient)):
        raise ValueError("complete the private Multica Mailbox reader configuration")
    verifier = MailboxReaderVerifier(bytes.fromhex(digest), resource=public + "/mcp", scopes=required_scopes)
    return verifier, MailboxReaderScope(instance_id, workspace_id, recipient)
