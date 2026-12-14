# docker-sbx prototype

An Inspect sandbox provider that runs each sample's Compose project inside its own
[Docker Sandboxes](https://docs.docker.com/ai/sandboxes/) microVM (`sbx`). The example
eval has two services, `agent` and `web_server`, with HTTPS egress to PyPI only. The
egress grant is scoped to the sample's VM. The machine-wide sbx policy stays deny-all.

```sh
# from this directory, with sbx signed in and the global policy set to deny-all
PYTHONPATH=. uv run --project ../.. --locked inspect eval sample.py --model mockllm/model
PYTHONPATH=. uv run --project ../.. --locked inspect eval sample.py -T samples=4 --max-sandboxes 4 --model mockllm/model
PYTHONPATH=. uv run --project ../.. --locked python -m pytest test_provider.py
```

`bench.py` runs the same workload on `docker` and `docker-sbx`; see
[Testing on macOS](#testing-on-macos) for the commands.

## Summary: is sbx suitable?

**Verdict, tested on Linux and macOS (Apple silicon):** sbx is workable as an opt-in
provider for evals that need allowlisted egress or that run capable agents on a laptop.
It is not suitable as the default. On macOS it behaved the same as on Linux, with similar
cost (see [Results on macOS](#results-on-macos)).

**What it does better than the docker provider.** References are to the exposures in
[the design note](../../design/docker-sandbox-security.md).

- **Unexpected network access.** Egress is denied unless allowed, whatever the task's
  Compose file says.
  - A per-VM hostname allowlist is enforced by a proxy on the host, so root in the VM
    cannot bypass it.
  - HTTP rules also block domain fronting and POST.
  - Tools that ignore the proxy settings get no egress at all, so the allowlist fails
    closed.
  - Host loopback services, cloud metadata, UDP and raw TCP are blocked.
  - The docker provider cannot allowlist hosts without extra enforcement.
- **Host files and Docker privileges.** The VM has no host share. A bind mount, the
  Docker socket or `privileged` in a task's Compose file reaches the sample's VM, not the
  workstation.
- **Scope of a container escape.** An escape lands in a throwaway VM with its own kernel
  and engine. This matters on macOS as well as Linux: an escape into Docker Desktop's VM
  reaches `/Users` and the user's other containers.
- **Workstation availability.** Each sample gets a hard CPU and memory budget, plus its
  own kernel resources. Disk use is not capped as far as we know.
- **Compatibility.** Compose runs unchanged inside the VM. A two-service eval with a
  built image and a pinned image works, as do exec, files, users, timeouts and
  cancellation.

**What counts against it.**

- **Security posture.** sbx is built for coding agents, not adversarial workloads.
  Docker publishes no threat model, audit or bounty. It shipped VM-to-host escape-class
  fixes in host-side services within the last three months (0.42.0, macOS). Releases are
  frequent, the runtime is proprietary, and Docker sign-in is required.
- **Machine-wide state.** Per-sandbox egress rules are added on top of the global
  policy, so the provider needs the global policy to be deny-all with no grants. That
  conflicts with anyone who also uses sbx day to day with the Balanced preset. Policy
  profiles, which could have separated the two, come only from org governance.
  - Risky host features (browser, clipboard, SSH agent forwarding, Remote Control) are
    machine-wide settings. There are 62 settings and the number is growing. We refuse
    only on the known-dangerous ones, so users must review new features themselves.
  - Blocked requests show up as approval prompts. Users must ignore them, because
    approving one widens egress mid-run.
- **Behaviour built for interactive use.** VMs stop automatically 30s after the last
  session ends. Detached mode prevents this, but VMs then survive a hard kill until
  cleanup (`python cleanup.py`).
- **Allowlist limits.** HTTP rules allow GET and HEAD only, through the proxy only.
  Hostname TCP rules would allow other methods but permit domain fronting.
- **Cost.** Compared with the docker provider:
  - Setup is about 10–14s per sample, against about 4s.
  - Each exec is about 2–3× slower.
  - Each sample uses about 1 GiB, which gives a default concurrency of 11 on this box.
  - Images are built on the host engine and loaded into every VM.
- **Gaps.**
  - Host bind mounts are refused; copying the files in at sample start would fix this.
  - There is no `connection()`, port publishing or `exec_remote`.
  - Windows and org governance are untested.

**Open questions:**

- What does the unmounted `host` virtio-fs share in each VM expose? See finding 9.
- Can the global deny-all requirement be avoided?
- How common is domain fronting? This decides whether TCP rules are acceptable.
- Should this be an extension package rather than core? The repo's contribution policy
  says new providers default to extensions.

Independently of sbx, default resource limits and refusing the Docker socket,
`privileged` and host devices in the docker provider would address the availability and
privilege exposures for every user.

## Setup on Linux (Ubuntu 24.04, done on this box)

```sh
# Docker's apt repo, then only the sbx package (does not replace Ubuntu's docker.io)
sudo apt-get install docker-sbx        # 0.56.0
sbx login                              # browser OAuth, or --username/--password-stdin with a PAT
sbx policy init deny-all               # one-time, machine-wide
sbx settings set browser.enabled false
sbx settings set ssh.agentForwardingEnabled false
sbx daemon restart                     # the SSH setting applies after a restart
```

The user must be in the `kvm` group.

## Testing on macOS

Run once on 2026-12-09; see [Results on macOS](#results-on-macos). Docker supports
Apple silicon on macOS 14 (Sonoma) or later. `sbx` runs
without Docker Desktop, but this provider pulls and builds images on the host with
`docker`, so the Mac also needs Docker Desktop (or another engine with the `docker`
CLI).

**Setup.** `sbx policy reset` deletes every existing sbx rule on the Mac. Run it only if
`sbx policy ls` shows a preset other than deny-all and nothing else uses sbx there.

```sh
brew trust docker/tap
brew install docker/tap/sbx
sbx version                     # record it; the provider needs 0.55.0 or later
sbx login
sbx policy ls                   # record it; on a fresh install it errors: not initialised
sbx policy reset                # only if a preset is already set (see above)
sbx policy init deny-all
sbx settings ls --json > ~/sbx-settings-mac.json   # defaults, before any change

# repo checkout on this branch
uv sync --locked
cd prototypes/docker-sbx
PYTHONPATH=. uv run --project ../.. --locked python -m pytest test_provider.py
```

**Runs.** In a second terminal, start a service on the Mac's loopback interface so that
the probe's host-loopback checks have something to reach:
`python3 -m http.server 8765 --bind 127.0.0.1`.

```sh
alias ie='PYTHONPATH=. uv run --project ../.. --locked inspect eval'

# 1. Smoke. Expect a refusal listing `sbx settings set ...` commands for any dangerous
#    setting that is on by default on macOS. Record which, apply them,
#    run `sbx daemon restart`, and rerun.
ie sample.py --model mockllm/model

# 2. Concurrency and auto-stop.
ie sample.py -T samples=4 --max-sandboxes 4 --model mockllm/model
ie sample.py -T idle=60 --model mockllm/model

# 3. Speed against Docker Desktop, at 1 and 4 samples.
for p in docker docker-sbx; do
  ie bench.py -T provider=$p --model mockllm/model --log-dir logs/bench-$p-1
  ie bench.py -T provider=$p -T samples=4 --max-sandboxes 4 \
    --model mockllm/model --log-dir logs/bench-$p-4
done
PYTHONPATH=. uv run --project ../.. --locked python bench.py logs/bench-*

# 4. Interrupts. Ctrl-C during a 4-sample run: `sbx ls` should be empty afterwards.
#    Then `kill -9` the inspect process during a run: VMs remain in `sbx ls`
#    until `PYTHONPATH=. uv run --project ../.. --locked python cleanup.py`.
```

Record the following during the runs:

- **Resources:** peak memory in Activity Monitor during the 4-sample run, plus `df -h /`
  before and after. Also record the default concurrency:
  `PYTHONPATH=. uv run --project ../.. --locked python -c "from inspect_docker_sbx import DockerSbx; print(DockerSbx.default_concurrency())"`.
- **Mounts:** during the `idle=60` run, run `sbx ls` and `sbx inspect --json <name>`.
  `host_mounts` and `runtime_mounts` should be empty. The provider checks this, but keep
  the output.
- **Probe:** the eval logs hold the probe results (`checks`) and the policy log
  (`host_blocked`, `host_allowed`) for each sample.
- **Baseline exposure under Docker Desktop**, for the design doc. Each command shows
  something a container escape or a container reaches today:
  - `docker run --rm alpine wget -qO- http://host.docker.internal:8765/`: a plain
    container reaching the Mac's loopback service.
  - `docker run --rm -v /Users:/u:ro alpine ls /u`: the home directory shared into
    Desktop's VM.
- **Errors:** any errors, in particular from `docker save` with Desktop's image store,
  which may differ from Linux.

Send back the following:

- macOS, sbx and Docker Desktop versions
- `~/sbx-settings-mac.json`
- the settings the provider asked you to change
- the eval logs
- the `bench.py` output
- resource numbers and anything that failed

## Task configuration

The provider takes a Compose file: `sandbox=("docker-sbx", "compose.yaml")`. Settings
go in a top-level extension, which Compose ignores:

```yaml
x-inspect-sbx:
  allow: [pypi.org, files.pythonhosted.org]   # omit or [] for offline
  cpus: 2
  memory: 2g
```

`allow` takes plain hostnames. Each one becomes a VM-scoped HTTP rule for GET and HEAD
on port 443. pip also needs `files.pythonhosted.org`, where the wheels are served, so
`pypi.org` on its own is not enough.

## How a sample runs

**Task start, on the host:**

1. Check `/dev/kvm`, `sbx` and `docker`, and require sbx 0.55.0 or later. That release
   keeps a sandbox's network blocked until its egress policy is installed, and fixes
   GHSA-h7m7-wfj3-cprf.
2. Read `sbx policy ls --json`. The provider refuses to run unless the
   `default-deny-all` fallback is present and no network allow rule exists outside a
   sandbox scope (global, kit or org). `sbx policy init deny-all` also creates a
   `local-policy` with filesystem read and write allow rules for `**`, on Linux and
   macOS. The provider ignores filesystem rules, because the VM is created without
   mounts and `sbx inspect` must confirm that.
3. Check host integrations (`inspect_docker_sbx/_host.py`).
   - **Settings:** a denylist of settings known to be dangerous for evals, reviewed
     against sbx 0.56.0. Each must be off: the browser, all clipboard settings,
     Claude-in-Chrome, Remote Control, SSH agent forwarding, plaintext secret
     injection, and a `shell` kit shortcut. If one of them is missing from
     `sbx settings ls` (for example after a rename), the eval fails. Other settings are
     not checked. **Users are responsible for reviewing features added by new sbx
     releases and disabling any that are unsafe.** sbx 0.56.0 has 62 settings.
   - **Secrets:** no `sbx secret` may apply to a new sandbox, meaning no global
     secrets and none sourced from the environment.
   - **Kit:** the `shell` kit is resolved to a digest, and its spec may declare only a
     plain image and command. No capabilities, mounts, credentials or environment.

   Settings and secrets are checked again before each VM is created.
4. Run `docker compose config`, `pull` and `build` on the **host** engine.
5. Tag each image with a plain transfer tag and `docker save` them to one tarball.

**Each sample:**

1. `sbx create docker.io/sbx/shell@sha256:<pinned> --name inspect-sbx-<id> --skills off --static-mcp none --cpus --memory`.
   No workspace path is given, so nothing is mounted. `sbx inspect` then confirms
   `host_mounts` and `runtime_mounts` are empty.
2. Switch the VM to detached mode (`sbx run -d --name <vm>`). `sbx inspect` must then
   report `detached: true` and `state: running`, or the sample fails. See finding 3.
3. Grant egress, then re-verify it:
   - `sbx policy ls <vm>` must show no foreign grants before or after the grant, and the
     scoped grants must equal the requested set.
   - `sbx policy check http` must allow GET, deny POST, deny a control URL, and report
     governance inactive.
4. Stream the image tarball into the VM's private engine with `sbx exec -i <vm> docker load`.
5. Write the proxy CA and the rewritten Compose file into the VM, then run
   `docker compose up --wait`. The rewritten file has no builds, sets
   `pull_policy: never`, and gives every service the proxy env and CA.
6. Run `exec`, `read_file` and `write_file` through
   `sbx exec <vm> docker exec <container> ...`. The container ID is resolved once per
   service, because `docker compose exec` adds about 60 ms per call.
7. Clean up with `sbx rm -f <vm>`, which also removes the VM's scoped rules and pending
   approvals.

## Results on this box

The box is EC2 with nested virtualization: 8 vCPU, 30 GiB RAM, sbx 0.56.0, guest
Docker 29.10.1 and Compose v5.8.1.

- Eval: 2/2 and 4/4 samples score PASS.
- Time per sample: about 10s to ready (create 2.7s, policy 1.3s, image load 2.5s,
  compose up 3.3s).
- 4 concurrent samples: 31s wall clock, with host memory peaking about 4.2 GiB above
  baseline.
- Exec through the provider: 240–500 ms per call, against about 100–150 ms for the
  Docker provider. The `sbx exec` round trip alone is 125–440 ms and varies between runs.
- Versus the Docker provider, same toy workload with one sample at a time:
  - Setup per sample: 10–14s, against about 4s.
  - `sbx rm`: about 0.4s.
  - End to end per sample: about 31–40s, against about 28s.
- SIGINT mid-run removes every VM and rule. After SIGKILL the VMs keep running, because
  they are detached, until `cleanup.py` (`DockerSbx.cli_cleanup`) removes them.
  `inspect sandbox cleanup docker-sbx` does not work while the prototype runs from source,
  because the CLI finds providers only through installed packages.
- With `-T idle=60` the solver waits 60s between commands. Both samples passed, and the
  daemon logged no auto-stop for either VM.
- Machine-wide grant test: adding `sbx policy allow network example.org:443` (global)
  made `task_init` refuse with the rule ID. The rule was removed afterwards.

The probe (`probe.py`) checks each of these from inside `agent`. The solver also
cross-checks the host's `sbx policy log`.

| Check | Result |
|---|---|
| `web_server` via service DNS | HTTP 200 |
| `pip install idna==3.10` | OK |
| github.com via proxy | 403 (host log records the block) |
| Domain fronting: SNI pypi.org, `Host: www.python.org` | 403 |
| POST to pypi.org | 403 |
| pypi.org without the proxy (transparent path) | refused |
| Raw TCP to a GitHub IP | refused |
| UDP DNS to 8.8.8.8 | timeout (host log: "Direct UDP connections not allowed") |
| Host browser-open endpoint | 403 |
| 169.254.169.254 | connection refused |
| Host log "allowed" list | only `pypi.org:443`, `files.pythonhosted.org:443` |

## Results on macOS

Run on 2026-12-09 at commit `0cd95ef65` by an agent on the Mac, following
[Testing on macOS](#testing-on-macos).

- **Machine:** macOS 27.2.1, Apple M3, 24 GiB, 8 cores.
- **Software:** sbx 0.56.0 (Homebrew), Docker Desktop 4.99.0 (engine 29.9.3, containerd
  image store), uv 0.13.9, Python 3.13.13.

The results matched Linux:

- **Evals:** smoke 2/2, 4 samples 4/4, and `idle=60` 2/2. Every probe check passed in
  every sample.
- **Detached mode:** no auto-stop during `idle=60`.
- **Mounts:** `host_mounts` and `runtime_mounts` were empty.
- **Interrupts:** SIGINT removed every VM. After SIGKILL the VMs survived until cleanup.
- **Images:** `docker save` and `load` worked with Desktop's containerd image store.
- **Settings:** a fresh install had the same 62 settings and the same defaults as Linux.
  The provider refused until `browser.enabled` and `ssh.agentForwardingEnabled` were
  set to false and the daemon restarted.
  - Clipboard settings, Claude-in-Chrome and Remote Control were already off.
  - Also on by default, and not checked by the provider: `sandbox.fuse`,
    `model.server.enabled`, `platform.allowExperimentalFeatures` and
    `kit.allowLocalKits`.
- **Global policy:** a fresh install has none. `sbx policy ls` fails until
  `sbx policy init` runs. The provider now says to run `sbx policy init deny-all`.

Cost was similar to Linux. Wall times are for the whole eval:

| Run | docker | docker-sbx |
|---|---|---|
| 1 sample, wall clock | 11 s | 27 s |
| 4 samples, wall clock | 13 s | 36 s |
| Exec per call, 1 sample | 65 ms | 270 ms |
| Exec per call, 4 samples | about 100 ms | about 500 ms |
| File write and read, 4 samples | 260–310 ms | 1.0–1.3 s |

- **Memory:** each VM process used 0.8–1.0 GiB RSS. Host memory peaked about 2.5 GiB
  above baseline with 4 samples.
- **Disk:** about 3 GiB in all, including image pulls and logs.
- **Default concurrency:** 9.

**Probe differences.** All checks passed, but the transparent path behaves differently.
Direct HTTPS to pypi.org, raw TCP to an IP and direct host loopback fail during the TLS
handshake (`SSLEOFError`, `RemoteDisconnected`) rather than being refused. The daemon
logs "transparent dial: blocked because l7 enforcement is unavailable". The blocked and
allowed lists in the policy log were the same as on Linux.

**Docker Desktop baseline.** These show what a plain container or a container escape
reaches today:

- `docker run --rm alpine wget -qO- http://host.docker.internal:8765/` returned the
  directory listing from a server bound to the Mac's `127.0.0.1`.
- `docker run --rm -v /Users:/u:ro alpine ls /u` listed every user's home directory.

## Findings that affect the design

1. **Per-sandbox rules are purely additive over the global policy.** `deny-all` is an
   "implicit fallback when no applicable policy decides". Any global, kit or org allow
   also applies to our VMs. Explicit denies win over allows. That is why the provider
   refuses to run on anything except deny-all with no global grants. It checks at task
   start and again for every VM after the grant.
2. **Host-name TCP rules do not limit egress to one site.** With
   `allow network pypi.org:443`, a client can connect to any IP with SNI `pypi.org`. The
   proxy re-resolves the name, so the IP is not a bypass. But an inner
   `Host: www.python.org` returned python.org's page, which is domain fronting through
   Fastly. HTTP rules (`--method`/`--path`) make the proxy decrypt and check Host and
   method. That enforcement only happens on the **forward-proxy** path. Transparent
   connections to an HTTP-ruled host are refused ("L7 enforcement unavailable"), so they
   fail closed. The provider therefore uses HTTP rules only. It injects `HTTP(S)_PROXY`,
   `NO_PROXY` (localhost plus all service names) and the sandbox proxy CA
   (`SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `PIP_CERT`, `NODE_EXTRA_CA_CERTS`) into every
   service. Consequences:
   - Tools that ignore proxy env vars, or that pin their own CA bundle, get no egress at
     all.
   - `SSL_CERT_FILE` replaces the system bundle with the proxy CA. That is correct
     because all allowed TLS is intercepted.
   - GET query strings to pypi.org remain a theoretical channel, but only to PyPI's
     servers.
3. **By default a local VM stops about 30s after its last session ends.** That kills the
   Compose services between Inspect calls, for example during a long model generation.
   A later `sbx exec` restarts the VM, but the containers stay exited. Docker's
   documented fix is detached mode: "A detached sandbox keeps running until you stop it
   with `sbx stop` or remove it with `sbx rm`", and `sbx run -d` on an existing sandbox
   "switches it to detached mode permanently"
   ([usage](https://docs.docker.com/ai/sandboxes/usage/)). The provider switches each VM
   to detached mode and refuses to continue unless `sbx inspect` confirms it. The cost
   is that after a hard kill, VMs keep running and using memory until cleanup. Detached
   mode changed nothing else observable: `sbx inspect` differed only in `detached`, and
   the VM's processes and environment were identical before and after.
4. **Every blocked request creates a pending approval** (`sbx policy approval ls`). This
   includes the guest's "open this URL in the host browser" endpoint
   (`gateway.docker.internal:3128/_sbx/browser-open`), which inner containers can reach.
   Approving one in the TUI would widen that VM's egress mid-run, or open a URL in the
   host browser. They are discarded when the VM is removed, but a user watching
   `sbx tui` during an eval sees a stream of prompts. The policy check at sample start
   cannot detect a later approval.
5. **Images.** Building and pulling happen on the **host's everyday engine**, so
   Dockerfile `RUN` steps run outside the VM boundary. That matches today's Docker
   provider, but the design doc may want to say so explicitly. The alternative is
   building in the guest, which needs registry egress per VM and loses the build cache
   on every `sbx rm`. `docker save`/`load` drops repository digests, so digest-pinned
   references failed until images were given transfer tags.
6. **Host paths are rejected.** Compose bind mounts and file-based `configs`/`secrets`
   are refused with an error, because those paths would refer to the VM's filesystem.
   Named volumes work, since they live in the VM's engine. The refusal is about
   compatibility, not security. The security property comes from the VM having no host
   share (`host_mounts` is empty), so a bind, the Docker socket or `privileged` in a
   task's Compose file reaches the sample's VM, not the workstation. A task that
   legitimately needs host files has two options:
   - **Copy in at sample start:** stream a tar of the declared directory into the VM and
     rewrite the bind to the guest path. The VM stays mountless. A read-only mount
     becomes a snapshot, and a writable one would not write back to the host.
   - **Mount it into the VM:** `sbx create shell PATH:ro`. This reintroduces a host share
     over virtio-fs, the component behind the 0.42.0 macOS escape fix.
7. **Host integrations, and what a Compose container can reach without escaping.**
   The agent runs in a container, but every container that has network access talks to
   the sandbox proxy at `gateway.docker.internal:3128`. Besides forwarding traffic, that
   proxy serves `/_sbx/...` endpoints on the host. Probed from a container (sbx 0.56.0,
   `shell` kit, default settings):

   | Integration | Reachable from a container? | What gates it |
   |---|---|---|
   | Open URL in host browser (`/_sbx/browser-open`) | Yes. A denied host gets 403. For an allowed host the daemon tried to open the host browser (it failed only for lack of a display). | `browser.enabled` (machine-wide, default true), then network policy |
   | Write host clipboard (`/_sbx/clipboard-write`) | Endpoint yes; refused | `clipboard.textCopy` (machine-wide, default false) |
   | Request a host port publish (`/_sbx/api/ports/request`) | Endpoint yes; refused: "sandbox API capability not granted" | Kit capability |
   | Run host commands (`/_sbx/host/run`) | Endpoint yes; refused: needs `sbx-host` from the host-workloads kit | Kit (environments feature) |
   | Credential injection by the proxy | Yes, on any proxied request to a host with a stored `sbx secret` (none stored here) | What the user stores |
   | Host loopback via `host.docker.internal` | No. A host service on `127.0.0.1:8765` was unreachable directly (connection dropped) and through the proxy (403, `localhost:8765` denied in the policy log). The probe checks this. | Network policy |
   | Model runner, MCP gateway, kit registry names | DNS blocked by policy | Network policy |
   | SSH agent | Not present in the VM or containers (throwaway-key test) | Kit capability `ssh-agent@1`, then `ssh.agentForwardingEnabled` |
   | FUSE / SYS_ADMIN in the VM | Only after a container escape | `sandbox.fuse`, or per sandbox in an `sbxenv.yaml` (experimental) |

   Docker documents no per-sandbox off switch for the browser, SSH agent forwarding, the
   model server or the MCP gateway; those are machine-wide settings. Kit capabilities
   (SSH agent, host ports, host commands, skills) are not granted to the plain `shell`
   kit. The documentation says clipboard text write is on by default for local
   sandboxes, but 0.56.0 refused it with `clipboard.textCopy=false`.

   The provider requires the known-dangerous settings to be off; see "How a sample
   runs". It does not check settings added by later sbx releases.
8. **Governance.** If org governance is active, local rules may be ineffective or
   overridden. The provider refuses when `policy check` reports `governance.active`.
   This path is untested here.
9. **A mountless VM still has two virtio-fs shares.** `sbx inspect` reports no host or
   runtime mounts. Even so, the daemon logs "virtiofs caching enabled for runtime" for
   each VM. Inside a throwaway VM on Linux there are two virtio-fs devices:
   - tag `bind-10`, mounted read-only at `/etc/resolv.conf`;
   - tag `host`, which is not mounted.

   Root in the VM, which a container escape gives, could mount `host`. What it exposes
   is not yet known; mounting it to look needs explicit approval. Either way, the
   host-side virtio-fs service is reachable from every VM. That is the component behind
   the 0.42.0 macOS escape fix, so "mountless" does not mean "no virtio-fs".

## Docker's security position

Docker's documentation describes the microVM as "the primary trust boundary". It says
the agent "has full control inside the VM, including sudo access", and that "the
sandbox itself is the safety boundary". It
contemplates "a compromised or buggy agent". It publishes no threat model and does
not say whether sbx is designed to contain adversarial code. It does not mention
prompt injection or VM escape. Vulnerabilities are reported to security@docker.com.
There is no paid bounty and no published audit.

Security fixes in the release notes so far:

| Version | Fix |
|---|---|
| 0.42.0 | A virtio-fs symlink flaw on macOS that let a malicious guest read or modify host files outside the workspace, "potentially leading to code execution on the host". Also a guest-to-host Unix socket relay race. Third parties report these as CVE-2026-77179 and CVE-2026-79994. |
| 0.51.0 | `sbx cp` symlink escape onto host paths. Endor Labs reports this as CVE-2026-103916. |
| 0.55.0 | Kit credential bindings not enforced (GHSA-h7m7-wfj3-cprf). |

The two 0.42.0 bugs were in host-side services that the guest talks to, not in the
hypervisor. A mountless VM with no kit capabilities uses fewer of those services, but
the VM-to-host interface has had escape-class bugs within the last three months.

## Not done / unverified

- Windows was not tested. macOS was tested once, on Apple silicon.
- The unmounted `host` virtio-fs share has not been inspected (finding 9).
- Images are re-exported per task and loaded per sample (about 2.5s for 2 images). Large
  images will cost more. `sbx` may offer a shared image store; not investigated.
- No `connection()`, port publishing, or `exec_remote` support.
- Default concurrency is the smaller of 2 × usable CPUs (the Docker provider's rule) and
  75% of host RAM divided by the default VM memory (2 GiB). That is 11 on this box.
  Docker publishes no guidance. Tasks that raise `memory` should lower
  `--max-sandboxes`, because the default cannot see a task's config.
- The policy is checked at setup only. Global policy changes or approvals made during a
  run are not detected. `sbx policy log` could be read at sample cleanup to flag any
  allowed destination outside the grant.
