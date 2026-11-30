"""Owner-only OAuth resource server for private Streamable HTTP MCP access."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import ipaddress
import json
import os
from pathlib import Path
import socket
import stat
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
import urllib.request

LOCAL_RESOURCE_URL = "http://localhost/mcp"
REQUIRED_SCOPE = "question-bank:read"
JWKS_TIMEOUT_SECONDS = 5.0
JWKS_CACHE_SECONDS = 300.0
MAX_TOKEN_CHARS = 8192
MAX_DISCOVERY_BYTES = 65536
UNIX_SOCKET_MODE = 0o600
UNIX_SOCKET_BACKLOG = 2048
UNIX_SOCKET_PROBE_TIMEOUT_SECONDS = 0.5


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


def _public_https_url(name: str, value: str) -> str:
    error = f"{name} must be an absolute public HTTPS URL without credentials, query, or fragment"
    if not isinstance(value, str) or not value or any(ord(char) < 33 or ord(char) == 127 for char in value):
        raise ValueError(error)
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError(error) from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ValueError(error)
    hostname = parsed.hostname.rstrip(".").lower()
    if not hostname or hostname == "localhost" or hostname.endswith(".localhost"):
        raise ValueError(error)
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        if not address.is_global:
            raise ValueError(error)
    return value


def _url_origin(value: str) -> tuple[str, str, int]:
    parsed = urlsplit(value)
    hostname = (parsed.hostname or "").rstrip(".").lower()
    return (parsed.scheme.lower(), hostname, parsed.port or 443)


def _validate_same_origin_jwks_url(issuer_url: str, jwks_url: str) -> str:
    _public_https_url("JWKS URL", jwks_url)
    if _url_origin(jwks_url) != _url_origin(issuer_url):
        raise ValueError("JWKS URL must share the exact HTTPS origin of the issuer URL")
    return jwks_url


def _discovery_urls(issuer_url: str) -> tuple[str, ...]:
    parsed = urlsplit(issuer_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    oidc = f"{origin}{path}/.well-known/openid-configuration"
    oauth = f"{origin}/.well-known/oauth-authorization-server{path}"
    return (oidc, oauth)


def _fetch_discovery_json(url: str, *, timeout: float = JWKS_TIMEOUT_SECONDS) -> dict[str, Any]:
    request = urllib.request.Request(url=url, headers={"Accept": "application/json"})
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(MAX_DISCOVERY_BYTES + 1)
    except (URLError, TimeoutError, OSError) as exc:
        if isinstance(exc, HTTPError):
            exc.close()
        raise ValueError("failed to fetch issuer discovery metadata") from None
    if len(raw) > MAX_DISCOVERY_BYTES:
        raise ValueError("issuer discovery metadata exceeds size limit")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("issuer discovery metadata is not valid JSON") from None
    if not isinstance(payload, dict):
        raise ValueError("issuer discovery metadata must be a JSON object")
    return payload


def discover_jwks_url(
    issuer_url: str,
    *,
    fetch_json: Callable[[str], Any] | None = None,
) -> str:
    """Discover and validate a trusted same-origin HTTPS JWKS URL from the fixed issuer."""
    _public_https_url("issuer URL", issuer_url)
    fetcher = fetch_json or _fetch_discovery_json
    for candidate in _discovery_urls(issuer_url):
        try:
            metadata = fetcher(candidate)
        except Exception:
            continue
        if not isinstance(metadata, dict):
            raise ValueError("issuer discovery metadata must be a JSON object")
        if metadata.get("issuer") != issuer_url:
            raise ValueError("issuer discovery metadata issuer does not match configured issuer URL")
        jwks_uri = metadata.get("jwks_uri")
        if not isinstance(jwks_uri, str):
            raise ValueError("issuer discovery metadata missing jwks_uri")
        return _validate_same_origin_jwks_url(issuer_url, jwks_uri)
    raise ValueError("unable to discover trusted same-origin JWKS URL from issuer")


@dataclass(frozen=True)
class OwnerOAuthSettings:
    issuer_url: str
    resource_url: str
    owner_sub: str
    jwks_url: str | None = None

    def __post_init__(self) -> None:
        _public_https_url("issuer URL", self.issuer_url)
        _public_https_url("resource URL", self.resource_url)
        if self.jwks_url is not None:
            _validate_same_origin_jwks_url(self.issuer_url, self.jwks_url)
        if (
            not isinstance(self.owner_sub, str)
            or not self.owner_sub
            or self.owner_sub != self.owner_sub.strip()
            or len(self.owner_sub) > 1024
            or any(ord(char) < 32 or ord(char) == 127 for char in self.owner_sub)
        ):
            raise ValueError("owner subject must be a non-empty string without whitespace or control characters")


def validate_bank_root(path: Path | str | None) -> Path:
    """Validate an explicit question bank root directory containing questions/."""
    error = "bank root must be an explicit existing directory containing questions/"
    if not isinstance(path, (str, os.PathLike)):
        raise ValueError(error)
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(error)
    resolved = Path(raw).expanduser().resolve()
    if not resolved.is_dir() or not (resolved / "questions").is_dir():
        raise ValueError(error)
    return resolved


def validate_unix_socket_parent(path: Path | str | None) -> Path:
    """Require a private caller-owned directory for the Unix socket with no group/other access."""
    error = "Unix socket parent must be an existing caller-owned directory with no group or other permissions"
    if not isinstance(path, (str, os.PathLike)):
        raise ValueError(error)
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(error)
    socket_path = Path(raw)
    if socket_path.name in ("", ".", ".."):
        raise ValueError(error)
    try:
        info = os.lstat(socket_path.parent)
    except OSError:
        raise ValueError(error) from None
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise ValueError(error)
    try:
        target_info = os.lstat(socket_path)
    except FileNotFoundError:
        target_info = None
    except OSError:
        raise ValueError(error) from None
    if target_info is not None:
        if not stat.S_ISSOCK(target_info.st_mode):
            raise ValueError("Unix socket path already exists and is not a socket")
        if target_info.st_uid != os.geteuid():
            raise ValueError("Unix socket path already exists and is not owned by caller")
    return socket_path


def _open_verified_parent_dir(
    parent: Path,
    *,
    expected_id: tuple[int, int] | None = None,
) -> tuple[int, tuple[int, int]]:
    """Open a caller-owned private parent directory without following symlinks."""
    error = "Unix socket parent must be an existing caller-owned directory with no group or other permissions"
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(parent, flags)
    except OSError:
        raise ValueError(error) from None
    try:
        info = os.fstat(dir_fd)
        parent_id = (info.st_dev, info.st_ino)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or (stat.S_IMODE(info.st_mode) & 0o077)
            or (expected_id is not None and parent_id != expected_id)
        ):
            raise ValueError(error)
        return dir_fd, parent_id
    except Exception:
        os.close(dir_fd)
        raise


def _unlink_verified_unix_socket(
    socket_path: Path,
    *,
    parent_id: tuple[int, int],
    socket_id: tuple[int, int],
) -> bool:
    """Unlink socket_path only if parent and target still match the exact owned socket inode."""
    try:
        dir_fd, _ = _open_verified_parent_dir(socket_path.parent, expected_id=parent_id)
    except ValueError:
        return False
    try:
        target_info = os.stat(socket_path.name, dir_fd=dir_fd, follow_symlinks=False)
        if (
            not stat.S_ISSOCK(target_info.st_mode)
            or target_info.st_uid != os.geteuid()
            or (target_info.st_dev, target_info.st_ino) != socket_id
        ):
            return False
        os.unlink(socket_path.name, dir_fd=dir_fd)
        return True
    except OSError:
        return False
    finally:
        os.close(dir_fd)


def _is_stale_unix_socket(socket_path: Path) -> bool:
    """Return True only when an existing Unix stream socket refuses connections (confirmed stale)."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(UNIX_SOCKET_PROBE_TIMEOUT_SECONDS)
        probe.connect(os.fspath(socket_path))
    except ConnectionRefusedError:
        return True
    except OSError:
        return False
    else:
        return False
    finally:
        probe.close()


