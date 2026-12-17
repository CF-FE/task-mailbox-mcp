"""Verify the Multica reader grant with loopback MCP and a private Unix socket."""

import asyncio
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import secrets
from socketserver import UnixStreamServer
import tempfile
from threading import Thread
from unittest.mock import patch
from uuid import uuid4

from smoke_mcp import read_http, run_http

from fastmcp import Client
from fastmcp.server.auth import MultiAuth
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

from mailbox_store import Store, _hash, _json
from server import PublicPrefix, create_server
from service_reader import MailboxReaderScope, MailboxReaderVerifier, SUBJECT


@contextmanager
def projects(path, project_workspaces):
    class ProjectHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            project_id = self.path.removeprefix("/api/projects/")
            workspace_id = project_workspaces.get(project_id)
            if workspace_id is None:
                self.send_error(404)
                return
            content = json.dumps({"id": project_id, "workspace_id": workspace_id}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    with UnixStreamServer(str(path), ProjectHandler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with patch("service_reader._SOCKET", str(path)):
                yield
        finally:
            server.shutdown()
            worker.join()


async def smoke(directory):
    workspace, other_workspace = str(uuid4()), str(uuid4())
    known_project, new_project, other_project = (str(uuid4()) for _ in range(3))
    scope = MailboxReaderScope("test-instance", workspace, "test-coordinator")
    token = "tmbr-" + secrets.token_hex(32)
    oauth = StaticTokenVerifier(tokens={
        "owner-token": {"client_id": "test-owner", "scopes": [], "login": "test-owner", "sub": "test-owner"},
        "other-token": {"client_id": "other", "scopes": [], "login": "other"},
    })
    auth = MultiAuth(server=oauth, verifiers=MailboxReaderVerifier(
        sha256(token.encode()).digest(), resource="https://example.invalid/mailbox/mcp", scopes=[]))
    store = Store(directory / "mailbox.sqlite3")
    server = create_server(store, auth, "test-owner", reader_scope=scope,
                           t5_summary_path=directory / "worker-summary.json")
    app = PublicPrefix(server.http_app(path="/mcp", stateless_http=True, json_response=True), "/mailbox")
    for job_id, project_id, changes, recipient, route in (
        ("current", known_project, {}, scope.recipient, "task-mailbox:original-job"),
        ("new-project", new_project, {}, scope.recipient, "task-mailbox:original-job"),
        ("foreign-project", other_project, {}, scope.recipient, "task-mailbox:original-job"),
        ("missing-project", None, {}, scope.recipient, "task-mailbox:original-job"),
        ("noncanonical-project", known_project.upper(), {}, scope.recipient, "task-mailbox:original-job"),
        ("unknown-project", str(uuid4()), {}, scope.recipient, "task-mailbox:original-job"),
        ("other-workspace", known_project, {"workspace_id": other_workspace}, scope.recipient, "task-mailbox:original-job"),
        ("other-instance", known_project, {"instance_id": "other"}, scope.recipient, "task-mailbox:original-job"),
        ("other-recipient", known_project, {}, "other", "task-mailbox:original-job"),
        ("other-route", known_project, {}, scope.recipient, "other:route"),
    ):
        target = {"instance_id": scope.instance_id, "workspace_id": workspace, **changes}
        if project_id is not None:
            target["project_id"] = project_id
        payload = {
            "schema_version": 1, "origin_task_id": "test", "sender": "test",
            "recipient": recipient, "report_route": route, "target": target, "content": job_id,
        }
        store.submit_job(job_id, payload, _hash(_json(payload)))

    project_workspaces = {known_project: workspace, other_project: other_workspace}

    async def check(origin):
        url = origin + "/mailbox/mcp"
        status, _, _ = await asyncio.to_thread(read_http, url, True)
        assert status == 401
        with projects(directory / "projects.sock", project_workspaces):
            async with Client(url, auth=token) as reader:
                assert {tool.name for tool in await reader.list_tools()} == {"whoami", "get_job"}
                identity = (await reader.call_tool("whoami")).data
                assert identity == {"subject": SUBJECT, "service": "task-mailbox", "execution_enabled": False}
                current = (await reader.call_tool("get_job", {"job_id": "current"})).data
                assert current == store.get_job("current")
                missing = (await reader.call_tool("get_job", {"job_id": "missing"}, raise_on_error=False))
                for job_id in ("new-project", "foreign-project", "missing-project", "noncanonical-project",
                               "unknown-project", "other-workspace", "other-instance", "other-recipient",
                               "other-route"):
                    denied = await reader.call_tool("get_job", {"job_id": job_id}, raise_on_error=False)
                    assert denied.is_error and denied.content == missing.content

                project_workspaces[new_project] = workspace
                received = (await reader.call_tool("get_job", {"job_id": "new-project"})).data
                assert received == store.get_job("new-project")

                for tool, arguments in (
                    ("get_result", {"job_id": "current"}),
                    ("list_events", {}),
                    ("list_events", {"recipient": "cloud-dot"}),
                    ("mailbox_usage", {}),
                    ("request_cancel", {"job_id": "current", "event_id": "must-not-cancel"}),
                    ("publish_result", {"job_id": "current", "event_id": "must-not-report",
                                        "status": "REPORTED_COMPLETED", "result": {}}),
                ):
                    denied = await reader.call_tool(tool, arguments, raise_on_error=False)
                    assert denied.is_error and "AUTHORIZATION_DENIED" in denied.content[0].text
                assert store.get_job("current") == current
            async with Client(url, auth="owner-token") as owner:
                assert len(await owner.list_tools()) == 9
                owner_job = (await owner.call_tool("get_job", {"job_id": "foreign-project"})).data
                assert not owner_job.pop("report_check")["can_report_as_assigned_recipient"]
                assert owner_job == store.get_job("foreign-project")
            async with Client(url, auth="other-token") as other:
                denied = await other.call_tool("get_job", {"job_id": "current"}, raise_on_error=False)
                assert denied.is_error and "AUTHORIZATION_DENIED" in denied.content[0].text
        async with Client(url, auth=token) as reader:
            denied = await reader.call_tool("get_job", {"job_id": "current"}, raise_on_error=False)
            assert denied.is_error and denied.content == missing.content

    await run_http(app, check)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(smoke(Path(directory)))
    print("PASS workspace reader: exact identity, strict tools, project scope, new project, fail-closed, OAuth regression")
