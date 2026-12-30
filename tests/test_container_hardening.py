"""Drift guard for the hardened container images (#59).

Platform teams run closegate as non-root, from pinned base images, with a
read-only root filesystem. These checks read ``deploy/Dockerfile``,
``deploy/entrypoint.sh`` and the compose files so a later edit cannot quietly
bring back a root runtime stage, an unpinned base, an install script piped
into a shell, a start-up re-sync of the venv, or ``vite preview``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO_ROOT / "deploy" / "Dockerfile"
ENTRYPOINT = REPO_ROOT / "deploy" / "entrypoint.sh"
NGINX_TEMPLATE = REPO_ROOT / "deploy" / "nginx" / "closegate-web.conf.template"
NGINX_CONF = REPO_ROOT / "deploy" / "nginx" / "nginx.conf"
COMPOSE = REPO_ROOT / "docker-compose.yml"
COMPOSE_PROXY = REPO_ROOT / "docker-compose.proxy.yml"

RUNTIME_UID = "10001"
HARDENED_STAGES = ("engine", "agent", "web")


def _instructions() -> list[tuple[str, str]]:
    """(keyword, args) per Dockerfile instruction, comments dropped and
    backslash continuations joined."""
    lines: list[str] = []
    buf = ""
    for raw in DOCKERFILE.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        lines.append(buf + line)
        buf = ""
    out = []
    for line in lines:
        keyword, _, args = line.partition(" ")
        out.append((keyword.upper(), args.strip()))
    return out


def _stages() -> dict[str, dict]:
    """Stage name -> {"from": image, "body": [(keyword, args), ...]}."""
    stages: dict[str, dict] = {}
    current = None
    for keyword, args in _instructions():
        if keyword == "FROM":
            m = re.match(r"(\S+)(?:\s+AS\s+(\S+))?", args, re.IGNORECASE)
            assert m, args
            current = {"from": m.group(1), "body": []}
            stages[m.group(2) or m.group(1)] = current
        elif current is not None:
            current["body"].append((keyword, args))
    return stages


def _effective_user(stage: str, stages: dict[str, dict]) -> str | None:
    """The USER a stage ends with, following FROM <earlier stage> chains."""
    info = stages[stage]
    user = None
    if info["from"] in stages:
        user = _effective_user(info["from"], stages)
    for keyword, args in info["body"]:
        if keyword == "USER":
            user = args
    return user


def test_every_external_base_image_is_pinned_by_digest():
    stages = _stages()
    for name, info in stages.items():
        image = info["from"]
        if image in stages:  # FROM an earlier stage
            continue
        assert re.search(r"@sha256:[0-9a-f]{64}$", image), (
            f"stage {name!r} uses {image!r}, which is not pinned by digest"
        )
        assert ":latest@" not in image, f"stage {name!r} pins a :latest tag"


def test_uv_comes_from_pinned_image_not_install_script():
    text = DOCKERFILE.read_text()
    assert "install.sh" not in text
    assert not re.search(r"curl[^\n]*\|\s*(ba)?sh", text), "curl piped into a shell"
    copies = [a for k, a in _instructions() if k == "COPY" and "/usr/local/bin/uv" in a]
    assert copies, "uv binary is not copied into the base image"
    stages = _stages()
    for args in copies:
        m = re.search(r"--from=(\S+)", args)
        assert m, args
        source = stages.get(m.group(1), {"from": m.group(1)})["from"]
        assert source.startswith("ghcr.io/astral-sh/uv:"), source
        assert "@sha256:" in source, source


@pytest.mark.parametrize("stage", HARDENED_STAGES)
def test_runtime_stage_runs_as_fixed_unprivileged_uid(stage: str):
    user = _effective_user(stage, _stages())
    assert user is not None, f"{stage} has no USER instruction and runs as root"
    uid, _, gid = user.partition(":")
    assert uid == RUNTIME_UID, f"{stage} runs as {user!r}"
    assert gid == RUNTIME_UID, f"{stage} runs as {user!r}"


def test_base_creates_runtime_user_and_owns_data_dir():
    base = " ".join(args for k, args in _stages()["base"]["body"] if k == "RUN")
    assert f"--uid {RUNTIME_UID}" in base
    assert f"--gid {RUNTIME_UID}" in base
    assert f"chown {RUNTIME_UID}:{RUNTIME_UID} /data" in base


def test_web_stage_serves_static_files_without_vite_preview():
    web = _stages()["web"]
    assert "nginx-unprivileged" in web["from"]
    body = " ".join(args for _, args in web["body"])
    assert "vite" not in body
    assert "npx" not in body
    assert "/usr/share/nginx/html" in body
    # The nginx config renders into /tmp and keeps its runtime writes there,
    # so the root filesystem can be read-only.
    assert "NGINX_ENVSUBST_OUTPUT_DIR=/tmp" in body
    conf = NGINX_CONF.read_text()
    assert "pid        /tmp/nginx.pid;" in conf
    assert "include /tmp/closegate-web.conf;" in conf


def test_web_proxies_api_to_agent_with_prefix_stripped():
    template = NGINX_TEMPLATE.read_text()
    assert "listen       ${CLOSEGATE_WEB_PORT};" in template
    assert "http://${VITE_AGENT_HOST}:${VITE_AGENT_PORT}" in template
    assert "rewrite ^/api/(.*)$ /$1 break;" in template
    assert "location = /healthz" in template
    # Chat streams server-sent events; buffering would hold them back.
    assert "proxy_buffering off;" in template


def test_entrypoint_never_resyncs_or_runs_vite_preview():
    text = ENTRYPOINT.read_text()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    runs = re.findall(r"\buv run\b[^\n]*", code)
    assert runs, "entrypoint no longer starts anything through uv"
    for run in runs:
        assert run.startswith("uv run --no-sync"), f"start-up may re-sync the venv: {run!r}"
    assert "vite preview" not in code


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader that accepts compose's ``!reset`` / ``!override`` tags."""