class OwnedUnixSocket:
    """Bound owner-only AF_UNIX listener with verified owned-inode cleanup."""

    def __init__(
        self,
        path: Path,
        sock: socket.socket,
        *,
        parent_id: tuple[int, int],
        socket_id: tuple[int, int],
    ) -> None:
        self.path = path
        self.socket = sock
        self._parent_id = parent_id
        self._socket_id: tuple[int, int] | None = socket_id

    def cleanup(self) -> None:
        try:
            self.socket.close()
        except OSError:
            pass
        socket_id = self._socket_id
        if socket_id is not None:
            self._socket_id = None
            _unlink_verified_unix_socket(
                self.path,
                parent_id=self._parent_id,
                socket_id=socket_id,
            )


@contextmanager
def open_private_unix_socket(
    path: Path | str,
    *,
    backlog: int = UNIX_SOCKET_BACKLOG,
) -> Iterator[OwnedUnixSocket]:
    """Bind an owner-only (0600) AF_UNIX listener without overwriting active sockets and clean it safely."""
    socket_path = validate_unix_socket_parent(path)
    dir_fd, parent_id = _open_verified_parent_dir(socket_path.parent)
    os.close(dir_fd)

    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    owned: OwnedUnixSocket | None = None
    bound_socket_id: tuple[int, int] | None = None

    def _bind_restricted() -> None:
        old_umask = os.umask(0o177)
        try:
            listener.bind(os.fspath(socket_path))
        finally:
            os.umask(old_umask)

    try:
        try:
            _bind_restricted()
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise ValueError(f"failed to bind Unix socket: {exc}") from None

            stale_id: tuple[int, int] | None = None
            check_fd, _ = _open_verified_parent_dir(socket_path.parent, expected_id=parent_id)
            try:
                try:
                    existing = os.stat(socket_path.name, dir_fd=check_fd, follow_symlinks=False)
                except FileNotFoundError:
                    existing = None
                if existing is not None:
                    if not stat.S_ISSOCK(existing.st_mode):
                        raise ValueError("Unix socket path already exists and is not a socket")
                    if existing.st_uid != os.geteuid():
                        raise ValueError("Unix socket path already exists and is not owned by caller")
                    stale_id = (existing.st_dev, existing.st_ino)
            finally:
                os.close(check_fd)

            if stale_id is not None:
                if not _is_stale_unix_socket(socket_path):
                    raise ValueError("Unix socket path is already active")
                _unlink_verified_unix_socket(socket_path, parent_id=parent_id, socket_id=stale_id)

            try:
                _bind_restricted()
            except OSError as retry_exc:
                if retry_exc.errno == errno.EADDRINUSE:
                    raise ValueError("Unix socket path is already active") from None
                raise ValueError(f"failed to bind Unix socket: {retry_exc}") from None

        verify_fd, _ = _open_verified_parent_dir(socket_path.parent, expected_id=parent_id)
        try:
            bound = os.stat(socket_path.name, dir_fd=verify_fd, follow_symlinks=False)
            if not stat.S_ISSOCK(bound.st_mode) or bound.st_uid != os.geteuid():
                raise ValueError("Unix socket path changed unexpectedly during bind")
            bound_socket_id = (bound.st_dev, bound.st_ino)
            if stat.S_IMODE(bound.st_mode) != UNIX_SOCKET_MODE:
                os.chmod(socket_path, UNIX_SOCKET_MODE)
                bound = os.stat(socket_path.name, dir_fd=verify_fd, follow_symlinks=False)
                if (
                    (bound.st_dev, bound.st_ino) != bound_socket_id
                    or stat.S_IMODE(bound.st_mode) != UNIX_SOCKET_MODE
                ):
                    raise ValueError("Unix socket permissions could not be restricted to owner-only (0600)")
        finally:
            os.close(verify_fd)

        try:
            listener.listen(backlog)
        except OSError as exc:
            raise ValueError(f"failed to listen on Unix socket: {exc}") from None
        owned = OwnedUnixSocket(
            socket_path,
            listener,
            parent_id=parent_id,
            socket_id=bound_socket_id,
        )
        yield owned
    finally:
        if owned is not None:
            owned.cleanup()
        else:
            try:
                listener.close()
            except OSError:
                pass
            if bound_socket_id is not None:
                _unlink_verified_unix_socket(socket_path, parent_id=parent_id, socket_id=bound_socket_id)


