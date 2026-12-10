"""Run each MCP server in its own container (``MCP_ISOLATION=container``, v0.22, decisions D208-D212).

With the default ``process`` isolation the read and action servers are child processes of the API, under the same OS
user. Their environment is already minimal (``gateway.child_env``), but a compromised server could still open
``.env``, the connector env files and everything else that user can read. In a container the server process can
reach only what is placed inside it:

- the image holds the installed Python packages and nothing else: no checkout, no ``.env``, no datasets;
- nothing is mounted; the root filesystem is read-only, with a small ``noexec`` ``/tmp``;
- it runs as an unprivileged user (UID 10001) with every Linux capability dropped and ``no-new-privileges``;
- its environment is the same per-profile set ``child_env`` builds, passed by name (``-e NAME``) so no value appears
  on a command line;
- memory and process count are capped;
- the image is local only (``--pull never``) and labelled with a digest of the source it was built from; a stale
  image is refused rather than run with old code.

The MCP protocol still runs over stdio: the API starts ``docker run -i`` as the child process. Network egress is not
restricted (the servers need Postgres and Ollama); that is recorded as a remaining limit in docs/SECURITY.md.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from mcp import StdioServerParameters

from opspilot_shared.config import REPO_ROOT, Settings

SOURCE_LABEL = "org.opspilot.mcp.source"
CONTAINER_UID = "10001:10001"
DOCKERFILE = "infra/mcp/Dockerfile"
# What the image is built from (infra/mcp/Dockerfile.dockerignore keeps the build context to these).
SOURCE_DIRS = ("apps/api", "packages", "services/simulator")
SOURCE_FILES = ("pyproject.toml", "uv.lock", DOCKERFILE)
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})  # noqa: S104 - matched, never bound
# Variables the container runtime's CLI itself may need; none of them reaches the container.
_CLI_PASSTHROUGH = (
    "PATH",
    "HOME",
    "LANG",
    "TMPDIR",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "DOCKER_CERT_PATH",
    "DOCKER_TLS_VERIFY",
)
# Process variables child_env passes to a local Python child that mean nothing inside the container.
_HOST_ONLY = frozenset({"PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "VIRTUAL_ENV", "SYSTEMROOT"})


class ContainerUnavailable(RuntimeError):
    """The container runtime or the MCP image cannot be used; the message says what to do."""


def source_digest(root: Path = REPO_ROOT) -> str:
    """SHA-256 over the Python sources and build files the image is made from (paths and contents, sorted)."""
    h = hashlib.sha256()
    files = [root / f for f in SOURCE_FILES]
    for d in SOURCE_DIRS:
        files += sorted(p for p in (root / d).rglob("*.py") if "__pycache__" not in p.parts)
    for path in sorted(set(files)):
        if path.is_file():
            h.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def _host(value: str, alias: str) -> str:
    return alias if value.strip("[]") in LOOPBACK else value


def _url(value: str, alias: str) -> str:
    parts = urlsplit(value)
    if not parts.hostname or parts.hostname not in LOOPBACK:
        return value
    netloc = alias + (f":{parts.port}" if parts.port else "")
    return urlunsplit(parts._replace(netloc=netloc))


def container_env(env: dict[str, str], settings: Settings) -> dict[str, str]:
    """The server's environment inside the container: ``child_env`` without host-process variables, with loopback
    addresses of the services it uses (Postgres, Ollama, OTLP) pointed at the host alias."""
    out = {k: v for k, v in env.items() if k not in _HOST_ONLY}
    alias = settings.mcp_container_host
    if "DB_HOST" in out:
        out["DB_HOST"] = _host(out["DB_HOST"], alias)
    for key in ("OLLAMA_BASE_URL", "OTEL_EXPORTER_OTLP_ENDPOINT"):
        if key in out:
            out[key] = _url(out[key], alias)
    return out


def runtime_path(settings: Settings) -> str:
    path = shutil.which(settings.mcp_container_runtime)
    if not path:
        raise ContainerUnavailable(
            f"MCP_ISOLATION=container needs the {settings.mcp_container_runtime!r} CLI on PATH (Docker Desktop, "
            "Docker Engine or another Docker-compatible runtime); set MCP_ISOLATION=process to run the servers as "
            "local processes"
        )
    return path


def image_source(settings: Settings) -> str | None:
    """The source digest the local image was built from, or None when the image does not exist."""
    proc = subprocess.run(  # noqa: S603 - fixed argument list, no shell
        [
            runtime_path(settings),
            "image",
            "inspect",
            "--format",
            f'{{{{index .Config.Labels "{SOURCE_LABEL}"}}}}',
            settings.mcp_container_image,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def check_image(settings: Settings) -> None:
    built = image_source(settings)
    if built is None:
        raise ContainerUnavailable(
            f"MCP image {settings.mcp_container_image} is not built; run `make mcp-image` (images are never pulled)"
        )
    if built != source_digest():
        raise ContainerUnavailable(
            f"MCP image {settings.mcp_container_image} was built from different source code; run `make mcp-image`"
        )


def hardening_args(settings: Settings, profile: str) -> list[str]:
    """``docker run`` options shared by the servers and by the isolation test."""
    args = [
        "run",
        "--rm",
        "-i",
        "--init",
        "--pull",
        "never",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev,size=16m",  # noqa: S108 - a tmpfs inside the container
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        CONTAINER_UID,
        "--memory",
        settings.mcp_container_memory,
        "--pids-limit",
        "256",
        "--label",
        f"org.opspilot.mcp.profile={profile}",
    ]
    if settings.mcp_container_network:
        args += ["--network", settings.mcp_container_network]
    else:
        args += ["--add-host", f"{settings.mcp_container_host}:host-gateway"]
    return args


def container_params(env: dict[str, str], settings: Settings, profile: str) -> StdioServerParameters:
    """Launch parameters for one MCP server in a container. ``env`` is the server's ``child_env``."""
    check_image(settings)
    inner = container_env(env, settings)
    args = hardening_args(settings, profile)
    for name in sorted(inner):
        args += ["-e", name]  # by name: the value is read from the CLI's environment, never from argv
    args += [settings.mcp_container_image, "serve", "--profile", profile]
    cli_env = {k: v for k in _CLI_PASSTHROUGH if (v := os.environ.get(k))}
    cli_env.update(inner)
    return StdioServerParameters(command=runtime_path(settings), args=args, env=cli_env)


def build_image(settings: Settings) -> int:
    """``docker build`` the MCP image from the checkout, labelled with its source digest."""
    cmd = [
        runtime_path(settings),
        "build",
        "--file",
        str(REPO_ROOT / DOCKERFILE),
        "--label",
        f"{SOURCE_LABEL}={source_digest()}",
        "--tag",
        settings.mcp_container_image,
        str(REPO_ROOT),
    ]
    print("building", settings.mcp_container_image, file=sys.stderr)
    return subprocess.run(cmd, check=False).returncode  # noqa: S603 - fixed argument list, no shell