def _compose_tag(loader: yaml.SafeLoader, _suffix: str, node: yaml.Node):
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    return loader.construct_scalar(node)


_ComposeLoader.add_multi_constructor("!", _compose_tag)


def _compose(path: Path) -> dict:
    return yaml.load(path.read_text(), Loader=_ComposeLoader)  # noqa: S506 - SafeLoader subclass


@pytest.mark.parametrize("service", HARDENED_STAGES)
def test_compose_service_is_hardened(service: str):
    svc = _compose(COMPOSE)["services"][service]
    assert svc.get("read_only") is True
    assert "/tmp" in svc.get("tmpfs", [])
    assert svc.get("cap_drop") == ["ALL"]
    assert "no-new-privileges:true" in svc.get("security_opt", [])
    assert svc["build"]["target"] == service
    # Only /data (engine + agent) is a writable mount besides the /tmp tmpfs.
    for volume in svc.get("volumes", []):
        assert volume.split(":")[1] == "/data", volume


def test_compose_proxy_overlay_pins_oauth2_proxy():
    svc = _compose(COMPOSE_PROXY)["services"]["oauth2-proxy"]
    image = svc["image"]
    assert ":latest" not in image
    assert re.search(r":v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}$", image), image
    assert svc.get("read_only") is True
    assert svc.get("cap_drop") == ["ALL"]
    assert "no-new-privileges:true" in svc.get("security_opt", [])


@pytest.mark.parametrize("stage", ("engine", "agent"))
def test_python_runtime_keeps_uv_cache_on_writable_tmp(stage: str):
    # The runtime user has no writable home; with a read-only root filesystem
    # `uv run` must find its cache under the /tmp tmpfs.
    body = " ".join(args for k, args in _stages()[stage]["body"] if k == "ENV")
    assert "UV_CACHE_DIR=/tmp/" in body


def test_entrypoint_only_creates_engine_db_dir_for_engine_modes():
    code = ENTRYPOINT.read_text()
    top_level = [
        line
        for line in code.splitlines()
        if line.startswith("mkdir") and not line.lstrip().startswith("#")
    ]
    assert not top_level, "a top-level mkdir runs for every SERVICE, agent included"
