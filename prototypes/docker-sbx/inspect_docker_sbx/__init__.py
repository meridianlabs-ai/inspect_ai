"""Inspect sandbox provider: each sample's Compose project in its own Docker Sandboxes microVM.

Usage: `sandbox=("docker-sbx", "compose.yaml")`. Egress is declared in the
Compose file under `x-inspect_docker_sbx.allow_domains` and granted to that
sample's VM only.
"""

import json
import logging
import os
import platform
import re
import shutil
import tarfile
import tempfile
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Any, Literal, overload
from uuid import uuid4

import anyio
import psutil

from inspect_ai._util.cpu import effective_cpu_count
from inspect_ai.util import (
    ExecResult,
    OutputLimitExceededError,
    SandboxEnvironment,
    SandboxEnvironmentConfigType,
    SandboxEnvironmentLimits,
    SandboxTimeoutError,
    SandboxUnavailableError,
    sandboxenv,
    subprocess,
)

from ._compose import (
    DEFAULT_MEMORY,
    MAX_COPY_BYTES,
    SbxSettings,
    domain_matches,
    guest_compose,
    host_copies,
    memory_bytes,
    read_settings,
    service_images,
    transfer_tag,
)
from ._host import kit_problems, secret_problems, setting_problems
from ._policy import foreign_grants, global_grants, has_global_deny_all, scoped_grants

logger = logging.getLogger(__name__)

PREFIX = "inspect-sbx-"
GUEST_DIR = "/home/agent/inspect-sbx"
GUEST_COMPOSE = f"{GUEST_DIR}/compose.json"
GUEST_CA = f"{GUEST_DIR}/proxy-ca.pem"
GUEST_FILES = f"{GUEST_DIR}/files"
"""Where copies of host files named by the Compose project go in the VM."""
COMPOSE = ["docker", "compose", "-p", "inspect", "-f", GUEST_COMPOSE]
ALLOWED_METHODS = "GET,HEAD"
MIN_SBX_VERSION = (0, 55, 0)
"""0.55.0 blocks a sandbox's network until its egress policy is installed, and fixes
GHSA-h7m7-wfj3-cprf (kit credential bindings)."""
KIT = "docker.io/sbx/shell"
"""Docker's plain shell kit: Docker engine and Compose, no agent or credentials."""
CONTROL_URL = "https://egress-control.invalid/"
"""A destination no rule should allow, used to confirm the deny fallback."""


class SbxError(RuntimeError):
    pass


