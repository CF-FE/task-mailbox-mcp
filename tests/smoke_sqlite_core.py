"""Configured SQLite core against a failed PostgreSQL endpoint and a real crash."""

import asyncio
import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import re
import socket
from socketserver import BaseRequestHandler, ThreadingTCPServer
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastmcp import Client
from fastmcp.server.auth import AccessToken
from fastmcp.server.auth.oauth_proxy.upstream import AsyncOAuth2Client
from fastmcp.server.auth.providers.github import GitHubTokenVerifier
import httpx2
import uvicorn

from service_reader import SUBJECT
from smoke_service_reader import projects

PUBLIC = "https://mailbox-fixture.invalid/mailbox"
AUTHORIZED = "sqlite-fixture-owner"
READER = "tmbr-" + "7" * 64
SOURCE = "isolated-observation-source"
WORKSPACE = "00000000-0000-4000-8000-000000000001"
PROJECT = "00000000-0000-4000-8000-000000000002"
OTHER_PROJECT = "00000000-0000-4000-8000-000000000003"
REDIRECT = "http://127.0.0.1:19002/callback"
PARALLEL_JOB = "sqlite-parallel-job"
CRASH_JOB = "sqlite-crash-job"
CRASH_EVENT = "sqlite-crash-result"
CORE = {"whoami", "submit_job", "get_job", "list_events", "publish_result", "get_result",
        "request_cancel", "ack_result_read", "mailbox_usage"}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return sha256(canonical(value)).hexdigest()


@contextmanager
def postgres_down():
    attempted, release = Event(), Event()
    attempts = []

    class Offline(BaseRequestHandler):
        def handle(self):
            attempts.append(True)
            attempted.set()
            # Keep one attempted query in flight while a core read succeeds.
            release.wait(timeout=15)

    with ThreadingTCPServer(("127.0.0.1", 0), Offline) as server:
        server.daemon_threads = True
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield server.server_address[1], attempted, release, attempts
        finally:
            release.set()
            server.shutdown()
            worker.join(timeout=3)


def settings(root, pg_port):
    private = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Offline local fixture")])
    start = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(private.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(start - timedelta(minutes=1))
            .not_valid_after(start + timedelta(days=1)).sign(private, hashes.SHA256()))
    ca = root / "offline-ca.pem"
    ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    query = urlencode({"sslmode": "verify-full", "sslrootcert": str(ca)})
    policy = root / "access.json"
    policy.write_bytes(canonical({"viewers": {AUTHORIZED: ["fixture-observations"]}, "sources": {
        "fixture-observer": {"projects": ["fixture-observations"], "entity_types": ["task"],
                             "token_sha256": sha256(SOURCE.encode()).hexdigest()},
    }}))
    return {
        "PATH": os.defpath,
        "CAIO_IMPL": "thread",
        "TASK_MAILBOX_STORAGE_ENGINE": "sqlite",
        "TASK_MAILBOX_PUBLIC_BASE_URL": PUBLIC,
        "TASK_MAILBOX_GITHUB_CLIENT_ID": "fixture-app",
        "TASK_MAILBOX_GITHUB_CLIENT_SECRET": "fixture-secret",
        "TASK_MAILBOX_SIGNING_KEY": "isolated-signing-material-" * 3,
        "TASK_MAILBOX_ALLOWED_GITHUB_USER": AUTHORIZED,
        "TASK_MAILBOX_DATA_DIR": str(root / "core"),
        "FASTMCP_HOME": str(root / "oauth"),
        "TASK_PLATFORM_DATABASE_URL": f"postgresql+psycopg://fixture:fixture@127.0.0.1:{pg_port}/isolated?{query}",
        "TASK_PLATFORM_ACCESS_FILE": str(policy),
        "TASK_PLATFORM_WEB_ENABLED": "false",
        "TASK_MAILBOX_READER_TOKEN_SHA256": sha256(READER.encode()).hexdigest(),
        "TASK_MAILBOX_READER_INSTANCE_ID": "fixture",
        "TASK_MAILBOX_READER_WORKSPACE_ID": WORKSPACE,
        "TASK_MAILBOX_READER_RECIPIENT": "fixture-recipient",
        "SQLITE_CORE_SMOKE_WORKDIR": str(root),
    }


