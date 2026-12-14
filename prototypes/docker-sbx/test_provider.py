"""Tests that need no hypervisor or Docker sign-in."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import anyio
import inspect_docker_sbx as provider
import psutil
import pytest
from inspect_docker_sbx._compose import (
    CA_TARGET,
    guest_compose,
    memory_bytes,
    read_settings,
    service_images,
    transfer_tag,
)
from inspect_docker_sbx._host import (
    REQUIRED_SETTINGS,
    kit_problems,
    secret_problems,
    setting_problems,
)
from inspect_docker_sbx._policy import (
    foreign_grants,
    global_grants,
    has_global_deny_all,
)


@pytest.fixture(params=["asyncio", "trio"])
def anyio_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


# Shapes copied from `sbx policy ls --json` (sbx 0.56.0) after `policy init deny-all`.
DENY_ALL = {
    "id": "default-deny-all",
    "policy_name": "default-deny-all",
    "scope": "global",
    "resource_type": "network",
    "decision": "deny",
    "resources": ["**"],
    "origin": "local",
    "status": "active — Implicit fallback when no applicable policy decides the request.",
}
FS_ALLOW = {
    "id": "default-fs-read-allow-all",
    "scope": "global",
    "resource_type": "filesystem:read",
    "decision": "allow",
    "resources": ["**"],
    "origin": "local",
    "status": "active",
}


def allow(
    scope: str, resource: str, kind: str = "network", origin: str = "local"
) -> dict[str, Any]:
    return {
        "id": f"{scope}-{resource}",
        "scope": scope,
        "resource_type": kind,
        "decision": "allow",
        "resources": [resource],
        "origin": origin,
        "status": "active",
    }


def test_deny_all_with_no_grants_passes() -> None:
    rules = [FS_ALLOW, DENY_ALL, allow("sandbox:other", "x.org:443")]
    assert has_global_deny_all(rules)
    assert global_grants(rules) == []


def test_missing_deny_all_fallback_is_detected() -> None:
    assert not has_global_deny_all([FS_ALLOW])


@pytest.mark.parametrize(
    "rule",
    [
        allow("global", "example.org:443"),
        allow("global", "pypi.org:443", kind="http"),
        allow("global", "**", origin="org"),
        allow("kit:foo", "registry.npmjs.org", origin="kit"),
    ],
)
def test_grants_outside_the_sandbox_are_foreign(rule: dict[str, Any]) -> None:
    rules = [DENY_ALL, rule, allow("sandbox:me", "pypi.org:443", kind="http")]
    assert global_grants(rules)
    assert len(foreign_grants(rules, "me")) == 1


def test_inactive_rules_are_ignored() -> None:
    rule = {**allow("global", "x.org"), "status": "inactive (governance)"}
    assert global_grants([DENY_ALL, rule]) == []


def write(tmp_path: Path, text: str) -> str:
    path = tmp_path / "compose.yaml"
    path.write_text(text)
    return str(path)


def test_settings_put_default_service_first(tmp_path: Path) -> None:
    settings = read_settings(
        write(
            tmp_path,
            "x-inspect-sbx: {allow: [pypi.org], memory: 4g}\n"
            "services:\n  web: {image: a}\n  agent: {image: b, x-default: true}\n",
        )
    )
    assert settings.services == ("agent", "web")
    assert settings.allow == ("pypi.org",)
    assert settings.memory == "4g"


@pytest.mark.parametrize("entry", ["https://pypi.org", "*.pypi.org", "pypi.org:443"])
def test_allow_entries_must_be_hostnames(tmp_path: Path, entry: str) -> None:
    with pytest.raises(ValueError, match="plain hostnames"):
        read_settings(
            write(
                tmp_path,
                f"x-inspect-sbx: {{allow: ['{entry}']}}\nservices: {{a: {{image: x}}}}\n",
            )
        )


CONFIG: dict[str, Any] = {
    "name": "inspect-sbx-build-abc",
    "services": {
        "agent": {"build": {"context": "/host/dir"}, "environment": {"A": "1"}},
        "web": {
            "image": "python@sha256:00",
            "volumes": [{"type": "volume", "source": "data", "target": "/d"}],
        },
    },
    "networks": {"default": {"name": "inspect-sbx-build-abc_default"}},
    "volumes": {"data": {"name": "inspect-sbx-build-abc_data"}},
}


def test_guest_compose_uses_transferred_images_and_proxy() -> None:
    images = service_images(CONFIG, "inspect-sbx-build-abc")
    guest = guest_compose(CONFIG, images, "/guest/ca.pem")
    agent = guest["services"]["agent"]
    assert "build" not in agent
    assert agent["image"] == transfer_tag("inspect-sbx-build-abc-agent")
    assert guest["services"]["web"]["image"] == transfer_tag("python@sha256:00")
    assert agent["pull_policy"] == "never"
    assert agent["environment"]["A"] == "1"
    assert agent["environment"]["HTTPS_PROXY"].endswith(":3128")
    assert agent["environment"]["NO_PROXY"].endswith("agent,web")
    assert agent["volumes"][-1]["target"] == CA_TARGET
    assert "name" not in guest and "name" not in guest["networks"]["default"]


def test_guest_compose_rejects_host_binds() -> None:
    config = {
        "services": {
            "a": {
                "image": "x",
                "volumes": [
                    {"type": "bind", "source": "/home/me/.ssh", "target": "/k"}
                ],
            }
        }
    }
    with pytest.raises(ValueError, match="bind mount /home/me/.ssh"):
        guest_compose(config, {"a": "x"}, "/ca")


def fake_sbx(rules: list[dict[str, Any]], calls: list[tuple[str, ...]]) -> Any:
    async def sbx(*args: str, timeout: int = 120, input: str | None = None) -> str:
        calls.append(args)
        if args[:2] == ("policy", "ls"):
            return json.dumps({"rules": rules})
        return ""

    return sbx


@pytest.mark.anyio
async def test_inherited_grant_stops_before_granting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []
    rules = [DENY_ALL, allow("global", "example.org:443")]
    monkeypatch.setattr(provider, "sbx", fake_sbx(rules, calls))
    with pytest.raises(provider.SbxError, match="inherited egress grants"):
        await provider.grant_egress("me", ("pypi.org",))
    assert not any(call[:2] == ("policy", "allow") for call in calls)


@pytest.mark.anyio
async def test_permissive_global_policy_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(provider, "sbx", fake_sbx([FS_ALLOW], []))
    with pytest.raises(provider.SbxError, match="not deny-all"):
        await provider.check_global_policy()


@pytest.mark.anyio
async def test_uninitialised_global_policy_names_the_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def sbx(*args: str, timeout: int = 120, input: str | None = None) -> str:
        raise provider.SbxError(
            "sbx policy ls --json: error: global network policy has not been "
            "initialized  try: sbx policy init <allow-all|balanced|deny-all>"
        )

    monkeypatch.setattr(provider, "sbx", sbx)
    with pytest.raises(provider.SbxError, match=r"Run `sbx policy init deny-all`\.$"):
        await provider.check_global_policy()


@pytest.mark.anyio
async def test_cancel_during_create_removes_vm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    compose = write(tmp_path, "services: {a: {image: x}}\n")
    monkeypatch.setitem(
        provider._prepared,
        compose,
        provider.Prepared(
            read_settings(compose), tmp_path / "images.tar", "{}", "kit@sha256:0"
        ),
    )
    creating, removed = anyio.Event(), anyio.Event()
    names: list[str] = []

    async def sbx(*args: str, timeout: int = 120, input: str | None = None) -> str:
        if args[0] == "create":
            names.append(args[2])
            creating.set()
            await anyio.sleep_forever()
        if args[0] == "rm":
            assert args[2] == names[0]
            removed.set()
        return ""

    monkeypatch.setattr(provider, "sbx", sbx)
    monkeypatch.setattr(provider, "check_host_integrations", AsyncMock())
    async with anyio.create_task_group() as tg:
        tg.start_soon(provider.DockerSbx.sample_init, "t", compose, {})
        await creating.wait()
        tg.cancel_scope.cancel()
    assert removed.is_set()


@pytest.mark.anyio
async def test_vm_not_detached_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    compose = write(tmp_path, "services: {a: {image: x}}\n")
    monkeypatch.setitem(
        provider._prepared,
        compose,
        provider.Prepared(
            read_settings(compose), tmp_path / "images.tar", "{}", "kit@sha256:0"
        ),
    )
    calls: list[tuple[str, ...]] = []

    async def sbx(*args: str, timeout: int = 120, input: str | None = None) -> str:
        calls.append(args)
        if args[0] == "inspect":
            return json.dumps(
                {"state": "running", "detached": False, "kits": ["kit@sha256:0"]}
            )
        return ""

    monkeypatch.setattr(provider, "sbx", sbx)
    monkeypatch.setattr(provider, "check_host_integrations", AsyncMock())
    with pytest.raises(provider.SbxError, match="not running detached"):
        await provider.DockerSbx.sample_init("t", compose, {})
    assert calls[-1][:2] == ("rm", "-f")
    assert not any(call[:2] == ("policy", "allow") for call in calls)


@pytest.mark.parametrize(
    ("text", "size"), [("512m", 512 * 2**20), ("2g", 2 * 2**30), ("1.5GiB", 3 * 2**29)]
)
def test_memory_bytes(text: str, size: int) -> None:
    assert memory_bytes(text) == size


@pytest.mark.parametrize(
    ("cpus", "ram_gib", "expected"), [(8, 30, 11), (8, 64, 16), (2, 2, 1), (16, 16, 6)]
)
def test_default_concurrency(
    monkeypatch: pytest.MonkeyPatch, cpus: int, ram_gib: int, expected: int
) -> None:
    monkeypatch.setattr(provider, "effective_cpu_count", lambda: cpus)
    monkeypatch.setattr(
        psutil,
        "virtual_memory",
        lambda: type("vm", (), {"total": ram_gib * 2**30})(),
    )
    assert provider.DockerSbx.default_concurrency() == expected


def setting(key: str, value: Any) -> dict[str, Any]:
    return {"key": key, "value": value, "source": "default", "description": "d"}


def reviewed_settings() -> list[dict[str, Any]]:
    return [setting(k, v) for k, v in REQUIRED_SETTINGS.items()] + [
        setting("telemetry.disabled", False)
    ]


def test_reviewed_settings_pass() -> None:
    assert setting_problems(reviewed_settings()) == []


def test_risky_default_is_refused() -> None:
    settings = [
        setting("browser.enabled", True) if s["key"] == "browser.enabled" else s
        for s in reviewed_settings()
    ]
    [problem] = setting_problems(settings)
    assert "sbx settings set browser.enabled false" in problem


def test_unknown_setting_is_accepted() -> None:
    # Reviewing new sbx features is the user's responsibility.
    settings = [*reviewed_settings(), setting("usb.passthrough", True)]
    assert setting_problems(settings) == []


def test_missing_required_setting_is_refused() -> None:
    settings = [s for s in reviewed_settings() if s["key"] != "browser.enabled"]
    assert "browser.enabled is missing" in setting_problems(settings)[0]


EMPTY_SECRETS: dict[str, Any] = {
    "secrets": [],
    "custom_secrets": [],
    "shadowed_services": [],
    "env_only_count": 0,
}


def test_secrets_scoped_to_other_sandboxes_pass() -> None:
    listing = {
        **EMPTY_SECRETS,
        "secrets": [{"scope": "other", "type": "service", "name": "github"}],
    }
    assert secret_problems(listing, {"other"}) == []


@pytest.mark.parametrize(
    "listing",
    [
        {**EMPTY_SECRETS, "secrets": [{"scope": "global", "name": "github"}]},
        {**EMPTY_SECRETS, "custom_secrets": [{"scope": "(global)", "name": "x"}]},
        {**EMPTY_SECRETS, "env_only_count": 1},
    ],
)
def test_secrets_reaching_new_sandboxes_are_refused(listing: dict[str, Any]) -> None:
    assert secret_problems(listing, {"other"})


SHELL_KIT: dict[str, Any] = {
    "schemaVersion": "3",
    "kind": "sandbox",
    "name": "shell",
    "displayName": "Shell",
    "description": "d",
    "sourceURL": "u",
    "licenses": ["Apache-2.0"],
    "sandbox": {"image": "i", "entrypoint": ["bash"], "command": {"default": []}},
}


def test_plain_kit_passes() -> None:
    assert kit_problems(SHELL_KIT) == []


@pytest.mark.parametrize(
    "kit",
    [
        {**SHELL_KIT, "capabilities": [{"type": "com.docker.sandbox/ssh-agent@1"}]},
        {**SHELL_KIT, "sandbox": {**SHELL_KIT["sandbox"], "mounts": []}},
        {**SHELL_KIT, "kind": "mixin"},
    ],
)
def test_kit_with_more_is_refused(kit: dict[str, Any]) -> None:
    assert kit_problems(kit)
