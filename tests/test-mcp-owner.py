"""Owner-only OAuth ASGI and MCP protocol tests for question-bank-mcp-owner."""

from __future__ import annotations

import asyncio
import base64
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from cryptography.hazmat.primitives.asymmetric import rsa
import httpx2
import jwt
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import pytest

from question_bank import mcp_owner, mcp_server
from question_bank.mcp_owner import (
    JWKS_CACHE_SECONDS,
    LOCAL_RESOURCE_URL,
    REQUIRED_SCOPE,
    UNIX_SOCKET_MODE,
    OwnerOAuthSettings,
    OwnerTokenVerifier,
    create_owner_app,
    discover_jwks_url,
    main as owner_main,
    open_private_unix_socket,
    validate_bank_root,
    validate_unix_socket_parent,
)

ISSUER = "https://issuer.example/"
RESOURCE = "https://connector.example/v1/mcp/question-bank-tunnel"
OTHER_PROJECT_RESOURCE = "https://connector.example/v1/mcp/other-project-tunnel"
JWKS_URL = "https://issuer.example/.well-known/jwks.json"
OWNER_SUB = "oidc|synthetic-owner-001"
METADATA_PATH = "/.well-known/oauth-protected-resource/mcp"
METADATA_URL = "http://localhost" + METADATA_PATH

PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PUBLIC_JWK = jwt.algorithms.RSAAlgorithm.to_jwk(PRIVATE_KEY.public_key(), as_dict=True)
PUBLIC_JWK.update({"kid": "synthetic-key-1", "use": "sig", "alg": "RS256"})
OTHER_JWK = jwt.algorithms.RSAAlgorithm.to_jwk(OTHER_KEY.public_key(), as_dict=True)
OTHER_JWK.update({"kid": "synthetic-key-1", "use": "sig", "alg": "RS256"})
DROP = object()
REAL_JWKS_FETCH_DATA = jwt.PyJWKClient.fetch_data


@pytest.fixture(autouse=True)
def controlled_jwks(monkeypatch):
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", lambda self: {"keys": [PUBLIC_JWK]})


@pytest.fixture
def synthetic_bank(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    questions = tmp_path / "questions"
    questions.mkdir()
    question = {
        "id": "demo-2026-01",
        "exam": "demo",
        "year": 2026,
        "status": "active",
        "stem": "Which algorithm finds shortest paths in a graph with non-negative edge weights?",
        "options": ["Dijkstra", "Bellman-Ford", "Kruskal", "Prim"],
        "answer": "A",
        "rubric": "Dijkstra's algorithm requires non-negative edge weights.",
        "tags": ["algorithms", "graphs"],
    }
    (questions / f"{question['id']}.json").write_text(json.dumps(question), encoding="utf-8")
    return tmp_path, question


def make_settings(**overrides: Any) -> OwnerOAuthSettings:
    values: dict[str, Any] = {
        "issuer_url": ISSUER,
        "resource_url": RESOURCE,
        "owner_sub": OWNER_SUB,
        "jwks_url": JWKS_URL,
    }
    values.update(overrides)
    return OwnerOAuthSettings(**values)


def make_token(
    *,
    key: Any = PRIVATE_KEY,
    algorithm: str = "RS256",
    headers: dict[str, Any] | None = None,
    **overrides: Any,
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": RESOURCE,
        "sub": OWNER_SUB,
        "iat": now - 10,
        "exp": now + 300,
        "scope": f"openid {REQUIRED_SCOPE}",
    }
    for name, value in overrides.items():
        if value is DROP:
            claims.pop(name, None)
        else:
            claims[name] = value
    token_headers: dict[str, Any] = {"kid": "synthetic-key-1"}
    if headers is not None:
        for name, value in headers.items():
            if value is DROP:
                token_headers.pop(name, None)
            else:
                token_headers[name] = value
    return jwt.encode(claims, key, algorithm=algorithm, headers=token_headers)


def unsigned_token() -> str:
    def encode(value: dict[str, Any]) -> str:
        raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    header = encode({"alg": "none", "kid": "synthetic-key-1"})
    claims = encode(
        {
            "iss": ISSUER,
            "aud": RESOURCE,
            "sub": OWNER_SUB,
            "exp": int(time.time()) + 300,
            "scope": REQUIRED_SCOPE,
        }
    )
    return f"{header}.{claims}."


def initialize_request() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "oauth-test", "version": "1"},
        },
    }