class OwnerTokenVerifier:
    """Verify RS256 owner bearer JWTs pinned to fixed issuer, external resource, and subject."""

    def __init__(
        self,
        settings: OwnerOAuthSettings,
        *,
        discovery_fetcher: Callable[[str], Any] | None = None,
    ) -> None:
        import jwt

        self.settings = settings
        self._jwt = jwt
        self._discovery_fetcher = discovery_fetcher
        self._lock = threading.RLock()
        self._discovered_at: float | None = None
        self._jwks = self._make_jwks_client(settings.jwks_url) if settings.jwks_url is not None else None

    def _make_jwks_client(self, jwks_url: str) -> Any:
        return self._jwt.PyJWKClient(
            jwks_url,
            cache_keys=False,
            cache_jwk_set=True,
            lifespan=JWKS_CACHE_SECONDS,
            timeout=JWKS_TIMEOUT_SECONDS,
        )

    def _get_jwks_client(self) -> Any:
        if self.settings.jwks_url is not None:
            return self._jwks
        with self._lock:
            now = time.monotonic()
            if (
                self._jwks is None
                or self._discovered_at is None
                or (now - self._discovered_at) >= JWKS_CACHE_SECONDS
            ):
                jwks_url = discover_jwks_url(
                    self.settings.issuer_url,
                    fetch_json=self._discovery_fetcher,
                )
                if self._jwks is None or self._jwks.uri != jwks_url:
                    self._jwks = self._make_jwks_client(jwks_url)
                self._discovered_at = now
            return self._jwks

    def _get_signing_key(self, kid: str) -> Any:
        client = self._get_jwks_client()
        return client.get_signing_key(kid)

    async def verify_token(self, token: str) -> Any:
        from mcp.server.auth.provider import AccessToken

        if (
            not isinstance(token, str)
            or not token
            or len(token) > MAX_TOKEN_CHARS
            or any(ord(char) < 33 or ord(char) == 127 for char in token)
        ):
            return None
        try:
            header = self._jwt.get_unverified_header(token)
            if not isinstance(header, dict) or header.get("alg") != "RS256":
                return None
            kid = header.get("kid")
            if not isinstance(kid, str) or not kid or not kid.strip():
                return None

            # Signing keys are looked up solely by kid from the pinned/discovered
            # same-origin JWKS; any token-supplied jku/x5u/jwk/x5c is ignored.
            key = await asyncio.to_thread(self._get_signing_key, kid)
            if key.key_type != "RSA":
                return None
            if key.algorithm_name is not None and key.algorithm_name != "RS256":
                return None

            claims = self._jwt.decode(
                token,
                key=key.key,
                algorithms=["RS256"],
                issuer=self.settings.issuer_url,
                audience=self.settings.resource_url,
                subject=self.settings.owner_sub,
                options={
                    "require": ["exp", "iss", "aud", "sub"],
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_iat": True,
                    "verify_nbf": True,
                    "verify_iss": True,
                    "verify_aud": True,
                    "verify_sub": True,
                },
            )
            if claims.get("iss") != self.settings.issuer_url:
                return None
            if claims.get("sub") != self.settings.owner_sub:
                return None
            exp = claims.get("exp")
            if isinstance(exp, bool) or not isinstance(exp, int):
                return None
            aud = claims.get("aud")
            if isinstance(aud, str):
                if aud != self.settings.resource_url:
                    return None
            elif isinstance(aud, list):
                if not all(isinstance(entry, str) for entry in aud) or self.settings.resource_url not in aud:
                    return None
            else:
                return None

            scope = claims.get("scope", "")
            if not isinstance(scope, str):
                return None
            scopes = [part for part in scope.split(" ") if part]
            return AccessToken(
                token=token,
                client_id=claims["sub"],
                subject=claims["sub"],
                scopes=scopes,
                expires_at=exp,
                resource=self.settings.resource_url,
                claims={"iss": claims["iss"], "sub": claims["sub"]},
            )
        except Exception:
            return None


