"""Token binding: /mcp only lets in access tokens of the allowed OIDC clients."""

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.core.oidc_guard import allowed_client_ids, check_introspection, looks_like_non_access_token

OWN = frozenset({"own-mcp"})


def test_default_is_own_client_only():
    assert allowed_client_ids("own-mcp") == OWN
    assert allowed_client_ids("own-mcp", " ") == OWN


def test_explicit_list_replaces_default():
    assert allowed_client_ids("own-mcp", "a, b,,") == frozenset({"a", "b"})


@pytest.mark.parametrize(
    "data",
    [
        {"active": True, "client_id": "other-app"},  # foreign client
        {"active": True},  # field missing
        {"active": True, "client_id": ""},
        {"active": True, "client_id": ["own-mcp"]},  # wrong type
        {"active": False, "client_id": "own-mcp"},
        {"active": "true", "client_id": "own-mcp"},  # not a real boolean
        {"active": True, "client_id": "own-mcp", "token_use": "refresh_token"},
        ["active"],
        None,
    ],
)
def test_denied(data):
    ok, _ = check_introspection(data, OWN)
    assert ok is False


def test_own_client_accepted():
    assert check_introspection({"active": True, "client_id": "own-mcp"}, OWN) == (True, "ok")
    ok, _ = check_introspection({"active": True, "client_id": "own-mcp", "token_use": "access_token"}, OWN)
    assert ok is True


def test_empty_allow_list_denies():
    ok, _ = check_introspection({"active": True, "client_id": "own-mcp"}, frozenset())
    assert ok is False


def test_refresh_token_prefix():
    assert looks_like_non_access_token("authelia_rt_abc")
    assert not looks_like_non_access_token("authelia_at_abc")


# --- wiring: the HTTP gate really uses the check -------------------------------

ISSUER = "https://issuer.example/introspect"
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
}
HEADERS = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def oidc_app(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("OIDC_INTROSPECTION_URL", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "own-mcp")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "s3cret")
    monkeypatch.delenv("OIDC_ALLOWED_CLIENT_IDS", raising=False)
    get_settings.cache_clear()
    from app.main import app

    yield app
    get_settings.cache_clear()


def _fake_issuer(monkeypatch, responses, seen):
    real_post = httpx.AsyncClient.post

    async def post(self, url, *args, **kwargs):
        if url != ISSUER:
            return await real_post(self, url, *args, **kwargs)
        seen.append(dict(kwargs["data"]))
        status, body = responses[kwargs["data"]["token"]]
        content = {"content": body} if isinstance(body, bytes) else {"json": body}
        return httpx.Response(status, request=httpx.Request("POST", url), **content)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)


def _call(client, token):
    return client.post("/mcp", json=INIT, headers={**HEADERS, "Authorization": f"Bearer {token}"})


def test_http_gate(oidc_app, monkeypatch):
    seen: list[dict] = []
    _fake_issuer(
        monkeypatch,
        {
            "tok-own": (200, {"active": True, "client_id": "own-mcp"}),
            "tok-foreign": (200, {"active": True, "client_id": "photo-app"}),
            "tok-nofield": (200, {"active": True}),
            "tok-inactive": (200, {"active": False}),
            "tok-error": (500, {"active": True, "client_id": "own-mcp"}),
            "tok-garbage": (200, b"<html>not json</html>"),
            # the dev token is worthless in oidc mode
            "test-token": (200, {"active": False}),
        },
        seen,
    )
    with TestClient(oidc_app) as client:
        assert _call(client, "tok-own").status_code == 200
        for bad in ("tok-foreign", "tok-nofield", "tok-inactive", "tok-error", "tok-garbage", "test-token"):
            assert _call(client, bad).status_code == 401, bad
        # refresh tokens never reach the issuer
        before = len(seen)
        assert _call(client, "authelia_rt_xyz").status_code == 401
        assert len(seen) == before
        assert client.post("/mcp", json=INIT, headers=HEADERS).status_code == 401
    assert all(d.get("token_type_hint") == "access_token" for d in seen)


def test_configured_list_replaces_own_client(oidc_app, monkeypatch):
    monkeypatch.setenv("OIDC_ALLOWED_CLIENT_IDS", "sync-job, other-app")
    get_settings.cache_clear()
    _fake_issuer(
        monkeypatch,
        {
            "tok-own": (200, {"active": True, "client_id": "own-mcp"}),
            "tok-listed": (200, {"active": True, "client_id": "sync-job"}),
        },
        [],
    )
    with TestClient(oidc_app) as client:
        assert _call(client, "tok-listed").status_code == 200
        assert _call(client, "tok-own").status_code == 401


@pytest.mark.parametrize(
    ("claims", "actor"),
    [({"sub": "user-1", "client_id": "own-mcp"}, "user-1"), ({"client_id": "own-mcp"}, "own-mcp")],
)
async def test_accepted_token_keeps_identity(oidc_app, monkeypatch, claims, actor):
    from starlette.requests import Request

    from app.core.security import verify_bearer_token

    _fake_issuer(monkeypatch, {"tok": (200, {"active": True, **claims})}, [])
    request = Request({"type": "http", "headers": [(b"authorization", b"Bearer tok")]})
    assert await verify_bearer_token(request) == actor