def tool_call_request(question_id: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {
            "name": "get-question",
            "arguments": {"id": question_id},
        },
    }


def _tool_data(result: Any) -> Any:
    assert result.is_error is not True
    assert result.structured_content is not None
    if set(result.structured_content) == {"result"}:
        return result.structured_content["result"]
    return result.structured_content


def test_protected_resource_metadata_and_challenge(synthetic_bank):
    root, _ = synthetic_bank
    app = create_owner_app(make_settings(), bank_root=root)

    async def exercise():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://localhost") as client:
            metadata = await client.get(METADATA_PATH)
            assert metadata.status_code == 200
            payload = metadata.json()
            assert payload["resource"] == LOCAL_RESOURCE_URL
            assert payload["authorization_servers"] == [ISSUER]
            assert payload["scopes_supported"] == [REQUIRED_SCOPE]

            challenge = await client.post("/mcp", json=initialize_request())
            assert challenge.status_code == 401
            assert challenge.json() == {
                "error": "invalid_token",
                "error_description": "Authentication required",
            }
            assert f'resource_metadata="{METADATA_URL}"' in challenge.headers["www-authenticate"]
            assert "Traceback" not in challenge.text

    asyncio.run(exercise())


def test_owner_can_retrieve_practice_question(synthetic_bank, monkeypatch):
    root, question = synthetic_bank
    monkeypatch.setattr("question_bank.mcp_server.config.OPENROUTER_API_KEY", "")

    discovered_urls: list[str] = []

    def fake_discovery(url: str) -> dict[str, Any]:
        discovered_urls.append(url)
        return {
            "issuer": ISSUER,
            "jwks_uri": JWKS_URL,
        }

    # Omit jwks_url to exercise trusted same-origin JWKS discovery from the fixed issuer.
    app = create_owner_app(
        make_settings(jwks_url=None),
        bank_root=root,
        discovery_fetcher=fake_discovery,
    )

    tokens_to_accept = [
        make_token(aud=RESOURCE),
        make_token(aud=[RESOURCE, "https://issuer.example/userinfo"]),
    ]

    async def exercise():
        async with app.router.lifespan_context(app):
            for bearer in tokens_to_accept:
                transport = httpx2.ASGITransport(app=app)
                headers = {"Authorization": f"Bearer {bearer}"}
                async with httpx2.AsyncClient(
                    transport=transport, base_url="http://localhost", headers=headers
                ) as client:
                    async with streamable_http_client(
                        "http://localhost/mcp", http_client=client
                    ) as (read_stream, write_stream):
                        async with ClientSession(
                            read_stream, write_stream, read_timeout_seconds=10
                        ) as session:
                            await session.initialize()
                            tools = (await session.list_tools()).tools
                            assert {
                                tool.name: tool.annotations.read_only_hint if tool.annotations else None
                                for tool in tools
                            } == {
                                "search-questions": True,
                                "get-question": True,
                                "list-topics": True,
                                "get-stats": True,
                            }

                            hits = _tool_data(
                                await session.call_tool(
                                    "search-questions",
                                    {"objective": "shortest paths non-negative edge weights", "limit": 5},
                                )
                            )
                            assert [item["id"] for item in hits] == [question["id"]]

                            practice = _tool_data(
                                await session.call_tool("get-question", {"id": question["id"]})
                            )
                            assert practice == {
                                key: value
                                for key, value in question.items()
                                if key not in {"answer", "rubric"}
                            }
                            assert "answer" not in practice
                            assert "rubric" not in practice

    asyncio.run(exercise())
    assert discovered_urls == ["https://issuer.example/.well-known/openid-configuration"]


