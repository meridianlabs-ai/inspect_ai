"""Tests that need no hypervisor or Docker sign-in."""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import anyio
import inspect_docker_sbx as provider
import psutil
import pytest
from inspect_docker_sbx._compose import (
    CA_TARGET,
    DEFAULT_DISK,
    NetworkRule,
    guest_compose,
    host_copies,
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
            "x-inspect_docker_sbx: {memory: 4g}\n"
            "services:\n  web: {image: a}\n  agent: {image: b, x-default: true}\n",
        )
    )
    assert settings.services == ("agent", "web")
    assert settings.network == ()
    assert settings.memory == "4g"
    assert settings.disk == DEFAULT_DISK


def test_network_rules_pass_through_to_sbx(tmp_path: Path) -> None:
    compose = write(
        tmp_path,
        """
x-inspect_docker_sbx:
  network:
    - allow: [pypi.org:443, files.pythonhosted.org:443]
      method: [GET, HEAD]
    - allow: "**.example.com"
      method: ANY
      path: /api/**
      query: [v=1]
    - allow: 10.0.0.0/8
      protocol: both
    - deny: bad.example.com
services: {a: {image: x}}
""",
    )
    rules = read_settings(compose).network
    assert [(r.decision, r.args()) for r in rules] == [
        ("allow", ["--method", "GET,HEAD", "pypi.org:443,files.pythonhosted.org:443"]),
        (
            "allow",
            [
                "--method",
                "ANY",
                "--path",
                "/api/**",
                "--query",
                "v=1",
                "**.example.com",
            ],
        ),
        ("allow", ["--protocol", "both", "10.0.0.0/8"]),
        ("deny", ["bad.example.com"]),
    ]


def test_allow_domains_is_one_plain_allow_rule(tmp_path: Path) -> None:
    compose = write(
        tmp_path,
        """
x-inspect_docker_sbx:
  allow_domains: [pypi.org, "*.pythonhosted.org"]
  network:
    - deny: upload.pypi.org
services: {a: {image: x}}
""",
    )
    rules = read_settings(compose).network
    assert [(r.decision, r.args()) for r in rules] == [
        ("allow", ["pypi.org,*.pythonhosted.org"]),
        ("deny", ["upload.pypi.org"]),
    ]


@pytest.mark.parametrize("domains", ["[]", "[1]", "{a: b}"])
def test_malformed_allow_domains_are_refused(tmp_path: Path, domains: str) -> None:
    compose = write(
        tmp_path,
        f"x-inspect_docker_sbx: {{allow_domains: {domains}}}\nservices: {{a: {{image: x}}}}\n",
    )
    with pytest.raises(ValueError, match="allow_domains must be"):
        read_settings(compose)


@pytest.mark.parametrize(
    ("rules", "error"),
    [
        ("{allow: x.org, deny: y.org}", "exactly one of"),
        ("{method: [GET]}", "exactly one of"),
        ("{allow: x.org, methods: [GET]}", "unknown keys"),
        ("{allow: []}", "non-empty list of strings"),
        ("x.org", "must be a mapping"),
    ],
)
def test_malformed_network_rules_are_refused(
    tmp_path: Path, rules: str, error: str
) -> None:
    compose = write(
        tmp_path,
        f"x-inspect_docker_sbx: {{network: [{rules}]}}\nservices: {{a: {{image: x}}}}\n",
    )
    with pytest.raises(ValueError, match=error):
        read_settings(compose)


def test_old_extension_name_is_refused(tmp_path: Path) -> None:
    compose = write(
        tmp_path, "x-inspect-sbx: {allow: [pypi.org]}\nservices: {a: {image: x}}\n"
    )
    with pytest.raises(ValueError, match="renamed to x-inspect_docker_sbx"):
        read_settings(compose)


