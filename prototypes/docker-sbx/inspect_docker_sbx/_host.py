"""Checks on sbx host integrations: settings, stored secrets and the VM kit.

Settings are a denylist of features known to be dangerous for evals
(reviewed against sbx 0.56.0 on Linux and macOS). Other settings are not checked: users are
responsible for reviewing features added by new sbx releases.
"""

from typing import Any

REQUIRED_SETTINGS: dict[str, Any] = {
    # A container can ask the proxy to open a URL in the host browser.
    "browser.enabled": False,
    "claude.chrome": False,
    "claude.remoteControl": False,
    "clipboard.imagePaste": False,
    "clipboard.textCopy": False,
    "clipboard.textPaste": False,
    "ssh.agentForwardingEnabled": False,
    # Would let a mount expose sbx's own state and credentials. docker-sbx
    # creates VMs without mounts, but the guard costs nothing to keep.
    "mounts.allowSensitiveState": False,
    "secret.allowPlaintextHTTP": "none",
    # A shortcut would make `shell` resolve to another kit. The provider pins
    # the kit by digest, but a set shortcut means someone expects otherwise.
    "kit.shortcuts.shell": "",
}
"""Known-dangerous settings and the value each must have.

Each is reachable from a sample or exposes host data or credentials.
"""


def setting_problems(settings: list[dict[str, Any]]) -> list[str]:
    """Known-dangerous settings in `sbx settings ls --json` that are not off.

    A required key missing from the listing (e.g. renamed by a new release) is
    a problem too, since its state cannot be confirmed.
    """
    problems: list[str] = []
    seen = set()
    for item in settings:
        key, value = item.get("key"), item.get("value")
        seen.add(key)
        if key in REQUIRED_SETTINGS and value != REQUIRED_SETTINGS[key]:
            problems.append(
                f"{key} is {value!r} ({item.get('source')}); run "
                f"`sbx settings set {key} {_cli_value(REQUIRED_SETTINGS[key])}`"
            )
    for key in REQUIRED_SETTINGS.keys() - seen:
        problems.append(f"{key} is missing from `sbx settings ls`; cannot confirm it")
    return problems


def _cli_value(value: Any) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    return repr(value) if value == "" else str(value)


def secret_problems(listing: dict[str, Any], other_sandboxes: set[str]) -> list[str]:
    """Secrets from `sbx secret ls --json` that a new sandbox could be given.

    The listing does not say which hosts a service secret applies to, so any
    secret not scoped to another existing sandbox counts.
    """
    problems: list[str] = []
    for kind in ("secrets", "custom_secrets"):
        for secret in listing.get(kind) or []:
            if secret.get("scope") not in other_sandboxes:
                problems.append(
                    f"{secret.get('name')} ({secret.get('type')}, scope "
                    f"{secret.get('scope')!r}) would be injected into sample requests"
                )
    if listing.get("env_only_count"):
        problems.append(
            f"{listing['env_only_count']} secrets come from environment variables"
        )
    return problems


KIT_FIELDS = frozenset(
    {
        "schemaVersion",
        "kind",
        "name",
        "displayName",
        "description",
        "sourceURL",
        "licenses",
        "sandbox",
    }
)
KIT_SANDBOX_FIELDS = frozenset({"image", "entrypoint", "command"})


def kit_problems(kit: dict[str, Any]) -> list[str]:
    """Fields of a resolved kit spec beyond a plain image and command.

    Capabilities, credentials, mounts, network rules and environment all come
    through other fields, so anything outside this set is refused.
    """
    problems = [f"kit declares {k!r}" for k in sorted(kit.keys() - KIT_FIELDS)]
    sandbox = kit.get("sandbox") or {}
    problems += [
        f"kit sandbox declares {k!r}"
        for k in sorted(sandbox.keys() - KIT_SANDBOX_FIELDS)
    ]
    if kit.get("kind") != "sandbox":
        problems.append(f"kit kind is {kit.get('kind')!r}")
    return problems