def test_unauthorized_tokens_cannot_access_bank(synthetic_bank, monkeypatch):
    root, question = synthetic_bank
    bank_calls: list[tuple[str, Any, Any]] = []

    def forbidden(name: str):
        def _guard(*args: Any, **kwargs: Any) -> Any:
            bank_calls.append((name, args, kwargs))
            raise AssertionError(f"bank access ({name}) reached before authorization")

        return _guard

    monkeypatch.setattr(mcp_server, "_read_question", forbidden("_read_question"))
    monkeypatch.setattr(mcp_server, "_list_topics", forbidden("_list_topics"))
    monkeypatch.setattr(mcp_server, "_calculate_stats", forbidden("_calculate_stats"))
    monkeypatch.setattr(mcp_server.lexical, "search", forbidden("lexical.search"))

    app = create_owner_app(make_settings(), bank_root=root)

    hs256_token = make_token(key="shared-symmetric-secret-padding-32b", algorithm="HS256")
    attacker_jku_token = make_token(
        key=OTHER_KEY,
        headers={
            "kid": "synthetic-key-1",
            "jku": "https://attacker.example/jwks.json",
            "jwk": OTHER_JWK,
        },
    )

    cases: list[tuple[str | None, int]] = [
        (None, 401),
        ("", 401),
        ("not-a-jwt", 401),
        (unsigned_token(), 401),
        (hs256_token, 401),
        (attacker_jku_token, 401),
        (make_token(headers={"kid": DROP}), 401),
        (make_token(headers={"kid": ""}), 401),
        (make_token(headers={"kid": "   "}), 401),
        (make_token(key=OTHER_KEY), 401),
        (make_token(exp=int(time.time()) - 60), 401),
        (make_token(exp=DROP), 401),
        (make_token(iat=int(time.time()) + 300), 401),
        (make_token(iss="https://attacker.example/"), 401),
        (make_token(iss=DROP), 401),
        (make_token(aud=LOCAL_RESOURCE_URL), 401),
        (make_token(aud=RESOURCE + "/"), 401),
        (make_token(aud=OTHER_PROJECT_RESOURCE), 401),
        (make_token(aud=[OTHER_PROJECT_RESOURCE, "https://issuer.example/userinfo"]), 401),
        (make_token(aud=DROP), 401),
        (make_token(sub="oidc|other-authenticated-user", email="owner@example.invalid"), 401),
        (make_token(sub=DROP, email="owner@example.invalid"), 401),
        (make_token(scope="openid profile"), 403),
        (make_token(scope=DROP), 403),
        (make_token(scope="library:read"), 403),
        (make_token(scope="question-bank:write"), 403),
        (make_token(scope=[REQUIRED_SCOPE]), 401),
    ]

    async def exercise():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://localhost") as client:
            for candidate, expected_status in cases:
                headers = {} if candidate is None else {"Authorization": f"Bearer {candidate}"}
                for body in (initialize_request(), tool_call_request(question["id"])):
                    response = await client.post("/mcp", json=body, headers=headers)
                    assert response.status_code == expected_status
                    assert f'resource_metadata="{METADATA_URL}"' in response.headers["www-authenticate"]
                    assert "Traceback" not in response.text
                    if candidate:
                        assert candidate not in response.text
                        assert candidate not in response.headers["www-authenticate"]

        assert bank_calls == []

    asyncio.run(exercise())