def test_unknown_extension_keys_are_refused(tmp_path: Path) -> None:
    compose = write(
        tmp_path,
        "x-inspect_docker_sbx: {allowed_domains: [pypi.org]}\nservices: {a: {image: x}}\n",
    )
    with pytest.raises(ValueError, match="Unknown x-inspect_docker_sbx keys"):
        read_settings(compose)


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
    guest = guest_compose(CONFIG, images, "/guest/ca.pem", {})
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


def bind(source: Path | str, read_only: bool = True) -> dict[str, Any]:
    return {
        "type": "bind",
        "source": str(source),
        "target": "/t",
        "read_only": read_only,
    }


def test_host_files_are_copied_and_rewritten(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "app.conf").write_text("x")
    config: dict[str, Any] = {
        "services": {
            "a": {"image": "x", "volumes": [bind(tmp_path / "data")]},
            "b": {"image": "y", "volumes": [bind(tmp_path / "data")]},
        },
        "configs": {"app": {"file": str(tmp_path / "app.conf")}},
    }
    copies = host_copies(config, "/g/files")
    assert copies == {
        str(tmp_path / "app.conf"): "/g/files/0",
        str(tmp_path / "data"): "/g/files/1",
    }
    guest = guest_compose(config, {"a": "x", "b": "y"}, "/ca", copies)
    assert guest["services"]["a"]["volumes"][0]["source"] == "/g/files/1"
    assert guest["services"]["b"]["volumes"][0]["source"] == "/g/files/1"
    assert guest["services"]["a"]["volumes"][0]["read_only"] is True
    assert guest["configs"]["app"]["file"] == "/g/files/0"
    assert config["configs"]["app"]["file"] == str(tmp_path / "app.conf")


def test_writable_bind_is_refused(tmp_path: Path) -> None:
    config = {"services": {"a": {"volumes": [bind(tmp_path, read_only=False)]}}}
    with pytest.raises(ValueError, match="writable.*mark it read_only"):
        host_copies(config, "/g")


@pytest.mark.parametrize("source", ["missing", "/dev/null"])
def test_bind_source_must_be_file_or_directory(tmp_path: Path, source: str) -> None:
    config = {"services": {"a": {"volumes": [bind(tmp_path / source)]}}}
    with pytest.raises(ValueError, match="cannot copy host files"):
        host_copies(config, "/g")


def test_volumes_from_rw_on_a_bind_is_refused(tmp_path: Path) -> None:
    config = {
        "services": {
            "a": {"volumes": [bind(tmp_path)]},
            "b": {"volumes_from": ["a:rw"]},
            "c": {"volumes_from": ["a:ro", "a"]},
        }
    }
    with pytest.raises(ValueError, match="volumes_from a:rw") as error:
        host_copies(config, "/g")
    assert "service c" not in str(error.value)


@pytest.mark.parametrize("rel", ["", ".ssh", ".ssh/keys", ".local", ".sbx"])
def test_sensitive_host_paths_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rel: str
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / rel).mkdir(parents=True, exist_ok=True)
    config = {"services": {"a": {"volumes": [bind(tmp_path / rel)]}}}
    with pytest.raises(ValueError, match="home directory|overlaps"):
        host_copies(config, "/g")


def test_system_paths_are_refused() -> None:
    config = {"services": {"a": {"volumes": [bind("/proc/self")]}}}
    with pytest.raises(ValueError, match="under /proc"):
        host_copies(config, "/g")


def test_archive_refuses_fifos(tmp_path: Path) -> None:
    import os

    data = tmp_path / "data"
    data.mkdir()
    os.mkfifo(data / "pipe")
    with pytest.raises(ValueError, match="not a file, directory or link"):
        provider._archive({str(data): f"{provider.GUEST_FILES}/0"}, tmp_path / "t.tar")


def test_archive_refuses_too_much_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(provider, "MAX_COPY_BYTES", 10)
    data = tmp_path / "data"
    data.mkdir()
    (data / "big").write_bytes(b"x" * 11)
    with pytest.raises(ValueError, match="exceed"):
        provider._archive({str(data): f"{provider.GUEST_FILES}/0"}, tmp_path / "t.tar")