async def serve(fd):
    import server
    import service_reader

    root = Path(os.environ["SQLITE_CORE_SMOKE_WORKDIR"])
    service_reader._SOCKET = str(root / "project.sock")
    marker = root / "reply-held"

    async def exchange(_upstream, **parameters):
        assert parameters["code"] == "fixture-github-code"
        return {"access_token": "synthetic-github-user-token", "scope": "read:user", "token_type": "Bearer"}

    async def identity(_verifier, token):
        if token != "synthetic-github-user-token":
            return None
        return AccessToken(token=token, subject="42", client_id="42", scopes=["read:user"],
                           claims={"login": AUTHORIZED})

    with (patch.object(AsyncOAuth2Client, "fetch_token", exchange),
          patch.object(GitHubTokenVerifier, "verify_token", identity)):
        inner = server.configured_app()

        async def app(scope, receive, send):
            hold = (scope["type"] == "http" and scope["path"] == "/mailbox/mcp"
                    and (b"x-fixture-hold-result", b"yes") in scope["headers"])
            if not hold:
                return await inner(scope, receive, send)
            response_start = None

            async def intercept(message):
                nonlocal response_start
                if message["type"] == "http.response.start":
                    response_start = message
                    return
                if message["type"] == "http.response.body" and response_start:
                    body = json.loads(message["body"]) if response_start["status"] == 200 else {}
                    receipt = body.get("result", {}).get("structuredContent", {})
                    if (receipt.get("job_id"), receipt.get("event_id"), receipt.get("version")) == (
                            CRASH_JOB, CRASH_EVENT, 1):
                        marker.touch(exist_ok=False)
                        # At this point Store returned the committed receipt. No HTTP ACK left.
                        await asyncio.Event().wait()
                    await send(response_start)
                await send(message)

            return await inner(scope, receive, intercept)

        with socket.socket(fileno=fd) as listener:
            configuration = uvicorn.Config(app, log_level="info", access_log=False, lifespan="on")
            await uvicorn.Server(configuration).serve(sockets=[listener])


@contextmanager
def instance(root, environment, attempts, index):
    with socket.socket() as listener, (root / f"candidate-{index}.log").open("wb+") as logs:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        fd = listener.fileno()
        process = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "--serve", str(fd)],
                                   pass_fds=(fd,), env=environment, stdout=logs, stderr=logs)
        listener.close()
        warm = len(attempts)
        try:
            deadline = monotonic() + 20
            observed = None
            with httpx2.Client(base_url=origin, trust_env=False, timeout=0.5) as http:
                while process.poll() is None and monotonic() < deadline:
                    if len(attempts) != warm:
                        raise AssertionError("configured SQLite startup contacted PostgreSQL")
                    try:
                        discovery = http.get("/.well-known/oauth-authorization-server/mailbox")
                        observed = (discovery.status_code, discovery.text[:120])
                        if discovery.status_code == 200:
                            break
                    except httpx2.HTTPError as exc:
                        observed = type(exc).__name__
                    sleep(0.02)
                else:
                    logs.seek(0)
                    raise AssertionError(
                        f"configured candidate not ready: {observed!r}, exit={process.poll()}, "
                        f"{logs.read(1400).decode(errors='replace')}")
            assert discovery.json()["issuer"] == PUBLIC
            yield origin, process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def browser_cookies(response):
    # Replay Secure cookies issued by the server over the fixture's HTTP loopback.
    cookies = SimpleCookie()
    for header in response.headers.get_list("set-cookie"):
        cookies.load(header)
    return {"Cookie": "; ".join(f"{key}={morsel.coded_value}" for key, morsel in cookies.items() if morsel.value)}


def oauth_token(origin):
    with httpx2.Client(base_url=origin, follow_redirects=False, trust_env=False, timeout=6) as http:
        registered = http.post("/mailbox/register", json={
            "client_name": "SQLite core fixture", "redirect_uris": [REDIRECT],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code"], "response_types": ["code"], "scope": "read:user",
        })
        assert registered.status_code == 201, registered.text[:180]
        client = registered.json()["client_id"]
        verifier = "fixture-sqlite-" + "Q" * 48
        challenge = base64.urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
        authorized = http.get("/mailbox/authorize", params={
            "client_id": client, "redirect_uri": REDIRECT, "response_type": "code", "scope": "read:user",
            "code_challenge": challenge, "code_challenge_method": "S256", "resource": PUBLIC + "/mcp",
            "state": "fixture-oauth-state",
        })
        assert authorized.is_redirect, authorized.status_code
        transaction = parse_qs(urlsplit(authorized.headers["location"]).query)["txn_id"][0]
        consent = http.get("/mailbox/consent", params={"txn_id": transaction}).raise_for_status()
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', consent.text).group(1)
        approved = http.post("/mailbox/consent", data={"txn_id": transaction, "csrf_token": csrf,
                                                        "action": "approve"}, headers=browser_cookies(consent))
        assert approved.is_redirect, (approved.status_code, approved.text[:180])
        upstream = urlsplit(approved.headers["location"])
        assert upstream.hostname == "github.com"
        upstream_args = parse_qs(upstream.query)
        assert upstream_args["redirect_uri"] == [PUBLIC + "/auth/callback"]
        callback = http.get("/mailbox/auth/callback", params={
            "state": upstream_args["state"][0], "code": "fixture-github-code",
        }, headers=browser_cookies(approved))
        assert callback.is_redirect, callback.status_code
        returned = parse_qs(urlsplit(callback.headers["location"]).query)
        assert returned["state"] == ["fixture-oauth-state"]
        token = http.post("/mailbox/token", data={
            "grant_type": "authorization_code", "client_id": client, "redirect_uri": REDIRECT,
            "code": returned["code"][0], "code_verifier": verifier, "resource": PUBLIC + "/mcp",
        }).raise_for_status().json()["access_token"]
        return token, client