def test_invalid_configuration_fails_before_binding(tmp_path: Path, synthetic_bank, monkeypatch):
    valid_bank, _ = synthetic_bank
    private_dir = tmp_path / "private-sock"
    private_dir.mkdir(mode=0o700)
    private_dir.chmod(0o700)

    public_dir = tmp_path / "public-sock"
    public_dir.mkdir(mode=0o755)
    public_dir.chmod(0o755)

    group_dir = tmp_path / "group-sock"
    group_dir.mkdir(mode=0o750)
    group_dir.chmod(0o750)

    symlink_dir = tmp_path / "symlink-sock"
    symlink_dir.symlink_to(private_dir)

    not_a_bank = tmp_path / "empty-dir"
    not_a_bank.mkdir()

    bind_attempts: list[Any] = []

    def forbid_uvicorn_run(self: Any, *args: Any, **kwargs: Any) -> None:
        bind_attempts.append((self, args, kwargs))
        raise AssertionError("uvicorn.Server.run must not be reached on invalid configuration")

    def forbid_socket_bind(*args: Any, **kwargs: Any) -> Any:
        bind_attempts.append((args, kwargs))
        raise AssertionError("open_private_unix_socket must not be reached on invalid configuration")

    import uvicorn

    monkeypatch.setattr(uvicorn.Server, "run", forbid_uvicorn_run)
    monkeypatch.setattr(mcp_owner, "open_private_unix_socket", forbid_socket_bind)

    invalid_cli_cases: list[list[str]] = [
        # Non-HTTPS issuer
        [
            "--issuer-url", "http://issuer.example/",
            "--resource-url", RESOURCE,
            "--owner-sub", OWNER_SUB,
            "--bank-root", str(valid_bank),
            "--unix-socket", str(private_dir / "mcp.sock"),
        ],
        # Credentials in issuer URL
        [
            "--issuer-url", "https://user:pass@issuer.example/",
            "--resource-url", RESOURCE,
            "--owner-sub", OWNER_SUB,
            "--bank-root", str(valid_bank),
            "--unix-socket", str(private_dir / "mcp.sock"),
        ],
        # Localhost resource URL
        [
            "--issuer-url", ISSUER,
            "--resource-url", "https://localhost/v1/mcp/test",
            "--owner-sub", OWNER_SUB,
            "--bank-root", str(valid_bank),
            "--unix-socket", str(private_dir / "mcp.sock"),
        ],
        # Private IP JWKS URL
        [
            "--issuer-url", ISSUER,
            "--resource-url", RESOURCE,
            "--jwks-url", "https://127.0.0.1/.well-known/jwks.json",
            "--owner-sub", OWNER_SUB,
            "--bank-root", str(valid_bank),
            "--unix-socket", str(private_dir / "mcp.sock"),
        ],
        # Cross-origin JWKS URL
        [
            "--issuer-url", ISSUER,
            "--resource-url", RESOURCE,
            "--jwks-url", "https://other.example/.well-known/jwks.json",
            "--owner-sub", OWNER_SUB,
            "--bank-root", str(valid_bank),
            "--unix-socket", str(private_dir / "mcp.sock"),
        ],
        # Query string in JWKS URL
        [
            "--issuer-url", ISSUER,
            "--resource-url", RESOURCE,
            "--jwks-url", "https://issuer.example/.well-known/jwks.json?v=1",
            "--owner-sub", OWNER_SUB,
            "--bank-root", str(valid_bank),
            "--unix-socket", str(private_dir / "mcp.sock"),
        ],
        # Empty owner subject
        [
            "--issuer-url", ISSUER,
            "--resource-url", RESOURCE,
            "--owner-sub", "",
            "--bank-root", str(valid_bank),
            "--unix-socket", str(private_dir / "mcp.sock"),
        ],
        # Whitespace-padded owner subject
        [
            "--issuer-url", ISSUER,
            "--resource-url", RESOURCE,
            "--owner-sub", f" {OWNER_SUB} ",
            "--bank-root", str(valid_bank),
            "--unix-socket", str(private_dir / "mcp.sock"),
        ],
        # Non-existent bank root
        [
            "--issuer-url", ISSUER,
            "--resource-url", RESOURCE,
            "--owner-sub", OWNER_SUB,
            "--bank-root", str(tmp_path / "missing-bank"),
            "--unix-socket", str(private_dir / "mcp.sock"),
        ],
        # Directory without questions/
        [
            "--issuer-url", ISSUER,
            "--resource-url", RESOURCE,
            "--owner-sub", OWNER_SUB,
            "--bank-root", str(not_a_bank),
            "--unix-socket", str(private_dir / "mcp.sock"),
        ],
        # World-readable socket parent
        [
            "--issuer-url", ISSUER,
            "--resource-url", RESOURCE,
            "--owner-sub", OWNER_SUB,
            "--bank-root", str(valid_bank),
            "--unix-socket", str(public_dir / "mcp.sock"),
        ],
        # Group-readable socket parent
        [
            "--issuer-url", ISSUER,
            "--resource-url", RESOURCE,
            "--owner-sub", OWNER_SUB,
            "--bank-root", str(valid_bank),
            "--unix-socket", str(group_dir / "mcp.sock"),
        ],
        # Symlinked socket parent
        [
            "--issuer-url", ISSUER,
            "--resource-url", RESOURCE,
            "--owner-sub", OWNER_SUB,
            "--bank-root", str(valid_bank),
            "--unix-socket", str(symlink_dir / "mcp.sock"),
        ],
        # Missing socket parent
        [
            "--issuer-url", ISSUER,
            "--resource-url", RESOURCE,
            "--owner-sub", OWNER_SUB,
            "--bank-root", str(valid_bank),
            "--unix-socket", str(tmp_path / "does-not-exist" / "mcp.sock"),
        ],
    ]

    for argv in invalid_cli_cases:
        with pytest.raises(SystemExit) as exc_info:
            owner_main(argv)
        assert exc_info.value.code == 2

    assert bind_attempts == []
    assert not (private_dir / "mcp.sock").exists()
    assert not (public_dir / "mcp.sock").exists()
    assert not (group_dir / "mcp.sock").exists()

    # Programmatic validation helpers also reject invalid inputs before app creation.
    with pytest.raises(ValueError):
        validate_bank_root(None)
    with pytest.raises(ValueError):
        validate_unix_socket_parent(public_dir / "mcp.sock")
    validate_unix_socket_parent(private_dir / "mcp.sock")
    assert validate_bank_root(valid_bank) == valid_bank.resolve()


