"""What a compromised MCP server can reach under MCP_ISOLATION=container (v0.22, D208-D212).

The probe runs inside the real image with the exact options and environment the API uses, replacing only the
entrypoint. Skipped when no container runtime is available or the image is missing or stale (`make mcp-image`);
CI builds the image first.
"""

from __future__ import annotations

import json
import subprocess
import uuid
from typing import Any

import pytest

from opspilot_mcp import container
from opspilot_mcp.gateway import child_env, connect_gateway
from opspilot_shared.config import Settings

pytestmark = pytest.mark.integration

OPERATOR = "SENTINEL-operator-token-0101"
SIGNING = "SENTINEL-signing-key-0102-xxxxxxxx"
APP_PW = "SENTINEL-app-db-0103"

PROBE = r"""
import json, os, pathlib, subprocess
out = {"uid": os.getuid(), "gid": os.getgid(), "env": sorted(os.environ)}
status = dict(l.split(":\t", 1) for l in open("/proc/self/status").read().splitlines() if ":\t" in l)
out["cap_eff"], out["no_new_privs"] = status["CapEff"].strip(), status["NoNewPrivs"].strip()
def writable(p):
    try:
        f = pathlib.Path(p) / ".probe"; f.write_text("x"); f.unlink(); return True
    except OSError:
        return False
out["writable"] = {p: writable(p) for p in ("/", "/opt/venv", "/etc", "/tmp")}
mounts = [l.split() for l in open("/proc/mounts")]
out["tmp_opts"] = next((m[3] for m in mounts if m[1] == "/tmp"), "")
docker_files = ("/etc/hosts", "/etc/hostname", "/etc/resolv.conf", "/usr/sbin/docker-init")  # runtime-provided
out["bind_mounts"] = [m[1] for m in mounts if m[0].startswith("/dev/") and m[1] not in docker_files]
skip = ("/proc", "/sys", "/dev")
found = []
for root, dirs, files in os.walk("/"):
    if root.startswith(skip):
        dirs[:] = []; continue
    for n in files + dirs:
        if n.startswith(".env") or n in ("uv.lock", "ground_truth", "app-connectors.env", ".git", "pyproject.toml"):
            found.append(os.path.join(root, n))
out["found"] = found
try:
    subprocess.run(["/tmp/x"], check=False)
    out["tmp_exec"] = True
except OSError:
    out["tmp_exec"] = False
print(json.dumps(out))
"""


def _settings(base: Settings) -> Settings:
    return base.model_copy(
        update={
            "mcp_isolation": "container",
            "operator_token": base.operator_token.__class__(OPERATOR),
            "action_signing_key": base.action_signing_key.__class__(SIGNING),
        }
    )


@pytest.fixture
def csettings(settings: Settings) -> Settings:
    s = _settings(settings)
    try:
        container.check_image(s)
    except container.ContainerUnavailable as exc:
        pytest.skip(str(exc))
    return s


def _probe(s: Settings, profile: str) -> dict[str, Any]:
    params = container.container_params(child_env(s, profile), s, profile)  # type: ignore[arg-type]
    args = params.args[: params.args.index(s.mcp_container_image)]
    args += ["--entrypoint", "python", s.mcp_container_image, "-c", PROBE]
    proc = subprocess.run(
        [params.command, *args], env=params.env, capture_output=True, text=True, timeout=120, check=False
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])  # type: ignore[no-any-return]


@pytest.mark.parametrize("profile", ["read", "actions"])
def test_a_compromised_server_cannot_reach_host_secrets_or_escalate(csettings: Settings, profile: str) -> None:
    out = _probe(csettings, profile)
    assert out["uid"] == 10001 and out["gid"] == 10001
    assert out["cap_eff"] == "0000000000000000" and out["no_new_privs"] == "1"
    assert out["writable"] == {"/": False, "/opt/venv": False, "/etc": False, "/tmp": True}
    assert "noexec" in str(out["tmp_opts"]) and out["tmp_exec"] is False
    assert out["bind_mounts"] == []
    assert out["found"] == [], "the image must hold no checkout, .env or evaluation data"
    env = set(out["env"])
    assert "OPERATOR_TOKEN" not in env and "POSTGRES_SUPERUSER_PASSWORD" not in env
    assert ("ACTION_SIGNING_KEY" in env) is (profile == "actions")


def test_env_values_never_appear_on_the_command_line(csettings: Settings) -> None:
    params = container.container_params(child_env(csettings, "actions"), csettings, "actions")
    argv = " ".join(params.args)
    assert SIGNING not in argv and OPERATOR not in argv
    assert (params.env or {})["ACTION_SIGNING_KEY"] == SIGNING  # handed to the CLI's environment instead


async def test_the_containerized_read_server_answers_from_the_database(csettings: Settings) -> None:
    async with connect_gateway(csettings, "read") as gw:
        missing = uuid.uuid4()
        res = await gw.call("get_incident", {"incident_id": str(missing)}, agent="isolation-test")
    assert not res.ok and f"not_found: incident {missing}" in (res.error or "")