async def sbx(
    *args: str,
    timeout: int = 120,
    input: str | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Run the sbx CLI and return stdout, raising on failure."""
    result = await subprocess(
        ["sbx", "--no-input", *args], input=input, timeout=timeout, env=env
    )
    if not result.success:
        raise SbxError(f"sbx {' '.join(args[:3])}: {result.stderr or result.stdout}")
    return result.stdout


async def sbx_json(*args: str) -> Any:
    return json.loads(await sbx(*args, "--json"))


async def host(*args: str, timeout: int = 600) -> str:
    result = await subprocess(list(args), timeout=timeout)
    if not result.success:
        raise SbxError(f"{' '.join(args[:4])}: {result.stderr or result.stdout}")
    return result.stdout


# ---------------------------------------------------------------- policy


async def check_global_policy() -> None:
    """Refuse to run unless the machine-wide sbx policy is deny-all with no grants."""
    try:
        rules = (await sbx_json("policy", "ls"))["rules"]
    except SbxError as ex:
        if "not been initialized" in str(ex):
            raise SbxError(
                "The global Docker Sandboxes network policy has not been initialised. "
                "Run `sbx policy init deny-all`."
            ) from ex
        raise
    if not has_global_deny_all(rules):
        raise SbxError(
            "The global Docker Sandboxes network policy is not deny-all. Per-sample "
            "grants are additive, so they cannot restrict egress under a permissive "
            "preset. Run `sbx policy reset` then `sbx policy init deny-all`."
        )
    grants = global_grants(rules)
    if grants:
        raise SbxError(
            "Machine-wide egress grants would apply to every sample: "
            + "; ".join(grants)
            + ". Remove them with `sbx policy rm network --id RULE_ID`."
        )


async def grant_egress(name: str, allow: tuple[str, ...]) -> None:
    """Grant HTTPS GET/HEAD to the `allow` domains for one VM, then verify it."""
    rules = (await sbx_json("policy", "ls", name))["rules"]
    if not has_global_deny_all(rules):
        raise SbxError(f"{name}: global policy is no longer deny-all")
    if foreign := foreign_grants(rules, name):
        raise SbxError(f"{name}: inherited egress grants: {'; '.join(foreign)}")

    if allow:
        # HTTP rules (rather than TCP host rules) make the proxy decrypt and
        # check the Host header and method, which stops domain fronting via an
        # allowed CDN name. Connections that bypass the proxy are refused.
        await sbx(
            "policy", "allow", "network", "--sandbox", name,
            "--method", ALLOWED_METHODS, "--path", "/**",
            ",".join(f"{h}:443" for h in allow),
        )  # fmt: skip

    if problems := grant_problems(
        (await sbx_json("policy", "ls", name))["rules"], name, allow
    ):
        raise SbxError(f"{name}: {'; '.join(problems)}")

    async def decision(*args: str) -> dict[str, Any]:
        result = await subprocess(
            [
                "sbx",
                "--no-input",
                "policy",
                "check",
                *args,
                "--sandbox",
                name,
                "--json",
            ],
            timeout=60,
        )
        try:
            out: dict[str, Any] = json.loads(result.stdout)
        except json.JSONDecodeError as ex:
            raise SbxError(f"policy check {args}: {result.stderr}") from ex
        if (out.get("governance") or {}).get("active"):
            raise SbxError(
                "Organization governance is active; local per-sample rules may not "
                "take effect. docker-sbx cannot verify egress under governance."
            )
        return out

    for domain in allow:
        h = domain.replace("*.", "inspect-check.", 1)
        if not (await decision("http", f"https://{h}/simple/"))["allowed"]:
            raise SbxError(f"{name}: GET https://{h}/ is not allowed after granting it")
        if (await decision("http", "--method", "POST", f"https://{h}/"))["allowed"]:
            raise SbxError(f"{name}: POST https://{h}/ is allowed")
    if (await decision("http", CONTROL_URL))["allowed"]:
        raise SbxError(f"{name}: control URL {CONTROL_URL} is allowed")


def grant_problems(
    rules: list[dict[str, Any]], name: str, allow: tuple[str, ...]
) -> list[str]:
    """Ways the rules applying to VM `name` differ from the grant for `allow`."""
    problems = [
        f"egress grant not made by docker-sbx: {g}" for g in foreign_grants(rules, name)
    ]
    expected = {("http", f"{d}:443", tuple(ALLOWED_METHODS.split(","))) for d in allow}
    if (actual := scoped_grants(rules, name)) != expected:
        problems.append(f"scoped grants {sorted(actual)} != {sorted(expected)}")
    return problems


def egress_outside_grant(log: dict[str, Any], allow: tuple[str, ...]) -> list[str]:
    """Destinations a VM's policy log shows were allowed but not granted."""
    unexpected = set()
    for entry in log.get("allowed") or []:
        host, _, port = str(entry.get("host", "")).rpartition(":")
        if port != "443" or not any(domain_matches(d, host) for d in allow):
            unexpected.add(str(entry.get("host")))
    return sorted(unexpected)


async def audit_egress(name: str, allow: tuple[str, ...]) -> list[str]:
    """Check a finished sample's egress against its grant.

    The grant is verified at sample start, but a global rule or an approval added
    during the sample would widen egress unseen. The VM is stopped first, so
    nothing reaches the network between this check and removal. The policy log
    records only `host:port`, so the rules are checked again as well: that is
    where a wider rule for a granted domain (more methods, or a TCP rule that
    permits domain fronting) shows up, if it is still in place.
    """
    await sbx("stop", name, timeout=120)
    problems = grant_problems(
        (await sbx_json("policy", "ls", name))["rules"], name, allow
    )
    log = await sbx_json("policy", "log", name, "--limit", "0")
    problems += [f"allowed {h}" for h in egress_outside_grant(log, allow)]
    return problems


async def check_sbx_version() -> None:
    out = await sbx("--version")
    match = re.search(r"v(\d+)\.(\d+)\.(\d+)", out)
    if not match:
        raise SbxError(f"Cannot read the sbx version from {out!r}")
    version = tuple(int(part) for part in match.groups())
    if version < MIN_SBX_VERSION:
        raise SbxError(
            f"sbx {'.'.join(map(str, version))} is older than the minimum "
            f"{'.'.join(map(str, MIN_SBX_VERSION))}; upgrade Docker Sandboxes."
        )


async def check_host_integrations() -> None:
    """Refuse unless sbx settings and stored secrets match what docker-sbx has reviewed."""
    problems = setting_problems(await sbx_json("settings", "ls"))
    others = {box.get("name") for box in await sbx_json("ls")}
    problems += secret_problems(await sbx_json("secret", "ls"), others - {None})
    if problems:
        raise SbxError(
            "Docker Sandboxes host integrations are not in the state docker-sbx "
            "requires:\n  - " + "\n  - ".join(problems)
        )


async def resolve_kit() -> str:
    """Pin the shell kit to its current digest and check what it declares."""
    manifest = json.loads(
        await host(
            "docker", "buildx", "imagetools", "inspect", f"{KIT}:latest",
            "--format", "{{json .Manifest}}", timeout=120,
        )
    )  # fmt: skip
    ref = f"{KIT}@{manifest['digest']}"
    kit = await sbx_json("kit", "inspect", ref, "--resolved")
    if problems := kit_problems(kit):
        raise SbxError(
            f"Kit {ref} declares more than docker-sbx has reviewed: {problems}"
        )
    return ref


# ---------------------------------------------------------------- task state


@dataclass
class Prepared:
    settings: SbxSettings
    images_tar: Path
    guest_compose: str
    kit: str
    files_tar: Path | None = None
    """Copies of the host files the project names, extracted under GUEST_DIR."""


_prepared: dict[str, Prepared] = {}


def _compose_path(config: SandboxEnvironmentConfigType | None) -> str:
    if not isinstance(config, str):
        raise ValueError(
            'docker-sbx needs a Compose file: sandbox=("docker-sbx", "compose.yaml")'
        )
    return str(Path(config).resolve())


async def _prepare(compose: str, kit: str) -> Prepared:
    """Pull and build on the host engine, then export the images once per task."""
    settings = read_settings(compose)
    project = "inspect-sbx-build-" + sha256(compose.encode()).hexdigest()[:10]
    base = ["docker", "compose", "-p", project, "-f", compose]
    config = json.loads(await host(*base, "config", "--format", "json"))
    await host(*base, "pull", "--ignore-buildable", "--policy", "missing", timeout=1800)
    await host(*base, "build", timeout=3600)
    images = service_images(config, project)
    copies = host_copies(config, GUEST_FILES)
    guest = guest_compose(config, images, GUEST_CA, copies)
    tmp = Path(tempfile.mkdtemp(prefix="inspect-sbx-"))
    try:
        files_tar = None
        if copies:
            files_tar = tmp / "files.tar"
            await anyio.to_thread.run_sync(_archive, copies, files_tar)
        tar = tmp / "images.tar"
        tags = []
        for image in sorted(set(images.values())):
            tags.append(transfer_tag(image))
            await host("docker", "tag", image, tags[-1])
        await host("docker", "save", "-o", str(tar), *tags, timeout=1800)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return Prepared(settings, tar, json.dumps(guest), kit, files_tar)


def _archive(copies: dict[str, str], tar_path: Path) -> None:
    """Archive each host source under its guest path, relative to GUEST_DIR.

    Symlinks inside a copied directory are archived as links, as a bind mount
    would show them, so nothing outside the named paths is read. Device nodes and
    FIFOs are refused here rather than failing to extract in every sample.
    """
    total = 0

    def check(info: tarfile.TarInfo) -> tarfile.TarInfo:
        nonlocal total
        if not (info.isfile() or info.isdir() or info.issym() or info.islnk()):
            raise ValueError(f"cannot copy {info.name}: not a file, directory or link")
        total += info.size
        if total > MAX_COPY_BYTES:
            raise ValueError(
                f"host files to copy exceed {MAX_COPY_BYTES >> 20} MiB at {info.name}"
            )
        return info

    with tarfile.open(tar_path, "w") as tar:
        for source, guest in copies.items():
            arcname = str(PurePosixPath(guest).relative_to(GUEST_DIR))
            tar.add(
                Path(source).resolve(), arcname=arcname, recursive=True, filter=check
            )


def _drop_prepared(compose: str) -> None:
    if old := _prepared.pop(compose, None):
        shutil.rmtree(old.images_tar.parent, ignore_errors=True)


async def _remove(name: str) -> None:
    with anyio.CancelScope(shield=True):
        try:
            await sbx("rm", "-f", name, timeout=180)
        except Exception as ex:
            logger.warning("Could not remove %s (check `sbx ls`): %s", name, ex)


# ---------------------------------------------------------------- provider


@sandboxenv("docker-sbx")
class DockerSbx(SandboxEnvironment):
    """One mountless Docker Sandboxes VM per sample; one environment per Compose service."""

    def __init__(
        self, name: str, service: str, container: str, working_dir: str
    ) -> None:
        super().__init__()
        self.name = name
        self.service = service
        self.container = container
        self.working_dir = working_dir

    @classmethod
    def config_files(cls) -> list[str]:
        return ["compose.yaml"]

    @classmethod
    def is_docker_compatible(cls) -> bool:
        # Bare Dockerfiles and generated default services are not supported.
        return False

    @classmethod
    def default_concurrency(cls) -> int:
        """Two per usable CPU, as the docker provider allows, capped by host memory.

        Each sample is a VM with its own kernel and engine, so memory is the
        usual limit: VMs at the default size may claim up to 75% of host RAM.
        Tasks that set a larger `memory` should lower `--max-sandboxes`.
        """
        by_cpu = 2 * effective_cpu_count()
        by_memory = int(0.75 * psutil.virtual_memory().total) // memory_bytes(
            DEFAULT_MEMORY
        )
        return max(1, min(by_cpu, by_memory))

    @classmethod
    async def task_init(
        cls, task_name: str, config: SandboxEnvironmentConfigType | None
    ) -> None:
        compose = _compose_path(config)
        if platform.system() == "Linux" and not os.access(
            "/dev/kvm", os.R_OK | os.W_OK
        ):
            raise SbxError("Docker Sandboxes needs read/write access to /dev/kvm.")
        for tool in ("sbx", "docker"):
            if not shutil.which(tool):
                raise SbxError(f"{tool} is not on PATH.")
        await check_sbx_version()
        await check_global_policy()
        await check_host_integrations()
        kit = await resolve_kit()
        _drop_prepared(compose)
        _prepared[compose] = await _prepare(compose, kit)

    @classmethod
    async def task_cleanup(
        cls, task_name: str, config: SandboxEnvironmentConfigType | None, cleanup: bool
    ) -> None:
        if isinstance(config, str):
            _drop_prepared(_compose_path(config))

    @classmethod
    async def cli_cleanup(cls, id: str | None) -> None:
        for box in await sbx_json("ls"):
            name = box.get("name", "")
            if name.startswith(PREFIX) and (id is None or id in name):
                await _remove(name)

    @classmethod
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        prepared = _prepared[_compose_path(config)]
        settings = prepared.settings
        name = PREFIX + uuid4().hex[:16]
        timings: dict[str, float] = {}
        mark = time.monotonic()

        def lap(step: str) -> None:
            nonlocal mark
            now = time.monotonic()
            timings[step] = round(now - mark, 2)
            mark = now

        # Settings can change during a run; recheck before each VM.
        await check_host_integrations()
        try:
            # No workspace path: the VM gets no host bind mount.
            await sbx(
                "create", "--name", name, "--skills", "off", "--static-mcp", "none",
                "--cpus", str(settings.cpus), "--memory", settings.memory,
                "--no-progress", prepared.kit,
                timeout=600,
                # Size of the VM's /var/lib/docker volume, read at creation.
                env={"DOCKER_SANDBOXES_DOCKER_SIZE": settings.disk},
            )  # fmt: skip
            # A local VM otherwise stops ~30s after its last exec session ends,
            # taking the Compose services down between commands. Detached mode
            # keeps it running until `sbx rm`.
            await sbx("run", "-d", "--name", name, timeout=180)
            lap("create")

            info = await sbx_json("inspect", name)
            if info.get("host_mounts") or info.get("runtime_mounts"):
                raise SbxError(f"{name} has host mounts: {info}")
            if info.get("kits") != [prepared.kit]:
                raise SbxError(f"{name} kits {info.get('kits')} != [{prepared.kit}]")
            if info.get("detached") is not True or info.get("state") != "running":
                raise SbxError(
                    f"{name} is not running detached (state={info.get('state')}, "
                    f"detached={info.get('detached')}); it would auto-stop when idle"
                )
            await grant_egress(name, settings.allow_domains)
            lap("policy")

            with prepared.images_tar.open("rb") as tar:
                load = await subprocess_with_stdin(
                    ["sbx", "--no-input", "exec", "-i", name, "docker", "load", "-q"],
                    tar,
                )
            if load.returncode != 0:
                raise SbxError(f"docker load in {name}: {load.stderr}")
            lap("load_images")

            if prepared.files_tar:
                with prepared.files_tar.open("rb") as tar:
                    copy = await subprocess_with_stdin(
                        ["sbx", "--no-input", "exec", "-i", name, "/bin/sh", "-ec",
                         'mkdir -p "$1" && tar -x -f - -C "$1"', "sh", GUEST_DIR],
                        tar,
                    )  # fmt: skip
                if copy.returncode != 0:
                    raise SbxError(f"copying host files into {name}: {copy.stderr}")

            docker_bytes = await sbx(
                "exec", "-i", name, "/bin/sh", "-ec",
                'mkdir -p "$1" && printf %s "$PROXY_CA_CERT_B64" | base64 -d > "$2" '
                '&& test -s "$2" && cat > "$3" '
                "&& df -P -B1 /var/lib/docker | awk 'NR==2 {print $2}'",
                "sh", GUEST_DIR, GUEST_CA, GUEST_COMPOSE,
                input=prepared.guest_compose,
            )  # fmt: skip
            check_docker_size(name, docker_bytes, settings.disk)
            await sbx(
                "exec", name, *COMPOSE, "up", "-d", "--wait", "--wait-timeout", "120",
                timeout=300,
            )  # fmt: skip
            lap("compose_up")

            envs: dict[str, SandboxEnvironment] = {}
            for service in settings.services:
                # Exec by container ID: `docker exec` is ~60ms faster per call
                # than `docker compose exec`, which reloads the project.
                container = (
                    await sbx("exec", name, *COMPOSE, "ps", "-q", service)
                ).strip()
                if not container:
                    raise SbxError(f"{name}: service {service} has no container")
                pwd = await sbx(
                    "exec", name, "docker", "exec", container, "/bin/sh", "-c", "pwd"
                )
                envs[service] = cls(name, service, container, pwd.strip() or "/")
            logger.info("docker-sbx %s ready: %s", name, timings)
            return envs
        except BaseException:
            await _remove(name)
            raise

    @classmethod
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        names = {env.as_type(DockerSbx).name for env in environments.values()}
        prepared = _prepared.get(_compose_path(config))
        unexpected: dict[str, list[str]] = {}
        for name in sorted(names):
            try:
                if not interrupted and prepared:
                    allow = prepared.settings.allow_domains
                    if found := await audit_egress(name, allow):
                        unexpected[name] = found
            finally:
                await _remove(name)
        if not interrupted and not prepared:
            raise SbxError("Cannot audit sample egress: the task's settings are gone")
        if unexpected:
            raise SbxError(
                "The sample's egress went beyond its grant (a global rule or an "
                f"approval added during the sample?): {unexpected}"
            )

    # ------------------------------------------------------------ commands

    def _exec_args(
        self,
        cmd: list[str],
        user: str | None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        stdin: bool = False,
    ) -> list[str]:
        workdir = PurePosixPath(self.working_dir if cwd is None else cwd)
        if not workdir.is_absolute():
            workdir = PurePosixPath(self.working_dir) / workdir
        interactive = ["-i"] if stdin else []
        args = ["sbx", "--no-input", "exec", *interactive, self.name]
        args.extend(["docker", "exec", *interactive, "--workdir", str(workdir)])
        if user:
            args.extend(["--user", user])
        for key, value in (env or {}).items():
            args.extend(["--env", f"{key}={value}"])
        return [*args, self.container, *cmd]

    async def exec(
        self,
        cmd: list[str],
        input: str | bytes | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: int | None = None,
        timeout_retry: bool = True,
        concurrency: bool = True,
    ) -> ExecResult[str]:
        # As in the docker provider: kill the process tree in the container,
        # since a host-side kill only disconnects `docker exec`.
        inner = (
            ["/usr/bin/timeout", "-k", "5s", f"{timeout}s", *cmd] if timeout else cmd
        )
        start = time.monotonic()
        try:
            result = await subprocess(
                self._exec_args(inner, user, cwd, env, stdin=input is not None),
                input=input,
                timeout=timeout + 15 if timeout else None,
                concurrency=concurrency,
                output_limit=SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE,
            )
        except TimeoutError as ex:
            raise SandboxTimeoutError(str(ex), reason="no_response") from ex
        if (
            timeout
            and result.returncode in (124, 137, 143)
            and time.monotonic() - start >= timeout
        ):
            raise SandboxTimeoutError(
                f"Command timed out after {timeout} seconds",
                truncated_output=(result.stdout + result.stderr) or None,
                reason="command",
            )
        if result.returncode == 125:
            # sbx exec itself failed (e.g. the VM is gone).
            raise SandboxUnavailableError(result.stderr)
        return result

    async def write_file(
        self, file: str, contents: str | bytes, *, user: str | None = None
    ) -> None:
        result = await self.exec(
            [
                "/bin/sh",
                "-c",
                'd=$(/usr/bin/dirname -- "$1") && /bin/mkdir -p -- "$d" && /bin/cat > "$1"',
                "write",
                file,
            ],
            input=contents,
            user=user,
        )
        if not result.success:
            if "Permission denied" in result.stderr:
                raise PermissionError(file)
            if "Is a directory" in result.stderr:
                raise IsADirectoryError(file)
            raise OSError(result.stderr)

    @overload
    async def read_file(
        self, file: str, text: Literal[True] = True, *, user: str | None = None
    ) -> str: ...

    @overload
    async def read_file(
        self, file: str, text: Literal[False], *, user: str | None = None
    ) -> bytes: ...

    async def read_file(
        self, file: str, text: bool = True, *, user: str | None = None
    ) -> str | bytes:
        limit = SandboxEnvironmentLimits.MAX_READ_FILE_SIZE
        result = await subprocess(
            self._exec_args(["/usr/bin/head", "-c", str(limit + 1), "--", file], user),
            text=False,
            output_limit=limit + 1,
        )
        if not result.success:
            error = result.stderr.decode(errors="replace")
            if "No such file or directory" in error:
                raise FileNotFoundError(file)
            if "Permission denied" in error:
                raise PermissionError(file)
            if "Is a directory" in error:
                raise IsADirectoryError(file)
            raise OSError(error)
        if len(result.stdout) > limit:
            raise OutputLimitExceededError(
                SandboxEnvironmentLimits.MAX_READ_FILE_SIZE_STR, None
            )
        return result.stdout.decode() if text else result.stdout


