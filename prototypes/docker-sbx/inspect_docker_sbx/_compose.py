"""Turn a host-resolved Compose project into the project run inside the VM."""

import copy
import stat
from hashlib import sha256
from pathlib import Path
from typing import Any, NamedTuple

import yaml

EXTENSION = "x-inspect_docker_sbx"
"""Top-level Compose extension holding the provider's settings."""

OLD_EXTENSION = "x-inspect-sbx"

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


class NetworkRule(NamedTuple):
    """One `sbx policy allow|deny network` rule, as written in the Compose file.

    The provider passes it to sbx unchanged, adding only `--sandbox <vm>`, so the
    syntax and matching are sbx's own (see `sbx policy allow network --help`).
    """

    decision: str
    """`allow` or `deny`."""
    resources: tuple[str, ...]
    method: tuple[str, ...] = ()
    """HTTP methods, or `ANY`. Setting it makes an HTTP rule, which the sandbox
    proxy checks per request; otherwise the rule allows any TCP traffic."""
    path: str | None = None
    query: tuple[str, ...] = ()
    protocol: str | None = None

    def args(self) -> list[str]:
        """The rule's `sbx policy <decision> network` options and resources."""
        args: list[str] = []
        if self.method:
            args += ["--method", ",".join(self.method)]
        if self.path:
            args += ["--path", self.path]
        for query in self.query:
            args += ["--query", query]
        if self.protocol:
            args += ["--protocol", self.protocol]
        return [*args, ",".join(self.resources)]


_RULE_KEYS = {"allow", "deny", "method", "path", "query", "protocol"}


def _strings(value: Any, where: str) -> tuple[str, ...]:
    items = [value] if isinstance(value, str) else value
    if (
        not isinstance(items, list)
        or not items
        or not all(isinstance(i, str) and i for i in items)
    ):
        raise ValueError(f"{where} must be a string or a non-empty list of strings")
    return tuple(items)


def _network_rule(spec: Any, index: int) -> NetworkRule:
    where = f"{EXTENSION}.network[{index}]"
    if not isinstance(spec, dict):
        raise ValueError(f"{where} must be a mapping")
    if unknown := set(spec) - _RULE_KEYS:
        raise ValueError(f"{where}: unknown keys {sorted(unknown)}")
    decisions = [d for d in ("allow", "deny") if d in spec]
    if len(decisions) != 1:
        raise ValueError(f"{where} needs exactly one of `allow` or `deny`")
    decision = decisions[0]
    return NetworkRule(
        decision=decision,
        resources=_strings(spec[decision], f"{where}.{decision}"),
        method=_strings(spec["method"], f"{where}.method") if "method" in spec else (),
        path=str(spec["path"]) if "path" in spec else None,
        query=_strings(spec["query"], f"{where}.query") if "query" in spec else (),
        protocol=str(spec["protocol"]) if "protocol" in spec else None,
    )


class SbxSettings(NamedTuple):
    network: tuple[NetworkRule, ...]
    """sbx network rules for each sample's VM. Empty means offline.

    `allow_domains` (named as in the k8s sandbox) is shorthand for one plain
    `allow` rule for those hosts; `network` takes sbx rules as written.
    """
    cpus: int
    memory: str
    disk: str
    default_service: str
    services: tuple[str, ...]


def read_settings(compose_file: str) -> SbxSettings:
    """Read the provider's extension and the service order from the raw Compose file."""
    raw = yaml.safe_load(Path(compose_file).read_text())
    if not isinstance(raw, dict) or not isinstance(raw.get("services"), dict):
        raise ValueError(f"{compose_file} defines no services")
    if OLD_EXTENSION in raw:
        raise ValueError(
            f"{compose_file}: {OLD_EXTENSION} was renamed to {EXTENSION}; egress "
            "rules now go under its `network` key"
        )
    ext = raw.get(EXTENSION) or {}
    if unknown := set(ext) - {"allow_domains", "network", "cpus", "memory", "disk"}:
        raise ValueError(f"Unknown {EXTENSION} keys: {sorted(unknown)}")
    specs = ext.get("network") or []
    if not isinstance(specs, list):
        raise ValueError(f"{EXTENSION}.network must be a list of rules")
    network = tuple(_network_rule(spec, i) for i, spec in enumerate(specs))
    # TODO: plain host rules allow domain fronting, any HTTP method and direct
    # connections that skip the proxy. Investigate the ramifications and decide
    # whether allow_domains should mean GET/HEAD HTTP rules instead.
    if "allow_domains" in ext:
        domains = _strings(ext["allow_domains"], f"{EXTENSION}.allow_domains")
        network = (NetworkRule("allow", domains), *network)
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
        network=network,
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
