"""Run the same workload on `docker` and `docker-sbx` and compare timings.

Run `inspect eval bench.py -T provider=docker --log-dir logs/bench-docker` (and the
same for docker-sbx), then `python bench.py logs/bench-docker logs/bench-docker-sbx`.
"""

import sys
import time
from datetime import datetime
from pathlib import Path

import inspect_docker_sbx  # registers docker-sbx

from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.log import list_eval_logs, read_eval_log
from inspect_ai.scorer import includes
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import sandbox

COMPOSE = str(Path(__file__).parent / "compose.yaml")


@solver
def work() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        agent = sandbox("agent")
        t = time.monotonic()
        for _ in range(20):
            await agent.exec(["true"])
        state.metadata["exec_ms"] = round((time.monotonic() - t) / 20 * 1000)
        t = time.monotonic()
        await agent.write_file("x.txt", "hello")
        assert await agent.read_file("x.txt") == "hello"
        state.metadata["file_ms"] = round((time.monotonic() - t) * 1000)
        t = time.monotonic()
        r = await agent.exec(
            ["python", "-m", "pip", "install", "-q", "--no-cache-dir",
             "--disable-pip-version-check", "--target", "/tmp/p", "idna==3.10"],
            timeout=120,
        )  # fmt: skip
        assert r.success, r.stderr
        state.metadata["pip_ms"] = round((time.monotonic() - t) * 1000)
        try:
            state.metadata["vm"] = agent.as_type(inspect_docker_sbx.DockerSbx).name
        except TypeError:
            state.metadata["vm"] = None
        state.output.completion = "ok"
        return state

    return solve


@task
def bench(provider: str = "docker-sbx", samples: int = 1) -> Task:
    return Task(
        dataset=[Sample(input="x", target="ok") for _ in range(samples)],
        sandbox=(provider, COMPOSE),
        solver=work(),
        scorer=includes(),
    )


def report(log_dir: str) -> None:
    """Print wall time and per-sample timings for the newest log in `log_dir`."""
    log = read_eval_log(list_eval_logs(log_dir)[0])
    stats = log.stats
    wall = (
        datetime.fromisoformat(stats.completed_at)
        - datetime.fromisoformat(stats.started_at)
    ).total_seconds()
    samples = log.samples or []
    print(f"{log_dir}: status={log.status} wall={wall:.1f}s samples={len(samples)}")
    for s in samples:
        m = s.metadata
        print(
            f"  epoch={s.epoch} vm={m.get('vm')} exec={m.get('exec_ms')}ms "
            f"file={m.get('file_ms')}ms pip={m.get('pip_ms')}ms "
            f"total={round(s.total_time or 0, 1)}s"
        )


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        report(arg)
