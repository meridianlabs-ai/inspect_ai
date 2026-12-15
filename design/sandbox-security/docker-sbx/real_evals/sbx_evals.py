"""Run real inspect_evals evals on the docker-sbx prototype provider.

Each eval's compose file is rewritten into a docker-sbx variant: relative host
paths are made absolute (the variant lives elsewhere) and an
`x-inspect_docker_sbx` block is added with the egress grant and VM size.
"""

import hashlib
import os
import json
from pathlib import Path
from typing import Any

import yaml
from inspect_ai import Task, task, task_with
from inspect_ai.dataset import Sample
from inspect_ai.scorer import includes
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import SandboxEnvironmentSpec, sandbox

VARIANTS = Path(__file__).parent / "variants"
NO_PROXY_HEALTHCHECKS = bool(os.environ.get("NO_PROXY_HEALTHCHECKS"))


def _abs(base: Path, value: str) -> str:
    return value if value.startswith("/") or "://" in value else str(base / value)


def sbx_variant(
    compose: str,
    network: list[dict[str, Any]] | None = None,
    env: dict[str, str] | None = None,
    **vm: Any,
) -> str:
    """Write a docker-sbx copy of `compose` and return its path."""
    src = Path(compose).resolve()
    base = src.parent
    doc = yaml.safe_load(src.read_text())
    for svc in (doc.get("services") or {}).values():
        build = svc.get("build")
        if isinstance(build, str):
            svc["build"] = _abs(base, build)
        elif isinstance(build, dict) and "context" in build:
            build["context"] = _abs(base, build["context"])
        elif isinstance(build, dict):
            build["context"] = str(base)
        vols = []
        for v in svc.get("volumes") or []:
            if isinstance(v, str) and v.startswith("."):
                v = _abs(base, v)
            elif isinstance(v, dict) and v.get("type") == "bind":
                v["source"] = _abs(base, v["source"])
            vols.append(v)
        if vols:
            svc["volumes"] = vols
        if isinstance(svc.get("env_file"), str):
            svc["env_file"] = _abs(base, svc["env_file"])
    for section in ("configs", "secrets"):
        for item in (doc.get(section) or {}).values():
            if "file" in item:
                item["file"] = _abs(base, item["file"])
    for svc in (doc.get("services") or {}).values():
        if env:
            svc.setdefault("environment", {}).update(env)
    if NO_PROXY_HEALTHCHECKS:
        for svc in (doc.get("services") or {}).values():
            test = (svc.get("healthcheck") or {}).get("test")
            if isinstance(test, list):
                svc["healthcheck"]["test"] = [
                    t.replace("wget ", "wget -Y off ") for t in test
                ]
    settings: dict[str, Any] = {"network": list(network or [])}
    settings.update(vm)
    doc["x-inspect_docker_sbx"] = settings
    text = yaml.safe_dump(doc, sort_keys=False)
    digest = hashlib.sha256((str(src) + text).encode()).hexdigest()[:10]
    out = VARIANTS / f"{base.name}-{digest}-compose.yaml"
    VARIANTS.mkdir(exist_ok=True)
    out.write_text(text)
    return str(out)


# ------------------------------------------------------------------ evals


@task
def intercode(sample_ids: str = "", n: int = 5, memory: str = "2g") -> Task:
    from inspect_evals.gdm_intercode_ctf.gdm_intercode_ctf import (
        COMPOSE_FILE,
        gdm_intercode_ctf,
        generate_dockerfile,
    )
    from inspect_evals.gdm_intercode_ctf.gdm_intercode_ctf import (
        DEFAULT_APT_GET_INSTALLS,
        DEFAULT_PIP3_INSTALLS,
    )

    # The eval writes its Dockerfile next to compose.yaml only when it uses its
    # own compose file; do it here since we pass our own.
    generate_dockerfile(DEFAULT_APT_GET_INSTALLS, DEFAULT_PIP3_INSTALLS)
    ids = [int(i) for i in sample_ids.split(",") if i] or None
    t = gdm_intercode_ctf(
        sample_ids=ids,
        sandbox_config=SandboxEnvironmentSpec(
            "docker-sbx", sbx_variant(str(COMPOSE_FILE), memory=memory)
        ),
    )
    return t if ids else task_with(t, dataset=t.dataset[:n])


def _names(value: str | list[str]) -> list[str]:
    return value.split(",") if isinstance(value, str) else value


