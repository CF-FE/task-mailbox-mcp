"""Loopback DCR and signed access JWTs with the same simulated GitHub account."""

import asyncio
import json
from pathlib import Path
import tempfile
from time import time
from urllib.request import Request, urlopen
from uuid import uuid4

from smoke_mcp import run_http
from fastmcp import Client
from fastmcp.server.auth.oauth_proxy.models import JTIMapping, UpstreamTokenSet
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from key_value.aio.stores.memory import MemoryStore

from mailbox_store import Store, _hash, _json
from server import MailboxGitHubProvider, PublicPrefix, create_server
from t5_writer_policy import WriterPolicy


async def register(origin, name):
    body = json.dumps({"client_name": name, "redirect_uris": ["http://127.0.0.1:19001/callback"],
                       "token_endpoint_auth_method": "none", "grant_types": ["authorization_code"],
                       "response_types": ["code"], "scope": "read:user"}).encode()

    def post():
        request = Request(origin + "/mailbox/register", data=body,
                          headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=5) as response:
            assert response.status == 201
            return json.load(response)["client_id"]

    return await asyncio.to_thread(post)


async def mint_token(auth, client_id):
    assert (await auth.get_client(client_id)).client_id == client_id
    now, jti, upstream_id = time(), str(uuid4()), str(uuid4())
    await auth._upstream_token_store.put(key=upstream_id, value=UpstreamTokenSet(
        upstream_token_id=upstream_id, access_token="simulate-one-account", refresh_token=None,
        refresh_token_expires_at=None, expires_at=now + 600, token_type="Bearer", scope="read:user",
        client_id=client_id, created_at=now), ttl=600)
    await auth._jti_mapping_store.put(key=jti, value=JTIMapping(jti=jti, upstream_token_id=upstream_id,
                                                               created_at=now), ttl=600)
    return auth.jwt_issuer.issue_access_token(client_id, ["read:user"], jti)


async def check_writer(directory):
    store = Store(directory / "managed-writer.sqlite3")
    managed_id = "t5-managed-job"
    other_id = "t5-unmanaged-job"
    payload = {"schema_version": 1, "origin_task_id": "origin-test", "sender": "mac-work",
               "recipient": "cloud-dot", "report_route": "task-mailbox:original-job",
               "target": {"test": "fixture"}, "content": "test fixture"}
    for job_id in (managed_id, other_id):
        store.submit_job(job_id, payload, _hash(_json(payload)))
    issuer = "https://example.invalid/mailbox"
    auth = MailboxGitHubProvider(client_id="mock-github", client_secret="mock-github-secret",
                                 base_url=issuer, required_scopes=["read:user"],
                                 jwt_signing_key="a" * 64, client_storage=MemoryStore())
    auth._token_validator = StaticTokenVerifier(tokens={"simulate-one-account": {
        "client_id": "1777", "sub": "1777", "login": "test-owner", "scopes": ["read:user"]}})
    registered = {}
    original = create_server(store, auth, "test-owner")

    async def enroll(origin):
        for name in ("old", "worker"):
            client_id = await register(origin, name)
            registered[name] = (client_id, await mint_token(auth, client_id))

    await run_http(PublicPrefix(original.http_app(path="/mcp", stateless_http=True,
                                                  json_response=True), "/mailbox"), enroll)
    old_client, old_token = registered["old"]
    worker_client, worker_token = registered["worker"]
    assert old_client != worker_client
    server = create_server(store, auth, "test-owner", t5_writer=WriterPolicy(managed_id, worker_client))

    async def check(origin):
        result_args = {"job_id": managed_id, "event_id": "same-stable-event",
                       "status": "REPORTED_COMPLETED", "result": {"oauth_client_id": worker_client}}
        async with Client(origin + "/mailbox/mcp", auth=old_token) as old:
            ident = (await old.call_tool("whoami")).data
            assert (ident["subject"], ident["oauth_client_id"]) == ("1777", old_client)
            assert "t5_writer_job_id" not in ident
            async def check_route(job_id):
                return (await old.call_tool("get_job", {"job_id": job_id})).data["report_check"]
            assert (await check_route(managed_id))["reason"] == "worker_reserved"
            assert (await check_route(other_id))["can_report_as_assigned_recipient"]
            error = await old.call_tool("publish_result", result_args, raise_on_error=False)
            assert error.is_error and "AUTHORIZATION_DENIED" in error.content[0].text
            assert store.get_job(managed_id)["latest_result_version"] == 0
            other = (await old.call_tool("publish_result", {**result_args, "job_id": other_id,
                                                            "event_id": "unmanaged-event"})).data
            assert other["version"] == 1
            assert (await check_route(other_id))["reason"] == "check_existing_result"
        async with Client(origin + "/mailbox/mcp", auth=worker_token) as worker:
            ident = (await worker.call_tool("whoami")).data
            assert (ident["subject"], ident["oauth_client_id"]) == ("1777", worker_client)
            assert ident["t5_writer_job_id"] == managed_id
            assert {tool.name for tool in await worker.list_tools()} == {
                "whoami", "get_job", "get_result", "list_events", "mailbox_usage", "publish_result"}
            for operation, args in (
                ("publish_result", {**result_args, "job_id": other_id, "event_id": "deny-other-result"}),
                ("submit_job", {"job_id": "deny-submit", "payload": payload, "payload_hash": _hash(_json(payload))}),
                ("request_cancel", {"job_id": managed_id, "event_id": "deny-cancel"}),
                ("ack_result_read", {"job_id": other_id, "event_id": "deny-ack", "version": 1,
                                     "result_hash": other["result_hash"]}),
            ):
                denied = await worker.call_tool(operation, args, raise_on_error=False)
                assert denied.is_error and "AUTHORIZATION_DENIED" in denied.content[0].text
            first = (await worker.call_tool("publish_result", result_args)).data
            second = (await worker.call_tool("publish_result", result_args)).data
            assert first == second == store.get_result(managed_id)
            assert first["version"] == 1
        async with Client(origin + "/mailbox/mcp", auth=old_token) as old:
            denied = await old.call_tool("publish_result", result_args, raise_on_error=False)
            assert denied.is_error and "AUTHORIZATION_DENIED" in denied.content[0].text
            assert (await old.call_tool("get_result", {"job_id": managed_id})).data == first

    await run_http(PublicPrefix(server.http_app(path="/mcp", stateless_http=True,
                                                json_response=True), "/mailbox"), check)

    paused = create_server(store, auth, "test-owner", t5_writer=WriterPolicy(None, worker_client))

    async def check_paused(origin):
        result_args = {"job_id": managed_id, "event_id": "same-stable-event", "status": "REPORTED_COMPLETED",
                       "result": {"oauth_client_id": worker_client}}
        async with Client(origin + "/mailbox/mcp", auth=worker_token) as worker:
            assert (await worker.call_tool("whoami")).data["t5_writer_job_id"] is None
            denied = await worker.call_tool("publish_result", result_args, raise_on_error=False)
            assert denied.is_error and "AUTHORIZATION_DENIED" in denied.content[0].text
        async with Client(origin + "/mailbox/mcp", auth=old_token) as old:
            retry = (await old.call_tool("publish_result", result_args)).data
            assert retry["version"] == 1 == store.get_job(managed_id)["latest_result_version"]

    await run_http(PublicPrefix(paused.http_app(path="/mcp", stateless_http=True,
                                                json_response=True), "/mailbox"), check_paused)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(check_writer(Path(directory)))
    print("PASS: two actual DCR client IDs, identical simulated GitHub account, late writer denied, "
          "managed result idempotent, original reads and unrelated writer preserved")
