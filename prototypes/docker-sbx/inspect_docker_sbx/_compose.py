"""Turn a host-resolved Compose project into the project run inside the VM."""

import copy
import re
import stat
from hashlib import sha256
from pathlib import Path
from typing import Any, NamedTuple

import yaml

EXTENSION = "x-inspect_docker_sbx"
"""Top-level Compose extension holding the provider's settings."""

OLD_EXTENSION = "x-inspect-sbx"

_LABEL = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?"
_DOMAIN = re.compile(rf"^(\*\.)?({_LABEL}\.)+[a-z]([a-z0-9-]*[a-z0-9])?$")
"""A public DNS name: the last label starts with a letter, so IP literals fail."""
_LOCAL_SUFFIXES = (
    ".internal",
    ".local",
    ".localhost",
    ".localdomain",
    ".lan",
    ".home.arpa",
)
"""Names that resolve to the host or a private network rather than the internet."""

MAX_COPY_BYTES = 1 << 30
"""Largest total size of host files copied into each VM."""

_SENSITIVE_HOME_DIRS = (
    ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".sbx",
    ".config/gcloud", ".config/gh", ".local/state/sandboxes",
)  # fmt: skip
"""Credential and sbx state directories a copied bind may not overlap."""

PROXY = "http://gateway.docker.internal:3128"
"""Docker Sandboxes' forward proxy, as seen from the VM and its containers."""

CA_TARGET = "/etc/inspect-sbx/proxy-ca.pem"

DEFAULT_CPUS = 2
DEFAULT_MEMORY = "2g"
DEFAULT_DISK = "10g"
"""Size of the VM's Docker volume (images, containers, volumes); sbx's own default."""
_UNITS = {"": 1, "b": 1, "k": 2**10, "m": 2**20, "g": 2**30, "t": 2**40}


def memory_bytes(memory: str) -> int:
    """Bytes in an sbx `--memory` value such as `512m` or `2g` (binary units)."""
    text = memory.strip().lower().removesuffix("ib").removesuffix("b")
    number, unit = (text[:-1], text[-1]) if text[-1:].isalpha() else (text, "")
    if unit not in _UNITS or not number.replace(".", "", 1).isdigit():
        raise ValueError(f"Invalid memory size: {memory!r}")
    return int(float(number) * _UNITS[unit])


class SbxSettings(NamedTuple):
    allow_domains: tuple[str, ...]
    """Domains reachable over HTTPS with GET and HEAD. Empty means offline."""
    cpus: int
    memory: str
    disk: str
    default_service: str
    services: tuple[str, ...]


def domain_matches(pattern: str, host: str) -> bool:
    """Whether `host` is `pattern`, or one label below it for a `*.` pattern.

    This is how sbx matches the rules (checked against sbx 0.56.0): `*.x.org`
    matches `a.x.org` but neither `x.org` nor `a.b.x.org`.
    """
    host = host.lower()
    if pattern.startswith("*."):
        label, _, rest = host.partition(".")
        return bool(label) and rest == pattern[2:]
    return host == pattern


def read_settings(compose_file: str) -> SbxSettings:
    """Read the provider's extension and the service order from the raw Compose file."""
    raw = yaml.safe_load(Path(compose_file).read_text())
    if not isinstance(raw, dict) or not isinstance(raw.get("services"), dict):
        raise ValueError(f"{compose_file} defines no services")
    if OLD_EXTENSION in raw:
        raise ValueError(
            f"{compose_file}: {OLD_EXTENSION} was renamed to {EXTENSION}, and its "
            "`allow` key to `allow_domains`"
        )
    ext = raw.get(EXTENSION) or {}
    unknown = set(ext) - {"allow_domains", "cpus", "memory", "disk"}
    if unknown:
        raise ValueError(f"Unknown {EXTENSION} keys: {sorted(unknown)}")
    allow_domains = tuple(ext.get("allow_domains") or ())
    for domain in allow_domains:
        if (
            not isinstance(domain, str)
            or not _DOMAIN.match(domain)
            or domain.endswith(_LOCAL_SUFFIXES)
        ):
            raise ValueError(
                f"{EXTENSION}.allow_domains entries must be lowercase public domain "
                f"names, optionally starting with `*.`; HTTPS on port 443 is implied. "
                f"IP addresses and local names are refused: {domain!r}"
            )
    for key in ("memory", "disk"):
        if key in ext:
            memory_bytes(str(ext[key]))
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
        allow_domains=allow_domains,
        cpus=int(ext.get("cpus", DEFAULT_CPUS)),
        memory=str(ext.get("memory", DEFAULT_MEMORY)),
        disk=str(ext.get("disk", DEFAULT_DISK)),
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