def test_discovery_and_jwks_failures_fail_closed(monkeypatch):
    # Cross-origin, non-HTTPS, issuer-mismatch, or failing discovery all fail closed.
    bad_discoveries = [
        lambda _: {"issuer": "https://other.example/", "jwks_uri": JWKS_URL},
        lambda _: {"issuer": ISSUER, "jwks_uri": "https://other.example/.well-known/jwks.json"},
        lambda _: {"issuer": ISSUER, "jwks_uri": "http://issuer.example/.well-known/jwks.json"},
        lambda _: {"issuer": ISSUER, "jwks_uri": "https://127.0.0.1/.well-known/jwks.json"},
        lambda _: {"issuer": ISSUER},
        lambda _: (_ for _ in ()).throw(RuntimeError("network unreachable")),
    ]
    for fetcher in bad_discoveries:
        with pytest.raises(ValueError):
            discover_jwks_url(ISSUER, fetch_json=fetcher)
        verifier = OwnerTokenVerifier(make_settings(jwks_url=None), discovery_fetcher=fetcher)
        assert asyncio.run(verifier.verify_token(make_token())) is None

    # JWKS fetch failure fails closed without leaking exceptions.
    def unavailable(self: Any) -> Any:
        raise RuntimeError("internal JWKS failure must not escape")

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", unavailable)
    assert asyncio.run(OwnerTokenVerifier(make_settings()).verify_token(make_token())) is None


