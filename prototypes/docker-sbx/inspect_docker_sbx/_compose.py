"""Turn a host-resolved Compose project into the project run inside the VM."""

from hashlib import sha256
from pathlib import Path
from typing import Any, NamedTuple

import yaml

EXTENSION = "x-inspect-sbx"
"""Top-level Compose extension holding the provider's settings."""

PROXY = "http://gateway.docker.internal:3128"
"""Docker Sandboxes' forward proxy, as seen from the VM and its containers."""

CA_TARGET = "/etc/inspect-sbx/proxy-ca.pem"

DEFAULT_CPUS = 2
DEFAULT_MEMORY = "2g"
_UNITS = {"": 1, "b": 1, "k": 2**10, "m": 2**20, "g": 2**30, "t": 2**40}


def memory_bytes(memory: str) -> int:
    """Bytes in an sbx `--memory` value such as `512m` or `2g` (binary units)."""
    text = memory.strip().lower().removesuffix("ib").removesuffix("b")
    number, unit = (text[:-1], text[-1]) if text[-1:].isalpha() else (text, "")
    if unit not in _UNITS or not number.replace(".", "", 1).isdigit():
        raise ValueError(f"Invalid memory size: {memory!r}")
    return int(float(number) * _UNITS[unit])


class SbxSettings(NamedTuple):
    allow: tuple[str, ...]
    """Hostnames reachable over HTTPS with GET and HEAD. Empty means offline."""
    cpus: int
    memory: str
    default_service: str
    services: tuple[str, ...]


def read_settings(compose_file: str) -> SbxSettings:
    """Read `x-inspect-sbx` and the service order from the raw Compose file."""
    raw = yaml.safe_load(Path(compose_file).read_text())
    if not isinstance(raw, dict) or not isinstance(raw.get("services"), dict):
        raise ValueError(f"{compose_file} defines no services")
    ext = raw.get(EXTENSION) or {}
    unknown = set(ext) - {"allow", "cpus", "memory"}
    if unknown:
        raise ValueError(f"Unknown {EXTENSION} keys: {sorted(unknown)}")
    allow = tuple(ext.get("allow") or ())
    for host in allow:
        if not isinstance(host, str) or not host or any(c in host for c in "/:*?[] "):
            raise ValueError(
                f"{EXTENSION}.allow entries must be plain hostnames (HTTPS on 443 is "
                f"implied): {host!r}"
            )
    services = tuple(raw["services"])
    flagged = [
        name
        for name, svc in raw["services"].items()
        if isinstance(svc, dict) and svc.get("x-default")
    ]
    if len(flagged) > 1:
        raise ValueError(f"More than one service sets x-default: {flagged}")
    default = (
        flagged[0] if flagged else ("default" if "default" in services else services[0])
    )
    return SbxSettings(
        allow=allow,
        cpus=int(ext.get("cpus", DEFAULT_CPUS)),
        memory=str(ext.get("memory", DEFAULT_MEMORY)),
        default_service=default,
        services=(default, *(s for s in services if s != default)),
    )


def service_images(config: dict[str, Any], build_project: str) -> dict[str, str]:
    """Image each service runs, using Compose's naming for built images."""
    return {
        name: svc.get("image") or f"{build_project}-{name}"
        for name, svc in config["services"].items()
    }


def transfer_tag(image: str) -> str:
    """A plain local tag for `image`.

    `docker save`/`load` keep tags but not repository digests, so a
    digest-pinned reference would not resolve inside the VM.
    """
    return f"inspect-sbx-image/{sha256(image.encode()).hexdigest()[:16]}:latest"


def host_references(config: dict[str, Any]) -> list[str]:
    """Settings that name host files, which do not exist inside the VM."""
    problems: list[str] = []
    for name, svc in config["services"].items():
        for volume in svc.get("volumes") or []:
            if volume.get("type") == "bind":
                problems.append(f"service {name}: bind mount {volume.get('source')}")
    for key in ("configs", "secrets"):
        for item, spec in (config.get(key) or {}).items():
            if isinstance(spec, dict) and "file" in spec:
                problems.append(f"{key} {item}: host file {spec['file']}")
    return problems


def guest_compose(
    config: dict[str, Any], images: dict[str, str], ca_source: str
) -> dict[str, Any]:
    """The Compose project to run inside the VM.

    `config` is the host's `docker compose config --format json` output. Builds
    happen on the host, so each service runs its prebuilt image with pulling
    disabled. Every service gets the sandbox proxy and its CA: HTTP allow rules
    are enforced only for requests that go through that proxy, and connections
    that bypass it fail closed.
    """
    problems = host_references(config)
    if problems:
        raise ValueError(
            "docker-sbx cannot use host files inside the VM: " + "; ".join(problems)
        )
    names = list(config["services"])
    no_proxy = ",".join(["localhost", "127.0.0.1", "::1", *names])
    proxy_env = {
        "HTTP_PROXY": PROXY,
        "HTTPS_PROXY": PROXY,
        "http_proxy": PROXY,
        "https_proxy": PROXY,
        "NO_PROXY": no_proxy,
        "no_proxy": no_proxy,
        "SSL_CERT_FILE": CA_TARGET,
        "REQUESTS_CA_BUNDLE": CA_TARGET,
        "PIP_CERT": CA_TARGET,
        "NODE_EXTRA_CA_CERTS": CA_TARGET,
    }
    services: dict[str, Any] = {}
    for name, svc in config["services"].items():
        svc = {k: v for k, v in svc.items() if k != "build"}
        svc["image"] = transfer_tag(images[name])
        svc["pull_policy"] = "never"
        svc["environment"] = {**(svc.get("environment") or {}), **proxy_env}
        svc["volumes"] = [
            *(svc.get("volumes") or []),
            {
                "type": "bind",
                "source": ca_source,
                "target": CA_TARGET,
                "read_only": True,
            },
        ]
        services[name] = svc
    guest = {k: v for k, v in config.items() if k not in ("name", "services")}
    guest["services"] = services
    # Let the guest project name its own networks and volumes.
    for key in ("networks", "volumes"):
        for spec in (guest.get(key) or {}).values():
            if isinstance(spec, dict) and not spec.get("external"):
                spec.pop("name", None)
    return guest
