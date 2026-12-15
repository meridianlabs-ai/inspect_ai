"""Remove every `inspect-sbx-*` VM, for example after a run was killed.

`inspect sandbox cleanup docker-sbx` finds providers only through installed packages'
entry points, and this prototype runs from source on `PYTHONPATH`, so the CLI does not
recognise it. Run `PYTHONPATH=. uv run --project ../../.. --locked python cleanup.py`.
"""

import anyio
from inspect_docker_sbx import DockerSbx

if __name__ == "__main__":
    anyio.run(DockerSbx.cli_cleanup, None)
