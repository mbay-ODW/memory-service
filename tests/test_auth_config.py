"""Starting without usable /mcp auth must fail instead of falling back to a built-in token."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
OIDC = {
    "AUTH_MODE": "oidc",
    "OIDC_INTROSPECTION_URL": "http://127.0.0.1:9/",
    "OIDC_CLIENT_SECRET": "s",
}


def _import_app(tmp_path, extra):
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("AUTH_MODE", "DEV_BEARER_TOKEN") and not k.startswith("OIDC_")
    }
    # cwd=tmp_path: no local .env file is picked up
    env.update({"PYTHONPATH": str(ROOT), "WEB_AUTH_MODE": "header", **extra})
    return subprocess.run(
        [sys.executable, "-c", "import app.main"], cwd=tmp_path, env=env, capture_output=True, text=True
    )


@pytest.mark.parametrize(
    "extra",
    [{}, {"AUTH_MODE": "dev"}, {"AUTH_MODE": "dev", "DEV_BEARER_TOKEN": ""}, {**OIDC, "OIDC_CLIENT_SECRET": ""}],
    ids=["unset", "dev-without-token", "dev-empty-token", "oidc-without-secret"],
)
def test_refuses_to_start_without_auth(tmp_path, extra):
    result = _import_app(tmp_path, extra)
    assert result.returncode != 0
    assert "MCP-Auth nicht konfiguriert" in result.stderr


@pytest.mark.parametrize("extra", [OIDC, {"AUTH_MODE": "dev", "DEV_BEARER_TOKEN": "t"}], ids=["oidc", "dev"])
def test_starts_with_auth(tmp_path, extra):
    result = _import_app(tmp_path, extra)
    assert result.returncode == 0, result.stderr