def create_owner_app(
    settings: OwnerOAuthSettings,
    bank_root: Path | str,
    *,
    token_verifier: Any = None,
    discovery_fetcher: Callable[[str], Any] | None = None,
    answers_path: Path | None = None,
    search_core: Any = None,
    embedder: Any = None,
    lexical_search: Any = None,
) -> Any:
    """Create the authenticated stateless Streamable HTTP ASGI app for an explicit bank root."""
    if not isinstance(settings, OwnerOAuthSettings):
        raise ValueError("settings must be an OwnerOAuthSettings instance")
    root = validate_bank_root(bank_root)

    from mcp.server.auth.settings import AuthSettings
    from mcp.server.transport_security import TransportSecuritySettings

    from question_bank.mcp_server import create_server

    server_kwargs: dict[str, Any] = {
        "bank_root": root,
        "answers_path": answers_path,
        "search_core": search_core,
        "embedder": embedder,
        "token_verifier": (
            token_verifier
            if token_verifier is not None
            else OwnerTokenVerifier(settings, discovery_fetcher=discovery_fetcher)
        ),
        "auth": AuthSettings(
            issuer_url=settings.issuer_url,
            resource_server_url=LOCAL_RESOURCE_URL,
            required_scopes=[REQUIRED_SCOPE],
            validate_token_resource=False,
        ),
    }
    if lexical_search is not None:
        server_kwargs["lexical_search"] = lexical_search

    server = create_server(**server_kwargs)
    return server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        host="localhost",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["localhost", "localhost:*"],
            allowed_origins=["http://localhost", "http://localhost:*"],
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="question-bank-mcp-owner",
        description="Serve owner-only read-only MCP over a private Unix socket",
    )
    parser.add_argument(
        "--issuer-url",
        required=True,
        help="exact fixed public HTTPS OAuth issuer URL expected in JWT iss",
    )
    parser.add_argument(
        "--resource-url",
        required=True,
        help="exact external HTTPS connector resource URL expected in JWT aud",
    )
    parser.add_argument(
        "--owner-sub",
        required=True,
        help="immutable owner subject expected in JWT sub",
    )
    parser.add_argument(
        "--jwks-url",
        help="optional same-origin public HTTPS JWKS URL (discovered from --issuer-url when omitted)",
    )
    parser.add_argument(
        "--bank-root",
        required=True,
        help="explicit question bank root directory containing questions/",
    )
    parser.add_argument(
        "--unix-socket",
        required=True,
        help="private Unix socket path; no TCP listener is created",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        settings = OwnerOAuthSettings(
            issuer_url=args.issuer_url,
            resource_url=args.resource_url,
            owner_sub=args.owner_sub,
            jwks_url=args.jwks_url,
        )
        bank_root = validate_bank_root(args.bank_root)
        socket_path = validate_unix_socket_parent(args.unix_socket)
    except ValueError as exc:
        parser.error(str(exc))

    try:
        import cryptography  # noqa: F401
        import jwt  # noqa: F401
        import mcp  # noqa: F401
        import uvicorn
    except ImportError:
        raise SystemExit(
            "question-bank-mcp-owner requires the optional OAuth dependencies: "
            "run 'uv sync --locked --extra oauth'"
        ) from None

    app = create_owner_app(settings, bank_root=bank_root)
    os.umask(0o077)
    config = uvicorn.Config(
        app,
        proxy_headers=False,
        access_log=False,
        server_header=False,
    )
    try:
        with open_private_unix_socket(socket_path, backlog=config.backlog) as owned:
            class _OwnedUnixSocketServer(uvicorn.Server):
                async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
                    try:
                        await super().shutdown(sockets=sockets)
                    finally:
                        owned.cleanup()

            _OwnedUnixSocketServer(config).run(sockets=[owned.socket])
    except ValueError as exc:
        raise SystemExit(f"question-bank-mcp-owner: {exc}") from None
