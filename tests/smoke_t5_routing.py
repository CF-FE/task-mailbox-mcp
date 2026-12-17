"""Exercise live file changes through isolated signed OAuth and MCP connections."""

import asyncio
import fcntl
from pathlib import Path
import tempfile

from smoke_mcp import run_http
from fastmcp import Client
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from key_value.aio.stores.memory import MemoryStore

from mailbox_store import Store, _hash, _json
from server import MailboxGitHubProvider, PublicPrefix, create_server
from smoke_t5_managed_writer import mint_token, register
from t5_routing import binding_receipt
from t5_writer_policy import WriterPolicy
from test_t5_routing import create_root, fixture, save_binding


async def exercise(directory):
    root = directory / "routing"
    lock = create_root(root)
    store = Store(directory / "routing.sqlite3")
    first, payload_one, result_one = fixture("t5-project-one", 10)
    second, payload_two, result_two = fixture("t5-project-two", 30)
    racing, racing_payload, racing_result = fixture("t5-old-write-before-prepare", 50)
    racing_id = racing["job_id"]
    actual_publish = store.publish_result
    actual_append_event = store._append_event

    def assert_routing_locked():
        with lock.open("rb") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            raise AssertionError("publish did not hold the routing lock")

    def locked_publish(job_id, *args, **kwargs):
        if job_id in (first["job_id"], second["job_id"], racing_id):
            assert_routing_locked()
        return actual_publish(job_id, *args, **kwargs)

    def locked_append(connection, event_id, job_id, event_type, request_hash, data):
        if job_id == racing_id and event_type == "RESULT_REPORTED":
            assert_routing_locked()
        return actual_append_event(connection, event_id, job_id, event_type, request_hash, data)

    store.publish_result = locked_publish
    store._append_event = locked_append
    legacy = "t5-prior-pilot"
    for job_id, payload in ((first["job_id"], payload_one), (second["job_id"], payload_two),
                            (racing_id, racing_payload),
                            (legacy, payload_one), ("ordinary-fixture", payload_one)):
        store.submit_job(job_id, payload, _hash(_json(payload)))
    for binding in (first, second):
        save_binding(root, binding)

    auth = MailboxGitHubProvider(client_id="mock-github", client_secret="mock-github-secret",
                                 base_url="https://example.invalid/mailbox", required_scopes=["read:user"],
                                 jwt_signing_key="a" * 64, client_storage=MemoryStore())
    auth._token_validator = StaticTokenVerifier(tokens={"simulate-one-account": {
        "client_id": "1777", "sub": "1777", "login": "test-owner", "scopes": ["read:user"]}})
    connection = {}

    async def enroll(origin):
        for name in ("old", "worker"):
            client_id = await register(origin, name)
            connection[name] = client_id, await mint_token(auth, client_id)

    def app(writer=None):
        server = create_server(store, auth, "test-owner", t5_writer=writer, t5_routing_dir=root)
        return PublicPrefix(server.http_app(path="/mcp", stateless_http=True, json_response=True), "/mailbox")

    await run_http(app(), enroll)

    async def check(origin):
        def publish(client, job_id, event_id, result, raise_on_error=True):
            return client.call_tool("publish_result", {"job_id": job_id, "event_id": event_id,
                                    "result": result, "status": "REPORTED_COMPLETED"},
                                    raise_on_error=raise_on_error)

        async def denied(client, job_id, event_id, result, code="AUTHORIZATION_DENIED"):
            reply = await publish(client, job_id, event_id, result, raise_on_error=False)
            assert reply.is_error and code in reply.content[0].text, reply

        url = origin + "/mailbox/mcp"
        first_id, second_id = first["job_id"], second["job_id"]
        async with Client(url, auth=connection["old"][1]) as old, Client(url, auth=connection["worker"][1]) as worker:
            assert "t5_routing" not in (await old.call_tool("whoami")).data
            assert (await worker.call_tool("whoami")).data["t5_routing"] is True
            read = (await old.call_tool("get_job", {"job_id": first_id})).data
            assert read["t5_binding"] == binding_receipt(first)
            assert read["report_check"]["reason"] == "worker_reserved"
            unbound = (await old.call_tool("get_job", {"job_id": racing_id})).data
            assert unbound["report_check"]["reason"] == "routing_unconfirmed"
            await denied(old, first_id, first["event_id"], result_one)
            await denied(worker, first_id, first["event_id"], result_one)

            # An original writer that got the shared lock first can complete
            # its transaction. The prepared readback must show that result.
            await denied(worker, racing_id, racing["event_id"], racing_result)
            old_event = "original-result-before-prepared"
            old_result = (await publish(old, racing_id, old_event, {"from": "original-writer"})).data
            assert old_result["version"] == 1
            save_binding(root, racing)
            prepared_job = (await worker.call_tool("get_job", {"job_id": racing_id})).data
            assert prepared_job["t5_binding"] == binding_receipt(racing)
            assert prepared_job["latest_result_version"] == 1
            await denied(old, racing_id, "late-after-prepare", {})
            await denied(worker, racing_id, racing["event_id"], racing_result)

            # Even if an operator skips that readback, the result transaction
            # must reject a new event and leave the original receipt intact.
            save_binding(root, {**racing, "mode": "managed", "generation": 2})
            await denied(old, racing_id, "late-after-managed", {"oauth_client_id": connection["worker"][0]})
            await denied(worker, racing_id, racing["event_id"], racing_result, "ROUTING_CONFLICT")
            assert (await worker.call_tool("get_result", {"job_id": racing_id})).data == old_result
            events = (await old.call_tool("list_events", {"recipient": "cloud-dot"})).data["events"]
            assert [event["event_id"] for event in events
                    if event["job_id"] == racing_id and event["event_type"] == "RESULT_REPORTED"] == [old_event]

            one = {**first, "mode": "managed", "generation": 2}
            two = {**second, "mode": "drain", "generation": 3}
            save_binding(root, one)
            save_binding(root, two)
            read = (await worker.call_tool("get_job", {"job_id": first_id})).data
            assert read["t5_binding"] == binding_receipt(one)
            await denied(old, first_id, one["event_id"], result_one)
            await denied(worker, first_id, "new-event", result_one)
            await denied(worker, first_id, one["event_id"], result_two)
            saved = (await publish(worker, first_id, one["event_id"], result_one)).data
            replay = (await publish(worker, first_id, one["event_id"], result_one)).data
            assert saved == replay and saved["version"] == 1
            assert (await publish(worker, second_id, two["event_id"], result_two)).data["version"] == 1
            await denied(old, second_id, two["event_id"], result_two)

            save_binding(root, {**one, "mode": "returned", "generation": 3})
            await denied(worker, first_id, one["event_id"], result_one)
            assert (await publish(old, first_id, one["event_id"], result_one)).data == saved
            save_binding(root, {**one, "mode": "managed", "generation": 4, "event_id": "unexpected-new-result"})
            await denied(worker, first_id, "unexpected-new-result", result_one, "ROUTING_CONFLICT")
            save_binding(root, {**one, "mode": "managed", "generation": 5, "payload_hash": "1" * 64})
            await denied(worker, first_id, one["event_id"], result_one, "ROUTING_UNAVAILABLE")

            assert (await publish(old, "ordinary-fixture", "ordinary", {})).data["version"] == 1
            await denied(worker, "ordinary-fixture", "never", {})
            await denied(old, legacy, "legacy-result", {})
            assert (await publish(worker, legacy, "legacy-result", {})).data["version"] == 1

    await run_http(app(WriterPolicy(legacy, connection["worker"][0])), check)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(exercise(Path(directory)))
    print("PASS: project bindings, prepared/managed/drain/returned, routing lock through result transactions, "
          "pre-prepare write preserved, late and conflicting writes rejected, original event replay, "
          "foreign event and scope rejected, prior single job and ordinary writer preserved")