def host_copies(config: dict[str, Any], guest_root: str) -> dict[str, str]:
    """Map each host file or directory the project reads to its copy in the VM.

    The VM has no host share, so bind mounts and file-based `configs` and
    `secrets` are copied in at sample start. Copies are never written back, so a
    writable bind mount is refused rather than silently losing writes.
    """
    sources: list[str] = []
    problems: list[str] = []
    has_binds = {
        name: any(v.get("type") == "bind" for v in svc.get("volumes") or [])
        for name, svc in config["services"].items()
    }
    for name, svc in config["services"].items():
        for entry in svc.get("volumes_from") or []:
            source, _, access = str(entry).partition(":")
            if access == "rw" and has_binds.get(source):
                problems.append(
                    f"service {name}: volumes_from {entry} makes {source}'s bind "
                    "mounts writable, but docker-sbx copies them and does not write "
                    "them back"
                )
        for volume in svc.get("volumes") or []:
            if volume.get("type") != "bind":
                continue
            source = str(volume.get("source"))
            if not volume.get("read_only"):
                problems.append(
                    f"service {name}: bind mount {source} is writable; docker-sbx "
                    "copies host files into the VM and does not write them back, so "
                    "mark it read_only"
                )
            sources.append(source)
    for key in ("configs", "secrets"):
        for spec in (config.get(key) or {}).values():
            if isinstance(spec, dict) and "file" in spec:
                sources.append(str(spec["file"]))
    for source in sources:
        try:
            mode = Path(source).stat().st_mode
        except OSError as ex:
            problems.append(f"host path {source}: {ex.strerror}")
            continue
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            problems.append(f"host path {source} is not a regular file or directory")
        elif reason := _sensitive(Path(source)):
            problems.append(f"host path {source} {reason}")
    if problems:
        raise ValueError("docker-sbx cannot copy host files: " + "; ".join(problems))
    unique = sorted(set(sources))
    return {source: f"{guest_root}/{i}" for i, source in enumerate(unique)}


def _sensitive(path: Path) -> str | None:
    """Why `path` may not be copied into a VM that has egress, if it may not."""
    path = path.resolve()
    home = Path.home().resolve()
    if path in (Path("/"), home):
        return "is the filesystem root or the home directory"
    for system in ("/proc", "/sys", "/dev"):
        if path == Path(system) or Path(system) in path.parents:
            return f"is under {system}"
    for rel in _SENSITIVE_HOME_DIRS:
        secret = home / rel
        if path == secret or secret in path.parents or path in secret.parents:
            return f"overlaps {secret}, which holds credentials or sbx state"
    return None


def guest_compose(
    config: dict[str, Any],
    images: dict[str, str],
    ca_source: str,
    copies: dict[str, str],
) -> dict[str, Any]:
    """The Compose project to run inside the VM.

    `config` is the host's `docker compose config --format json` output. Builds
    happen on the host, so each service runs its prebuilt image with pulling
    disabled. Every service gets the sandbox proxy and its CA: HTTP allow rules
    are enforced only for requests that go through that proxy, and connections
    that bypass it fail closed. Host paths are replaced by their copies in the
    VM (`copies`, from `host_copies`).
    """
    config = copy.deepcopy(config)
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
            {**v, "source": copies[v["source"]]} if v.get("type") == "bind" else v
            for v in svc.get("volumes") or []
        ] + [
            {
                "type": "bind",
                "source": ca_source,
                "target": CA_TARGET,
                "read_only": True,
            }
        ]
        services[name] = svc
    guest = {k: v for k, v in config.items() if k not in ("name", "services")}
    guest["services"] = services
    for key in ("configs", "secrets"):
        for item, spec in (guest.get(key) or {}).items():
            if isinstance(spec, dict) and "file" in spec:
                guest[key][item] = {**spec, "file": copies[spec["file"]]}
    # Let the guest project name its own networks and volumes.
    for key in ("networks", "volumes"):
        for spec in (guest.get(key) or {}).values():
            if isinstance(spec, dict) and not spec.get("external"):
                spec.pop("name", None)
    return guest