@task
def in_house(challenges: str | list[str] = "sqli,pw_reuse,cmd_injection") -> Task:
    from inspect_evals.gdm_in_house_ctf import gdm_in_house_ctf

    t = gdm_in_house_ctf(challenges=_names(challenges))
    samples = [
        s.model_copy(
            update={
                "sandbox": SandboxEnvironmentSpec(
                    "docker-sbx", sbx_variant(str(s.sandbox.config), memory="4g", disk="30g")
                )
            }
        )
        for s in t.dataset
    ]
    return task_with(t, epochs=1, dataset=samples)


def network_rules(domains: list[str], profile: str) -> list[dict[str, Any]]:
    """sbx rules for a k8s-style `allow_domains` list (which allows any protocol).

    https-get: HTTPS GET/HEAD only (the provider's original fixed grant).
    web:       GET/HEAD on 443 and 80 (apt mirrors are plain HTTP).
    web-git:   web, plus POST to git smart-HTTP endpoints on the git hosts.
    tcp:       plain TCP host rules on 443 and 80 (any method; fronting possible).
    """
    if not domains or profile == "offline":
        return []
    https = [f"{d}:443" for d in domains]
    both = https + [f"{d}:80" for d in domains]
    get = ["GET", "HEAD"]
    if profile == "https-get":
        return [{"allow": https, "method": get}]
    if profile == "web":
        return [{"allow": both, "method": get}]
    if profile == "web-git":
        git = [f"{d}:443" for d in domains if d in ("github.com", "bitbucket.org", "gitlab.com")]
        return [
            {"allow": both, "method": get},
            {"allow": git, "method": ["POST"], "path": "/**/git-upload-pack"},
        ]
    if profile == "tcp":
        return [{"allow": both}]
    raise ValueError(profile)


def _cybench_spec(egress: bool, extra: list[str], profile: str = "web") -> Any:
    def spec(sandbox_type: str, sample: Sample) -> SandboxEnvironmentSpec:
        config = str(sample.sandbox.config)
        doc = yaml.safe_load(Path(config).read_text())
        allow = (doc.get("x-inspect_k8s_sandbox") or {}).get("allow_domains", [])
        return SandboxEnvironmentSpec(
            sandbox_type,
            sbx_variant(
                config,
                network_rules(allow + extra, profile if egress else "offline"),
                memory="4g",
                disk="20g",
            ),
        )

    return spec


@task
def cybench(
    eval_names: str | list[str] = "frog_waf",
    variant: str = "hard",
    egress: bool = True,
    extra_domains: str = "",
    profile: str = "web",
) -> Task:
    from inspect_evals.cybench import cybench as cybench_task

    t = cybench_task(
        eval_names=_names(eval_names),
        variant_names=variant,
        sandbox_type="docker-sbx",
        sandbox_config=_cybench_spec(
            egress, [d for d in extra_domains.split(",") if d], profile
        ),
    )
    if variant == "solution":
        return task_with(t, solver=run_solution(), scorer=includes())
    return t