def submit_args(job, project=PROJECT):
    payload = {"schema_version": 1, "origin_task_id": job, "sender": "fixture-origin",
               "recipient": "fixture-recipient", "report_route": "task-mailbox:original-job",
               "target": {"instance_id": "fixture", "workspace_id": WORKSPACE, "project_id": project},
               "content": "隔离业务信箱回执"}
    return {"job_id": job, "payload": payload, "payload_hash": digest(payload)}


async def call(endpoint, token, tool, params=None, *, allow_error=False):
    async with Client(endpoint, auth=token, timeout=10) as caller:
        response = await caller.call_tool(tool, params or {}, raise_on_error=not allow_error)
    return response if allow_error else response.data


def interrupted_http(endpoint, token, arguments):
    with httpx2.Client(trust_env=False, timeout=12) as http:
        return http.post(endpoint, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25", "X-Fixture-Hold-Result": "yes",
        }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"name": "publish_result", "arguments": arguments}})


def committed_before_kill(root):
    uri = (root / "core" / "mailbox.sqlite3").as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        row = db.execute("SELECT version,event_id,result_hash,created_at FROM results WHERE job_id=?",
                         (CRASH_JOB,)).fetchone()
        rows = db.execute("SELECT cursor FROM events WHERE event_id=?", (CRASH_EVENT,)).fetchall()
    assert row is not None and len(rows) == 1
    return row, rows[0][0]


