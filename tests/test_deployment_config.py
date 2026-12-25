"""Structural guards for the self-hosted deployment files.

These tests encode the mistakes issue #96 calls out: a scheduler without the
collector's permission environment, a missing FreshRSS healthcheck, a Docker
socket mount, or an image-level ENTRYPOINT that turns the collector override
into arguments to supercronic.
"""

from __future__ import annotations

import os
from pathlib import Path
import platform
import stat
import subprocess

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILES = (
    "compose.yml",
    "compose.production.yml",
    "compose.mcp.yml",
    "docker-compose.yml",
)


def load_compose(name: str) -> dict:
    return yaml.safe_load((REPO_ROOT / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def production() -> dict:
    return load_compose("compose.production.yml")


@pytest.fixture(scope="module")
def mcp() -> dict:
    return load_compose("compose.mcp.yml")


def test_scheduler_is_a_long_running_service(production: dict) -> None:
    scheduler = production["services"]["scheduler"]

    assert "profiles" not in scheduler
    assert scheduler["restart"] == "unless-stopped"
    assert scheduler["entrypoint"] == ["/usr/local/bin/dailyinfo-scheduler"]
    assert "ports" not in scheduler


def test_scheduler_uses_the_same_image_as_the_collector(production: dict) -> None:
    assert (
        production["services"]["scheduler"]["image"]
        == production["services"]["collector"]["image"]
    )


def test_freshrss_reuses_the_configured_account(production: dict) -> None:
    freshrss = production["services"]["freshrss"]
    scheduler_env = production["services"]["scheduler"]["environment"]
    collector_env = production["services"]["collector"]["environment"]
    expected = "${FRESHRSS_USER:-collector}"

    # An already-installed data directory ignores FRESHRSS_INSTALL, so the
    # account must also be exported to every service that reads the SQLite DB.
    assert expected in freshrss["environment"]["FRESHRSS_INSTALL"]
    for env in (scheduler_env, collector_env):
        assert env["FRESHRSS_USER"] == expected
        assert env["USER"] == expected


def test_freshrss_web_ui_is_loopback_by_default(production: dict) -> None:
    ports = production["services"]["freshrss"]["ports"]

    assert ports == ["${FRESHRSS_BIND_ADDRESS:-127.0.0.1}:${FRESHRSS_PORT:-8081}:80"]


def test_freshrss_service_does_not_treat_the_username_as_cli_options(
    production: dict,
) -> None:
    # The image entrypoint passes FRESHRSS_USER straight to create-user.php;
    # a plain username there aborts the container before Apache starts.
    assert "FRESHRSS_USER" not in production["services"]["freshrss"]["environment"]


def test_freshrss_refresh_and_install_settings_are_env_controlled(
    production: dict,
) -> None:
    env = production["services"]["freshrss"]["environment"]

    assert env["CRON_MIN"] == "${FRESHRSS_CRON_MIN:-7,22,37,52}"
    assert "${FRESHRSS_LANGUAGE:-zh-cn}" in env["FRESHRSS_INSTALL"]
    assert "${FRESHRSS_BASE_URL:-http://localhost}" in env["FRESHRSS_INSTALL"]


def test_scheduler_inherits_the_collector_permission_environment(
    production: dict,
) -> None:
    scheduler_env = production["services"]["scheduler"]["environment"]
    collector_env = production["services"]["collector"]["environment"]

    for key in (
        "TZ",
        "DAILYINFO_ENV",
        "DAILYINFO_DATA_ROOT",
        "FRESHRSS_USER",
        "USER",
        "DAILYINFO_PUBLICATION_GROUP_READ",
    ):
        assert scheduler_env[key] == collector_env[key], key


def test_scheduler_crontab_path_is_visible_to_healthchecks(production: dict) -> None:
    env = production["services"]["scheduler"]["environment"]

    # Docker healthchecks and `compose exec` do not inherit the entrypoint's
    # exports, so this must be part of the static environment.
    assert env["DAILYINFO_SCHEDULER_CRONTAB"].startswith("/etc/dailyinfo/crontab.")


def test_scheduler_waits_for_a_healthy_freshrss(production: dict) -> None:
    scheduler = production["services"]["scheduler"]
    freshrss = production["services"]["freshrss"]

    assert "healthcheck" in freshrss
    assert scheduler["depends_on"]["freshrss"]["condition"] == "service_healthy"


def test_scheduler_healthcheck_uses_the_wrapper(production: dict) -> None:
    test = production["services"]["scheduler"]["healthcheck"]["test"]

    assert "scripts.scheduler" in test
    assert "healthcheck" in test


def test_collector_takes_the_scheduler_lock(production: dict) -> None:
    command = production["services"]["collector"]["command"]

    assert "scripts.scheduler" in command
    assert "exec" in command
    assert command.index("exec") < command.index("scripts.cli")


def test_credentials_come_from_the_project_env(production: dict) -> None:
    scheduler = production["services"]["scheduler"]
    collector = production["services"]["collector"]
    scheduler_env = scheduler["environment"]
    collector_env = collector["environment"]

    # One source of truth: Compose interpolates the project .env directly.
    assert "env_file" not in scheduler
    assert "env_file" not in collector
    for key in (
        "DEEPSEEK_API_KEY",
        "GLM_API_KEY",
        "DAILYINFO_FALLBACK_MODEL",
        "OPENREVIEW_EMAIL",
        "OPENREVIEW_PASSWORD",
        "OPENREVIEW_USERNAME",
    ):
        assert key in scheduler_env
        assert key in collector_env
    assert "DISCORD_BOT_TOKEN" in scheduler_env
    assert "DISCORD_BOT_TOKEN" not in collector_env
    assert not any(key.startswith("DISCORD_") for key in collector_env)


def test_scheduler_never_mounts_the_mcp_key_directory(production: dict) -> None:
    volumes = production["services"]["scheduler"]["volumes"]

    assert not any("/run/secrets/dailyinfo" in str(volume) for volume in volumes)


def test_no_service_mounts_the_docker_socket() -> None:
    for name in COMPOSE_FILES:
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        assert "docker.sock" not in text, name


def test_producer_image_has_no_entrypoint() -> None:
    text = (REPO_ROOT / "Dockerfile.producer").read_text(encoding="utf-8")
    instructions = [
        line.strip().upper()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]

    assert not any(line.startswith("ENTRYPOINT") for line in instructions)
    assert "tzdata" in text
    assert "supercronic" in text
    assert "--no-dev" in text


def test_python_sources_are_readable_by_container_users() -> None:
    unreadable = sorted(
        path.name
        for path in (REPO_ROOT / "scripts").glob("*.py")
        if stat.S_IMODE(path.stat().st_mode) & 0o444 != 0o444
    )
    assert not unreadable


def test_bootstrap_converges_freshrss_cache_duration_max(tmp_path) -> None:
    path = REPO_ROOT / "deploy" / "bootstrap.sh"
    text = path.read_text(encoding="utf-8")

    assert "cache_duration_max" in text
    assert "3600" in text

    if platform.system() != "Darwin":
        pytest.skip("bootstrap.sh chown steps require root off macOS")

    data_root = tmp_path / "data"
    secrets = tmp_path / "secrets"
    config = data_root / "freshrss" / "data" / "config.php"
    config.parent.mkdir(parents=True)
    config.write_text(
        "<?php\nreturn array(\n"
        "    'limits' => array(\n"
        "        'cache_duration_max' => 86400,\n"
        "    ),\n"
        ");\n",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["DAILYINFO_DATA_ROOT"] = str(data_root)
    env["DAILYINFO_MCP_SECRETS_DIR"] = str(secrets)
    result = subprocess.run(
        ["sh", str(path)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "skipping chown" in result.stdout
    rewritten = config.read_text(encoding="utf-8")
    assert "3600" in rewritten
    assert "86400" not in rewritten


def test_bootstrap_script_prepares_the_bind_mounts() -> None:
    path = REPO_ROOT / "deploy" / "bootstrap.sh"
    text = path.read_text(encoding="utf-8")

    assert path.stat().st_mode & 0o111
    for directory in ("freshrss/data", "publications", "deliveries", "state"):
        assert directory in text
    assert "$root/conference/stats" in text
    group_read_lines = [
        line for line in text.splitlines() if line.startswith("chgrp -R 10001")
    ]
    assert group_read_lines
    assert '"$root/conference/stats"' in group_read_lines[0]
    assert any(
        line.startswith("chmod -R g+rX") and "$root/conference/stats" in line
        for line in text.splitlines()
    )


def test_compose_entrypoint_includes_both_stacks() -> None:
    compose = load_compose("compose.yml")

    assert compose["name"] == "dailyinfo"
    assert compose["include"] == ["compose.production.yml", "compose.mcp.yml"]


def test_legacy_compose_is_dev_scoped() -> None:
    legacy = load_compose("docker-compose.yml")
    freshrss = legacy["services"]["freshrss"]

    assert legacy["name"] == "dailyinfo-dev"
    assert freshrss["container_name"] == "dailyinfo-freshrss-dev"
    assert "dailyinfo-dev" in freshrss["volumes"][0]
    assert "DAILYINFO_DATA_ROOT" not in freshrss["volumes"][0]
    assert "dailyinfo_dev_net" in legacy["networks"]


def test_mcp_stays_read_only(mcp: dict) -> None:
    service = mcp["services"]["dailyinfo-mcp"]

    assert service["read_only"] is True
    assert service["user"] == "10001:10001"


def test_mcp_mounts_only_the_conference_stats_mirror_readonly(mcp: dict) -> None:
    service = mcp["services"]["dailyinfo-mcp"]

    assert (
        service["environment"]["DAILYINFO_MCP_CONFERENCE_STATS_DIR"]
        == "/data/conference/stats"
    )
    mounts = [
        volume
        for volume in service["volumes"]
        if isinstance(volume, dict) and volume.get("target") == "/data/conference/stats"
    ]
    assert len(mounts) == 1
    mount = mounts[0]
    assert mount["read_only"] is True
    assert mount["source"].endswith("/conference/stats")
    assert mount["bind"]["create_host_path"] is False


# ---------------------------------------------------------------------------
# RSSHub: the fetch backend for gov sources
# ---------------------------------------------------------------------------


def test_rsshub_is_a_long_running_internal_service(production: dict) -> None:
    rsshub = production["services"]["rsshub"]

    assert rsshub["restart"] == "unless-stopped"
    # Internal only: FreshRSS reaches it by name over the compose network.
    assert "ports" not in rsshub
    assert "profiles" not in rsshub


def test_rsshub_image_is_pinned_not_latest(production: dict) -> None:
    """FreshRSS pins 1.30.4; a floating tag would make gov parsing drift silently."""
    image = production["services"]["rsshub"]["image"]

    assert "latest" not in image
    assert ":" in image


def test_rsshub_mounts_private_routes_under_app(production: dict) -> None:
    """Node resolves node_modules upward from the file, so /routes cannot work.

    Verified: mounting at /routes fails with "Cannot find package 'cheerio'".
    """
    rsshub = production["services"]["rsshub"]
    mounts = [v for v in rsshub["volumes"] if isinstance(v, dict)]
    route_mounts = [v for v in mounts if "user-routes" in str(v.get("target", ""))]

    assert route_mounts, "private routes must be mounted"
    for mount in route_mounts:
        assert str(mount["target"]).startswith("/app/"), mount["target"]
    assert rsshub["environment"]["USER_ROUTES_PATH"] == route_mounts[0]["target"]


def test_rsshub_has_a_healthcheck_and_memory_cap(production: dict) -> None:
    rsshub = production["services"]["rsshub"]

    assert "healthcheck" in rsshub
    assert rsshub["mem_limit"] == "512m"


def test_freshrss_allowlists_every_internal_feed_host(production: dict) -> None:
    """FreshRSS 1.30's SSRF guard rejects private hosts unless allowlisted.

    Funding feeds are served by the compose-network RSSHub (http://rsshub:1200).
    Without the host:port in ``INTERNAL_HOST_ALLOWLIST`` every fetch fails with
    "URL is not allowed to be resolved" and the source silently yields zero
    items (SimplePie never reaches the route). Derived from the source config so
    moving a feed to another internal host keeps the guard honest.
    """
    from urllib.parse import urlparse

    from sources_config import load_config

    internal = set()
    for source in load_config(subscribed=False)["sources"]:
        parsed = urlparse(str(source.get("url") or ""))
        # A single-label host is a compose service name, not a public domain.
        if parsed.hostname and "." not in parsed.hostname:
            internal.add(f"{parsed.hostname}:{parsed.port or 80}")
    assert internal, "expected at least one compose-internal feed source"

    env = production["services"]["freshrss"]["environment"]
    allowlist = set(str(env.get("INTERNAL_HOST_ALLOWLIST", "")).split())
    missing = internal - allowlist

    assert not missing, (
        "FreshRSS INTERNAL_HOST_ALLOWLIST is missing internal feed hosts: "
        f"{sorted(missing)}"
    )


def test_the_private_route_file_exists_and_declares_a_namespace() -> None:
    route = REPO_ROOT / "deploy" / "rsshub-routes" / "dailyinfo.mjs"
    text = route.read_text(encoding="utf-8")

    assert "export const namespace" in text
    assert "export const routes" in text
    # `gov` is a built-in namespace; a collision aborts RSSHub at boot.
    assert route.stem != "gov"
    # Internal @/ aliases are build-time only and unavailable to a private .mjs.
    # Check import statements, not prose — the file explains this constraint.
    imports = [ln for ln in text.splitlines() if ln.strip().startswith("import ")]
    assert not [ln for ln in imports if "'@/" in ln or '"@/' in ln], imports