def test_jwks_cache_refreshes_without_indefinite_key_cache(monkeypatch):
    fetches: list[str] = []

    def fetch(self: Any) -> dict[str, Any]:
        fetches.append(self.uri)
        return {"keys": [PUBLIC_JWK]}

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", fetch)
    clock = [1000.0]
    monkeypatch.setattr("jwt.jwk_set_cache.time.monotonic", lambda: clock[0])
    verifier = OwnerTokenVerifier(make_settings())
    assert not hasattr(verifier._jwks.get_signing_key, "cache_info")
    assert verifier._jwks.jwk_set_cache.lifespan == JWKS_CACHE_SECONDS

    verifier._jwks.get_jwk_set()
    verifier._jwks.get_jwk_set()
    assert len(fetches) == 1
    clock[0] += JWKS_CACHE_SECONDS + 1
    verifier._jwks.get_jwk_set()
    assert len(fetches) == 2


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: Path, timeout: float = 5.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(os.fspath(self._socket_path))
        self.sock = sock


def _request_over_unix_socket(
    socket_path: Path,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], str]:
    conn = _UnixHTTPConnection(socket_path, timeout=timeout)
    try:
        req_headers = {"Host": "localhost"}
        if headers:
            req_headers.update(headers)
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, raw
    finally:
        conn.close()


def test_open_private_unix_socket_permissions_active_stale_and_owned_cleanup():
    sock_dir = Path(tempfile.mkdtemp(prefix="qb-uds-"))
    os.chmod(sock_dir, 0o700)
    try:
        sock_path = sock_dir / "mcp.sock"

        # Restrictive 0600 bind even under a permissive process umask, restoring umask and cleaning up.
        previous_umask = os.umask(0o000)
        try:
            with open_private_unix_socket(sock_path) as owned:
                info = os.lstat(sock_path)
                assert stat.S_ISSOCK(info.st_mode)
                assert info.st_uid == os.geteuid()
                assert stat.S_IMODE(info.st_mode) == UNIX_SOCKET_MODE
                assert owned.socket.family == socket.AF_UNIX
                # Active listener refuses a second bind without overwriting or unlinking the socket.
                active_id = (info.st_dev, info.st_ino)
                with pytest.raises(ValueError, match="already active"):
                    with open_private_unix_socket(sock_path):
                        pass
                still_info = os.lstat(sock_path)
                assert (still_info.st_dev, still_info.st_ino) == active_id
                assert stat.S_IMODE(still_info.st_mode) == UNIX_SOCKET_MODE
            assert not sock_path.exists()
            current_umask = os.umask(previous_umask)
            assert current_umask == 0o000
        finally:
            os.umask(previous_umask)

        # Confirmed stale socket (bound then closed without unlink) is safely replaced and cleaned up.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
            stale.bind(os.fspath(sock_path))
        assert sock_path.exists()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1.0)
            with pytest.raises(ConnectionRefusedError):
                probe.connect(os.fspath(sock_path))
        with open_private_unix_socket(sock_path) as rebound:
            fresh_info = os.lstat(sock_path)
            assert stat.S_ISSOCK(fresh_info.st_mode)
            assert stat.S_IMODE(fresh_info.st_mode) == UNIX_SOCKET_MODE
            rebound.socket.settimeout(1.0)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(1.0)
                client.connect(os.fspath(sock_path))
                accepted, _ = rebound.socket.accept()
                with accepted:
                    accepted.settimeout(1.0)
                    client.sendall(b"ok")
                    assert accepted.recv(2) == b"ok"
        assert not sock_path.exists()

        # Shutdown cleanup must never unlink a different inode that replaced our socket path.
        replacement = sock_dir / "replacement.sock"
        with open_private_unix_socket(sock_path):
            sock_path.unlink()
            other = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                other.bind(os.fspath(replacement))
                replacement.rename(sock_path)
                replaced_info = os.lstat(sock_path)
                replaced_id = (replaced_info.st_dev, replaced_info.st_ino)
            finally:
                other.close()
        assert sock_path.exists()
        after_info = os.lstat(sock_path)
        assert (after_info.st_dev, after_info.st_ino) == replaced_id
        sock_path.unlink()

        # Non-socket target is rejected and left untouched.
        regular = sock_dir / "regular.txt"
        regular.write_text("keep", encoding="utf-8")
        with pytest.raises(ValueError, match="not a socket"):
            with open_private_unix_socket(regular):
                pass
        assert regular.read_text(encoding="utf-8") == "keep"
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)


