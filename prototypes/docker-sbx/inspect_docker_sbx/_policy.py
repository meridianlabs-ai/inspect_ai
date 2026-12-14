"""Checks on Docker Sandboxes policy listings (`sbx policy ls --json`).

Docker Sandboxes combines allow rules from every applicable policy: global,
sandbox-scoped, kit and organization. A sandbox-scoped allow can therefore only
add egress. Inspect's per-sample grants give the intended egress only when the
machine-wide fallback is deny-all and nothing else grants network or HTTP
access.
"""

from typing import Any

DENY_ALL_POLICY = "default-deny-all"

Rule = dict[str, Any]


def _active(rule: Rule) -> bool:
    # Inactive rules are hidden by default; treat anything not marked
    # inactive as effective.
    return not str(rule.get("status", "active")).startswith("inactive")


def _describe(rule: Rule) -> str:
    return (
        f"{rule.get('decision')} {rule.get('resource_type')} "
        f"{','.join(rule.get('resources') or [])} "
        f"(scope={rule.get('scope')}, origin={rule.get('origin')}, id={rule.get('id')})"
    )


def _is_egress_allow(rule: Rule) -> bool:
    # Filesystem rules govern host mounts, which Inspect never requests.
    # Any other allow (network, http, or a type added later) is treated as
    # egress.
    return (
        _active(rule)
        and rule.get("decision") == "allow"
        and not str(rule.get("resource_type", "")).startswith("filesystem")
    )


def has_global_deny_all(rules: list[Rule]) -> bool:
    """Whether the machine-wide network fallback is the deny-all preset."""
    return any(
        _active(rule)
        and rule.get("policy_name") == DENY_ALL_POLICY
        and rule.get("scope") == "global"
        and rule.get("decision") == "deny"
        and rule.get("resource_type") == "network"
        and "**" in (rule.get("resources") or [])
        for rule in rules
    )


def global_grants(rules: list[Rule]) -> list[str]:
    """Egress allow rules that are not scoped to one sandbox.

    Use on the unfiltered listing (`sbx policy ls --json`). Rules scoped to
    other sandboxes are ignored: they do not apply to new sandboxes.
    """
    return [
        _describe(rule)
        for rule in rules
        if _is_egress_allow(rule)
        and not str(rule.get("scope", "")).startswith("sandbox:")
    ]


def foreign_grants(rules: list[Rule], sandbox: str) -> list[str]:
    """Egress allow rules applying to `sandbox` that Inspect did not scope to it.

    Use on the listing for one sandbox (`sbx policy ls SANDBOX --json`), which
    includes global, kit and organization rules.
    """
    return [
        _describe(rule)
        for rule in rules
        if _is_egress_allow(rule) and rule.get("scope") != f"sandbox:{sandbox}"
    ]


Grant = tuple[str, str, tuple[str, ...]]
"""(resource_type, resource, sorted HTTP methods) of one allow rule."""


def scoped_grants(rules: list[Rule], sandbox: str) -> set[Grant]:
    """What the allow rules scoped to `sandbox` grant, methods included.

    Methods matter: a second rule for a granted host that allows POST widens
    egress without adding a destination.
    """
    return {
        (
            str(rule.get("resource_type")),
            resource,
            tuple(sorted(str(m).upper() for m in rule.get("methods") or ())),
        )
        for rule in rules
        if _is_egress_allow(rule) and rule.get("scope") == f"sandbox:{sandbox}"
        for resource in rule.get("resources") or []
    }
