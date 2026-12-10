"""MCP_ISOLATION=container launch parameters (v0.22, D208-D212). No container runtime needed."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from opspilot_mcp import container
from opspilot_mcp.gateway import child_env, stdio_params
from opspilot_shared.config import Settings

OPERATOR, SIGNING, APP_PW, READ_PW, ACT_PW = (
    "SENTINEL-operator-token-0001",
    "SENTINEL-signing-key-0002-xxxxxxxx",
    "SENTINEL-app-db-0003",
    "SENTINEL-read-db-0004",
    "SENTINEL-actions-db-0005",
)


def settings(**kw: object) -> Settings:
    base = {
        "operator_token": OPERATOR,
        "action_signing_key": SIGNING,
        "db_user": "opspilot_app",
        "db_password": APP_PW,
        "mcp_read_db_password": READ_PW,
        "mcp_actions_db_password": ACT_PW,
        "db_name": "opspilot_test",
        "db_host": "127.0.0.1",
        "ollama_base_url": "http://localhost:11434",
        "mcp_isolation": "container",
    }
    return Settings(_env_file=None, **{**base, **kw})  # type: ignore[call-arg,arg-type]


@pytest.fixture(autouse=True)
def fake_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/local/bin/{name}")
    monkeypatch.setattr(container, "image_source", lambda s: container.source_digest())


def test_process_isolation_is_the_default() -> None:
    assert Settings(_env_file=None).mcp_isolation == "process"  # type: ignore[call-arg]
    params = stdio_params("read", settings(mcp_isolation="process"))
    assert params.args[:2] == ["-m", "opspilot_mcp.cli"]


def test_the_container_is_hardened_and_never_pulled() -> None:
    p = stdio_params("read", settings())
    assert p.command == "/usr/local/bin/docker"
    a = p.args
    for flag in ("--rm", "-i", "--init", "--read-only"):
        assert flag in a
    pairs = {(a[i], a[i + 1]) for i in range(len(a) - 1)}
    assert ("--pull", "never") in pairs
    assert ("--cap-drop", "ALL") in pairs
    assert ("--security-opt", "no-new-privileges") in pairs
    assert ("--user", "10001:10001") in pairs
    assert ("--add-host", "host.docker.internal:host-gateway") in pairs
    assert not any(x in a for x in ("-v", "--volume", "--mount", "--privileged"))
    assert a[-4:] == ["opspilot-mcp:local", "serve", "--profile", "read"]


@pytest.mark.parametrize("profile", ["read", "actions"])
def test_secrets_are_passed_by_name_and_only_the_servers_own(profile: str) -> None:
    p = stdio_params(profile, settings())  # type: ignore[arg-type]
    argv = " ".join(p.args)
    for secret in (OPERATOR, SIGNING, APP_PW, READ_PW, ACT_PW):
        assert secret not in argv
    names = {p.args[i + 1] for i, x in enumerate(p.args) if x == "-e"}
    env = p.env or {}
    assert {"DB_USER", "DB_PASSWORD", "OPSPILOT_NO_DOTENV"} <= names
    assert env["DB_PASSWORD"] == (READ_PW if profile == "read" else ACT_PW)
    assert ("ACTION_SIGNING_KEY" in names) is (profile == "actions")
    assert not names & {"OPERATOR_TOKEN", "PATH", "HOME", "VIRTUAL_ENV", "TMPDIR"}
    assert OPERATOR not in env.values() and APP_PW not in env.values()
    if profile == "read":
        assert SIGNING not in env.values() and ACT_PW not in env.values()
    else:
        assert READ_PW not in env.values()


def test_loopback_services_point_at_the_host_alias() -> None:
    env = stdio_params("read", settings()).env or {}
    assert env["DB_HOST"] == "host.docker.internal"
    assert env["OLLAMA_BASE_URL"] == "http://host.docker.internal:11434"
    remote = stdio_params("read", settings(db_host="db.internal", ollama_base_url="http://gpu:11434")).env or {}
    assert remote["DB_HOST"] == "db.internal" and remote["OLLAMA_BASE_URL"] == "http://gpu:11434"


def test_a_named_network_replaces_the_host_alias() -> None:
    a = stdio_params("read", settings(mcp_container_network="opspilot")).args
    assert "--add-host" not in a
    assert a[a.index("--network") + 1] == "opspilot"


def test_a_missing_or_stale_image_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(container, "image_source", lambda s: None)
    with pytest.raises(container.ContainerUnavailable, match="not built; run `make mcp-image`"):
        stdio_params("read", settings())
    monkeypatch.setattr(container, "image_source", lambda s: "0" * 64)
    with pytest.raises(container.ContainerUnavailable, match="different source code"):
        stdio_params("read", settings())


def test_a_missing_runtime_says_how_to_go_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(container.ContainerUnavailable, match="MCP_ISOLATION=process"):
        container.runtime_path(settings())


def test_source_digest_follows_python_sources_only(tmp_path: Path) -> None:
    for d in container.SOURCE_DIRS:
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "packages" / "m.py").write_text("x = 1\n")
    (tmp_path / "pyproject.toml").write_text("[project]\n")
    first = container.source_digest(tmp_path)
    (tmp_path / "README.md").write_text("docs change\n")
    (tmp_path / "packages" / "notes.md").write_text("docs change\n")
    assert container.source_digest(tmp_path) == first
    (tmp_path / "packages" / "m.py").write_text("x = 2\n")
    assert container.source_digest(tmp_path) != first


def test_child_env_is_the_starting_point() -> None:
    s = settings()
    inner = container.container_env(child_env(s, "read"), s)
    assert set(inner) <= set(child_env(s, "read"))