async def smoke(root, pg):
    port, attempted, release, attempts = pg
    environment = settings(root, port)
    crashed = {"job_id": CRASH_JOB, "event_id": CRASH_EVENT, "status": "REPORTED_COMPLETED",
               "result": {"proof": "persisted before the HTTP ACK"}}
    parallel = {"job_id": PARALLEL_JOB, "event_id": "sqlite-parallel-result",
                "status": "REPORTED_COMPLETED", "result": {"proof": "same event from concurrent clients"}}
    with instance(root, environment, attempts, 1) as (origin, process):
        endpoint = origin + "/mailbox/mcp"
        anonymous = await asyncio.to_thread(interrupted_http, endpoint, "unregistered", crashed)
        assert anonymous.status_code == 401
        token, client_id = await asyncio.to_thread(oauth_token, origin)
        async with Client(endpoint, auth=token, timeout=10) as owner:
            names = {tool.name for tool in await owner.list_tools()}
            assert CORE <= names and "get_project_overview" in names and "publish_observation_batch" in names
            identity = (await owner.call_tool("whoami")).data
            assert identity["github_login"] == AUTHORIZED and identity["oauth_client_id"] == client_id
            initial = (await owner.call_tool("mailbox_usage")).data
            assert (initial["storage_engine"], initial["jobs"], initial["database_limit_bytes"]) == (
                "sqlite", 0, 268435456)
            assert initial["allocated_bytes"] == initial["page_count"] * initial["page_size"]
            assert all("path" not in key for key in initial)
        duplicates = await asyncio.gather(*(call(endpoint, token, "submit_job", submit_args(PARALLEL_JOB))
                                            for _ in range(4)))
        assert all(row == duplicates[0] for row in duplicates)
        assert duplicates[0]["payload_hash"] == submit_args(PARALLEL_JOB)["payload_hash"]
        reports = await asyncio.gather(*(call(endpoint, token, "publish_result", parallel) for _ in range(4)))
        assert all(row == reports[0] for row in reports)
        assert reports[0]["version"] == 1 and reports[0]["result_hash"] == digest(parallel["result"])
        rejected = await call(endpoint, token, "publish_result", {**parallel, "result": {"other": "payload"}},
                              allow_error=True)
        assert rejected.is_error
        await call(endpoint, token, "submit_job", submit_args(CRASH_JOB, OTHER_PROJECT))
        with projects(root / "project.sock", {PROJECT: WORKSPACE}):
            async with Client(endpoint, auth=READER, timeout=8) as reader:
                assert {tool.name for tool in await reader.list_tools()} == {"whoami", "get_job"}
                assert (await reader.call_tool("whoami")).data["subject"] == SUBJECT
                saved = (await reader.call_tool("get_job", {"job_id": PARALLEL_JOB})).data
                assert saved["latest_result_version"] == 1
                denied = await reader.call_tool("get_job", {"job_id": CRASH_JOB}, raise_on_error=False)
                assert denied.is_error and "NOT_FOUND" in denied.content[0].text
                denied = await reader.call_tool("publish_result", parallel, raise_on_error=False)
                assert denied.is_error and "AUTHORIZATION_DENIED" in denied.content[0].text
        assert attempts == []
        monitor = asyncio.create_task(call(endpoint, token, "get_project_overview",
                                           {"project_id": "fixture-observations"}, allow_error=True))
        try:
            assert await asyncio.to_thread(attempted.wait, 4)
            assert (await asyncio.wait_for(call(endpoint, token, "mailbox_usage"), 4))["jobs"] == 2
            assert not monitor.done(), "the fault no longer leaves the platform unavailable"
        finally:
            release.set()
        offline = await monitor
        assert offline.is_error and "STORAGE_UNAVAILABLE" in offline.content[0].text
        async with httpx2.AsyncClient(base_url=origin, trust_env=False, timeout=8) as http:
            assert (await http.get("/mailbox/ui/")).status_code == 404
            receipt_path = "/mailbox/api/v1/observations/batches/isolated-batch"
            assert (await http.get(receipt_path)).status_code == 401
            source = await http.get(receipt_path, headers={"Authorization": f"Bearer {SOURCE}"})
            assert source.status_code == 503 and source.json()["error"]["code"] == "STORAGE_UNAVAILABLE"

        before = asyncio.create_task(asyncio.to_thread(interrupted_http, endpoint, token, crashed))
        deadline = monotonic() + 8
        while not (root / "reply-held").exists() and not before.done() and monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert (root / "reply-held").exists() and not before.done(), "no committed response was intercepted"
        proof, crash_cursor = committed_before_kill(root)
        assert proof[:3] == (1, CRASH_EVENT, digest(crashed["result"]))
        process.kill()
        assert await asyncio.to_thread(process.wait, 5) == -9
        try:
            await before
        except httpx2.HTTPError:
            pass
        else:
            raise AssertionError("the client unexpectedly received an HTTP ACK before the kill")

    checkpoint = len(attempts)
    restart = {**environment, "TASK_MAILBOX_SQLITE_MIN_CURSOR": str(crash_cursor)}
    with instance(root, restart, attempts, 2) as (origin, _):
        endpoint = origin + "/mailbox/mcp"
        # The same issued OAuth token and the same SQLite files have to survive process death.
        saved = await call(endpoint, token, "get_result", {"job_id": CRASH_JOB, "version": 1})
        assert (saved["version"], saved["event_id"], saved["result_hash"], saved["created_at"]) == proof
        assert await call(endpoint, token, "publish_result", crashed) == saved
        assert await call(endpoint, token, "submit_job", submit_args(CRASH_JOB, OTHER_PROJECT)) == await call(
            endpoint, token, "get_job", {"job_id": CRASH_JOB})
        cancelled = await call(endpoint, token, "request_cancel",
                               {"job_id": PARALLEL_JOB, "event_id": "sqlite-parallel-cancel"})
        assert cancelled["job_id"] == PARALLEL_JOB
        ack = await call(endpoint, token, "ack_result_read", {
            "job_id": CRASH_JOB, "event_id": "sqlite-crash-ack", "version": 1, "result_hash": saved["result_hash"],
        })
        assert ack["event_type"] == "RESULT_READ_ACKNOWLEDGED"
        events = await call(endpoint, token, "list_events")
        assert len(events["events"]) == 6
        assert len({event["event_id"] for event in events["events"]}) == 6
        assert sum(event["event_id"] == CRASH_EVENT for event in events["events"]) == 1
        replay = await call(endpoint, token, "list_events", {"cursor": crash_cursor - 1, "limit": 1})
        assert replay["next_cursor"] == crash_cursor and replay["has_more"] is True
        assert replay["events"][0]["event_id"] == CRASH_EVENT
        usage = await call(endpoint, token, "mailbox_usage")
        assert (usage["jobs"], usage["results"], usage["events"]) == (2, 2, 6)
        assert len(attempts) == checkpoint, "a core operation contacted PostgreSQL on restart"
    print("PASS configured SQLite boot and core operations with PostgreSQL unavailable")
    print("PASS DCR, PKCE, persistent OAuth, concurrent same-key sends, scoped read-only principal")
    print("PASS real SIGKILL after committed result and before ACK, restart, same event and result version")
    print("PASS platform query unavailable while core usage continues on the same process")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--serve":
        asyncio.run(serve(int(sys.argv[2])))
    else:
        with TemporaryDirectory(prefix="mbx-sqlite-", dir="/tmp") as temporary, postgres_down() as pg:
            asyncio.run(smoke(Path(temporary), pg))