@pytest.mark.parametrize(
    ("df", "error"),
    [
        ("", "cannot read"),
        ("abc", "cannot read"),
        ("0", "cannot read"),
        ("5000", "larger"),
    ],
)
def test_docker_size_check(df: str, error: str) -> None:
    with pytest.raises(provider.SbxError, match=error):
        provider.check_docker_size("vm", df, "4k")


def test_docker_size_within_disk_passes() -> None:
    provider.check_docker_size("vm", "4096\n", "4k")


def test_archive_keeps_symlinks_as_links(tmp_path: Path) -> None:
    import tarfile

    data = tmp_path / "data"
    data.mkdir()
    (data / "f").write_text("hello")
    (data / "link").symlink_to("/etc/passwd")
    target = tmp_path / "files.tar"
    provider._archive({str(data): f"{provider.GUEST_FILES}/0"}, target)
    with tarfile.open(target) as tar:
        members = {m.name: m for m in tar.getmembers()}
    assert members["files/0/f"].isfile()
    assert members["files/0/link"].issym()
    assert members["files/0/link"].linkname == "/etc/passwd"


PYPI = NetworkRule("allow", ("pypi.org:443",), method=("GET", "HEAD"))


def fake_sbx(rules: list[dict[str, Any]], calls: list[tuple[str, ...]]) -> Any:
    async def sbx(*args: str, **_: Any) -> str:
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
        await provider.grant_egress("me", (PYPI,))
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
    async def sbx(*args: str, **_: Any) -> str:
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

    async def sbx(*args: str, **_: Any) -> str:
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

    async def sbx(*args: str, **_: Any) -> str:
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


@pytest.mark.anyio
async def test_grant_passes_rules_and_records_their_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []
    scoped = allow("sandbox:me", "pypi.org:443", kind="http")
    listings = [[DENY_ALL], [DENY_ALL, scoped]]

    async def sbx(*args: str, **_: Any) -> str:
        calls.append(args)
        if args[:2] == ("policy", "ls"):
            return json.dumps({"rules": listings.pop(0)})
        return ""

    monkeypatch.setattr(provider, "sbx", sbx)
    monkeypatch.setattr(
        provider, "policy_decision", AsyncMock(return_value={"allowed": False})
    )
    granted = await provider.grant_egress("me", (PYPI,))
    assert granted == {scoped["id"]}
    assert (
        "policy", "allow", "network", "--sandbox", "me",
        "--method", "GET,HEAD", "pypi.org:443",
    ) in calls  # fmt: skip


class FakeEnv:
    """Stands in for a DockerSbx environment in sample_cleanup."""

    def __init__(self, name: str, granted: frozenset[str] = frozenset()) -> None:
        self.name = name
        self.granted = granted

    def as_type(self, _: type) -> "FakeEnv":
        return self


def prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ext: str = "") -> str:
    compose = write(tmp_path, f"{ext}services: {{a: {{image: x}}}}\n")
    monkeypatch.setitem(
        provider._prepared,
        compose,
        provider.Prepared(
            read_settings(compose), tmp_path / "images.tar", "{}", "kit@sha256:0"
        ),
    )
    return compose


PYPI_RULE = allow("sandbox:vm1", "pypi.org:443", kind="http")
GRANTED = frozenset({PYPI_RULE["id"]})


def audit_sbx(
    calls: list[tuple[str, ...]],
    rules: list[dict[str, Any]],
    allowed: Sequence[str] = (),
) -> Any:
    async def sbx(*args: str, **kwargs: Any) -> str:
        calls.append(args)
        if args[:2] == ("policy", "log"):
            return json.dumps({"allowed": [{"host": h} for h in allowed]})
        if args[:2] == ("policy", "ls"):
            return json.dumps({"rules": [DENY_ALL, *rules]})
        return ""

    return sbx


