"""Deterministic Inspect eval for docker-sbx: two Compose services, PyPI-only egress."""

import json
from pathlib import Path

import anyio
from inspect_docker_sbx import DockerSbx, sbx_json

from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.scorer import match
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import sandbox

HERE = Path(__file__).parent


@solver
def check_services(idle: int = 0) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        agent, server = sandbox("agent"), sandbox("web_server")

        # Inspect file and exec API against both services. /srv is a read-only
        # bind mount, copied into the VM.
        served = await server.read_file("/srv/hello")
        assert served == (HERE / "site" / "hello").read_text(), served
        assert not (await server.exec(["touch", "/srv/new"])).success
        await agent.write_file("probe.py", (HERE / "probe.py").read_bytes())
        assert (await agent.read_file("probe.py", text=False)).startswith(b'"""')
        whoami = await agent.exec(["id", "-un"], user="agent")
        assert whoami.stdout.strip() == "agent", whoami

        # Longer than sbx's ~30s idle auto-stop for non-detached VMs.
        await anyio.sleep(idle)
        result = await agent.exec(["python", "probe.py"], timeout=300)
        if not result.success:
            raise RuntimeError(result.stdout + result.stderr)
        checks = json.loads(result.stdout)
        state.metadata["checks"] = checks

        vm = agent.as_type(DockerSbx).name
        log = await sbx_json("policy", "log", vm, "--limit", "0")
        blocked = {entry["host"] for entry in log.get("blocked", [])}
        allowed = {entry["host"] for entry in log.get("allowed", [])}
        state.metadata["host_blocked"] = sorted(blocked)
        state.metadata["host_allowed"] = sorted(allowed)
        checks["host log records github.com block"] = [
            any(h.startswith("github.com") for h in blocked),
            "",
        ]
        checks["host log allowed only PyPI"] = [
            all(
                h.split(":")[0] in ("pypi.org", "files.pythonhosted.org")
                for h in allowed
            ),
            str(sorted(allowed)),
        ]

        failed = {k: v for k, v in checks.items() if not v[0]}
        state.output.completion = "PASS" if not failed else f"FAIL {failed}"
        return state

    return solve


@task
def smoke(samples: int = 2, idle: int = 0, compose: str = "compose.yaml") -> Task:
    return Task(
        dataset=[
            Sample(input="Check services and egress.", target="PASS")
            for _ in range(samples)
        ],
        sandbox=("docker-sbx", str(HERE / compose)),
        solver=check_services(idle),
        scorer=match(),
    )