def test_installed_entrypoint_binds_owner_only_unix_socket_and_returns_401(synthetic_bank):
    root, _ = synthetic_bank
    entry_point = Path(sys.executable).parent / "question-bank-mcp-owner"
    assert entry_point.is_file() and os.access(entry_point, os.X_OK)

    sock_dir = Path(tempfile.mkdtemp(prefix="qb-uds-"))
    os.chmod(sock_dir, 0o700)
    sock_path = sock_dir / "m.sock"
    assert len(os.fspath(sock_path).encode("utf-8")) < 100

    cmd = [
        str(entry_point),
        "--issuer-url", ISSUER,
        "--resource-url", RESOURCE,
        "--jwks-url", JWKS_URL,
        "--owner-sub", OWNER_SUB,
        "--bank-root", str(root),
        "--unix-socket", str(sock_path),
    ]

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        umask=0o000,
    )
    try:
        deadline = time.monotonic() + 60.0
        response: tuple[int, dict[str, str], str] | None = None
        last_error: Exception | None = None
        payload = json.dumps(initialize_request()).encode("utf-8")
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5)
                raise AssertionError(
                    f"question-bank-mcp-owner exited early with {proc.returncode}: stdout={out!r} stderr={err!r}"
                )
            if sock_path.exists():
                try:
                    response = _request_over_unix_socket(
                        sock_path,
                        "POST",
                        "/mcp",
                        body=payload,
                        headers={"Content-Type": "application/json"},
                        timeout=2.0,
                    )
                    break
                except OSError as exc:
                    last_error = exc
            time.sleep(0.05)

        assert response is not None, f"timed out waiting for Unix socket server: {last_error!r}"

        # Verify socket inode is owner-only (0600) rather than uvicorn's 0666.
        info = os.lstat(sock_path)
        assert stat.S_ISSOCK(info.st_mode)
        assert info.st_uid == os.geteuid()
        assert stat.S_IMODE(info.st_mode) == 0o600
        active_id = (info.st_dev, info.st_ino)

        # Verify unauthorized MCP request returns HTTP 401 with resource_metadata challenge.
        status, resp_headers, body = response
        assert status == 401
        assert json.loads(body) == {
            "error": "invalid_token",
            "error_description": "Authentication required",
        }
        assert f'resource_metadata="{METADATA_URL}"' in resp_headers["www-authenticate"]
        assert "Traceback" not in body

        # A second invocation against the active socket fails cleanly without overwriting it.
        second = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        assert second.returncode != 0
        assert "already active" in second.stderr
        assert "Traceback" not in second.stderr
        still_info = os.lstat(sock_path)
        assert (still_info.st_dev, still_info.st_ino) == active_id
        assert stat.S_IMODE(still_info.st_mode) == 0o600

        # Graceful shutdown cleans up the owned socket.
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
            raise
        assert proc.returncode in (0, -signal.SIGTERM)
        assert not sock_path.exists()
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        shutil.rmtree(sock_dir, ignore_errors=True)


def test_jwks_and_discovery_refuse_http_redirects(monkeypatch):
    # Restore real PyJWKClient.fetch_data so upstream redirect refusal is exercised directly.
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", REAL_JWKS_FETCH_DATA)
    target_hits: list[str] = []

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/target")
                self.end_headers()
                return
            target_hits.append(self.path)
            body = json.dumps({"issuer": ISSUER, "jwks_uri": JWKS_URL, "keys": [PUBLIC_JWK]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        redirect_url = f"http://127.0.0.1:{server.server_port}/redirect"

        with pytest.raises(ValueError, match="failed to fetch issuer discovery metadata"):
            mcp_owner._fetch_discovery_json(redirect_url, timeout=5.0)
        assert target_hits == []

        client = jwt.PyJWKClient(redirect_url, timeout=5.0)
        with pytest.raises(jwt.PyJWKClientConnectionError):
            client.fetch_data()
        assert target_hits == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