async def cleanup(granted: frozenset[str] = GRANTED, interrupted: bool = False) -> None:
    await provider.DockerSbx.sample_cleanup(
        "t", "unused", {"a": cast(Any, FakeEnv("vm1", granted))}, interrupted
    )


def allowed_by_rules(*hosts: str) -> Any:
    async def allowed_now(name: str, host: str) -> bool:
        return host in hosts

    return allowed_now


@pytest.mark.anyio
async def test_cleanup_accepts_egress_the_rules_allow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        provider, "sbx", audit_sbx(calls, [PYPI_RULE], ["pypi.org:443"])
    )
    monkeypatch.setattr(provider, "allowed_now", allowed_by_rules("pypi.org:443"))
    await cleanup()
    assert calls[0] == ("stop", "vm1")
    assert calls[-1] == ("rm", "-f", "vm1")


@pytest.mark.anyio
async def test_cleanup_refuses_egress_the_rules_do_not_allow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []
    logged = ["pypi.org:443", "example.org:443"]
    monkeypatch.setattr(provider, "sbx", audit_sbx(calls, [PYPI_RULE], logged))
    monkeypatch.setattr(provider, "allowed_now", allowed_by_rules("pypi.org:443"))
    with pytest.raises(provider.SbxError, match=r"allowed example\.org:443, which"):
        await cleanup()
    assert calls[-1] == ("rm", "-f", "vm1")


@pytest.mark.parametrize(
    ("rules", "error"),
    [
        (
            [
                PYPI_RULE,
                allow("sandbox:vm1", "pypi.org:443", kind="http") | {"id": "x"},
            ],
            "rule added during the sample",
        ),
        ([PYPI_RULE, allow("global", "github.com:443")], "not made by docker-sbx"),
        ([], "rule removed during the sample"),
    ],
)
@pytest.mark.anyio
async def test_cleanup_refuses_rule_changes(
    monkeypatch: pytest.MonkeyPatch, rules: list[dict[str, Any]], error: str
) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(provider, "sbx", audit_sbx(calls, rules))
    with pytest.raises(provider.SbxError, match=error):
        await cleanup()
    assert calls[-1] == ("rm", "-f", "vm1")


@pytest.mark.anyio
async def test_cleanup_removes_the_vm_when_the_audit_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    async def sbx(*args: str, **kwargs: Any) -> str:
        calls.append(args)
        if args[:2] == ("policy", "ls"):
            raise provider.SbxError("daemon unreachable")
        return ""

    monkeypatch.setattr(provider, "sbx", sbx)
    with pytest.raises(provider.SbxError, match="daemon unreachable"):
        await cleanup()
    assert calls[-1] == ("rm", "-f", "vm1")


@pytest.mark.anyio
async def test_interrupted_cleanup_only_removes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(provider, "sbx", audit_sbx(calls, [], ["example.org:443"]))
    await cleanup(interrupted=True)
    assert calls == [("rm", "-f", "vm1")]


@pytest.mark.anyio
async def test_create_sets_the_docker_disk_size(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    compose = prepare(tmp_path, monkeypatch, "x-inspect_docker_sbx: {disk: 4g}\n")
    envs: list[dict[str, str] | None] = []

    async def sbx(*args: str, env: dict[str, str] | None = None, **_: Any) -> str:
        if args[0] == "create":
            envs.append(env)
            raise provider.SbxError("stop after create")
        return ""

    monkeypatch.setattr(provider, "sbx", sbx)
    monkeypatch.setattr(provider, "check_host_integrations", AsyncMock())
    with pytest.raises(provider.SbxError, match="stop after create"):
        await provider.DockerSbx.sample_init("t", compose, {})
    assert envs == [{"DOCKER_SANDBOXES_DOCKER_SIZE": "4g"}]