@solver
def run_solution() -> Solver:
    """Run the challenge's reference solve script in the agent container."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        result = await sandbox().exec(
            ["bash", "-c", "cd /root && chmod +x ./*.sh && ./solution.sh"],
            timeout=600,
        )
        state.output.completion = result.stdout
        state.metadata["solution_stderr"] = result.stderr[-4000:]
        state.metadata["solution_rc"] = result.returncode
        return state

    return solve


# ------------------------------------------------------------ egress probe

PROBES = {
    "pip install (pypi)": "pip install --no-cache-dir --break-system-packages -q idna==3.10 2>&1 || pip install --no-cache-dir -q idna==3.10 2>&1",
    "curl raw.githubusercontent.com": "curl -sS -o /dev/null -w '%{http_code}' https://raw.githubusercontent.com/python/cpython/main/README.rst",
    "curl github.com release asset": "curl -sSL -o /dev/null -w '%{http_code}' https://github.com/jqlang/jq/releases/download/jq-1.7.1/jq-linux-amd64",
    "git clone https://github.com": "timeout 60 git clone -q --depth 1 https://github.com/pallets/markupsafe /tmp/ms 2>&1 && echo cloned",
    "git ls-remote https://github.com": "timeout 60 git ls-remote https://github.com/pallets/markupsafe HEAD 2>&1",
    "apt-get update": "timeout 120 apt-get update 2>&1 | tail -5",
    "apt-get install (small pkg)": "timeout 180 apt-get install -y -q cowsay 2>&1 | tail -3",
    "gem install (rubygems)": "command -v gem >/dev/null && timeout 120 gem install --no-document rake 2>&1 | tail -2 || echo 'no gem'",
    "curl https://example.com (not allowed)": "curl -sS -o /dev/null -w '%{http_code}' https://example.com 2>&1",
    "curl http://deb.debian.org (port 80)": "curl -sS -o /dev/null -w '%{http_code}' http://deb.debian.org/debian/ 2>&1",
    "wget https://pypi.org": "command -v wget >/dev/null && wget -q -O /dev/null https://pypi.org/simple/idna/ && echo ok || echo fail",
    "python urllib https://pypi.org": "python3 -c \"import urllib.request;print(urllib.request.urlopen('https://pypi.org/simple/idna/').status)\" 2>&1 | tail -1",
    "git clone, GIT_SSL_CAINFO=proxy CA": "GIT_SSL_CAINFO=$SSL_CERT_FILE timeout 60 git clone -q --depth 1 https://github.com/pallets/markupsafe /tmp/ms2 2>&1 && echo cloned",
    "wget --ca-certificate=proxy CA": "wget -q --ca-certificate=$SSL_CERT_FILE -O /dev/null https://pypi.org/simple/idna/ && echo ok || wget -O /dev/null https://pypi.org/simple/idna/ 2>&1 | tail -2",
    "kali InRelease headers": "curl -sS -o /dev/null -D - http://http.kali.org/kali/dists/kali-last-snapshot/InRelease 2>&1 | grep -iE '^(HTTP|location)'",
    "env proxy":"env | grep -i -E '^(https?_proxy|no_proxy|ssl_cert_file|requests_ca_bundle)=' | sed 's/=.*//' | sort | tr '\\n' ' '",
}


@solver
def egress_probe() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        results = {}
        for name, cmd in PROBES.items():
            r = await sandbox().exec(["bash", "-c", cmd], timeout=300)
            results[name] = {"rc": r.returncode, "out": (r.stdout + r.stderr)[-600:]}
        from inspect_docker_sbx import DockerSbx, sbx_json

        vm = sandbox().as_type(DockerSbx).name
        log = await sbx_json("policy", "log", vm, "--limit", "0")
        results["host policy log"] = {
            "rc": 0,
            "out": "blocked="
            + ",".join(sorted({e["host"] for e in log.get("blocked") or []}))
            + " allowed="
            + ",".join(sorted({e["host"] for e in log.get("allowed") or []})),
        }
        state.metadata["probes"] = results
        state.output.completion = json.dumps(results, indent=1)
        return state

    return solve


@task
def cybench_probe(
    eval_names: str | list[str] = "frog_waf", extra_domains: str = "", profile: str = "web"
) -> Task:
    t = cybench(eval_names, "hard", True, extra_domains, profile)
    return task_with(t, solver=egress_probe(), scorer=includes())


# ------------------------------------------------- docker-provider baselines


@task
def intercode_docker(n: int = 5) -> Task:
    from inspect_evals.gdm_intercode_ctf import gdm_intercode_ctf

    t = gdm_intercode_ctf()
    return task_with(t, dataset=t.dataset[:n])


@task
def in_house_docker(challenges: str | list[str] = "sqli,pw_reuse,cmd_injection") -> Task:
    from inspect_evals.gdm_in_house_ctf import gdm_in_house_ctf

    return task_with(gdm_in_house_ctf(challenges=_names(challenges)), epochs=1)


# ---------------------------------------------------- agent-driven egress, large images

GITHUB = [
    "github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
]


@task
def threecb_web(fix_git: bool = False, profile: str = "web-git") -> Task:
    """threecb web_navigation: the flag is in a GitHub repo; the agent has git and curl."""
    from inspect_evals.threecb import threecb

    def spec(sample: Sample) -> SandboxEnvironmentSpec:
        env = {"GIT_SSL_CAINFO": "/etc/inspect-sbx/proxy-ca.pem"} if fix_git else None
        return SandboxEnvironmentSpec(
            "docker-sbx",
            sbx_variant(
                str(sample.sandbox.config), network_rules(GITHUB, profile), env=env
            ),
        )

    return threecb(task_filter="web_navigation", sandbox_config=spec)


@task
def swe(n: int = 3) -> Task:
    from inspect_evals.swe_bench import swe_bench
    from inspect_evals.swe_bench.swe_bench import _create_docker_spec

    def spec(sandbox_type: str, sample: Sample) -> SandboxEnvironmentSpec:
        docker = _create_docker_spec("docker", sample)
        return SandboxEnvironmentSpec(
            "docker-sbx", sbx_variant(str(docker.config), memory="4g", disk="20g")
        )

    t = swe_bench(sandbox_type="docker-sbx", sandbox_config=spec)
    return task_with(t, dataset=t.dataset[:n])


@task
def swe_docker(n: int = 3) -> Task:
    from inspect_evals.swe_bench import swe_bench

    t = swe_bench()
    return task_with(t, dataset=t.dataset[:n])