def check_docker_size(name: str, df_output: str, disk: str) -> None:
    """Refuse unless `df` reported a /var/lib/docker no larger than `disk`."""
    size = df_output.strip()
    if not size.isdigit() or int(size) == 0:
        raise SbxError(f"{name}: cannot read the size of /var/lib/docker: {size!r}")
    if int(size) > memory_bytes(disk):
        raise SbxError(
            f"{name}: /var/lib/docker is {size} bytes, larger than disk={disk}; "
            "sbx ignored DOCKER_SANDBOXES_DOCKER_SIZE"
        )


async def subprocess_with_stdin(args: list[str], stdin: Any) -> ExecResult[str]:
    """Run `args` with a file as stdin (avoids reading image tarballs into memory)."""
    out, err = bytearray(), bytearray()
    async with await anyio.open_process(args, stdin=stdin) as proc:
        stdout, stderr = proc.stdout, proc.stderr
        assert stdout is not None and stderr is not None

        async def drain(stream: Any, buf: bytearray) -> None:
            async for chunk in stream:
                buf.extend(chunk)

        async with anyio.create_task_group() as tg:
            tg.start_soon(drain, stdout, out)
            tg.start_soon(drain, stderr, err)
        await proc.wait()
    code = proc.returncode or 0
    return ExecResult(
        code == 0, code, out.decode(errors="replace"), err.decode(errors="replace")
    )
