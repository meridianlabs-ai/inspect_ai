# docker-sbx prototype

An Inspect sandbox provider that runs each sample's Compose project inside its own
[Docker Sandboxes](https://docs.docker.com/ai/sandboxes/) microVM (`sbx`). The example
eval has two services, `agent` and `web_server`, with HTTPS egress to PyPI only. The
egress grant is scoped to the sample's VM. The machine-wide sbx policy stays deny-all.

```sh
# from this directory, with sbx signed in and the global policy set to deny-all
PYTHONPATH=. uv run --project ../../.. --locked inspect eval sample.py --model mockllm/model
PYTHONPATH=. uv run --project ../../.. --locked inspect eval sample.py -T samples=4 --max-sandboxes 4 --model mockllm/model
PYTHONPATH=. uv run --project ../../.. --locked python -m pytest test_provider.py
```

`bench.py` runs the same workload on `docker` and `docker-sbx`; see
[Testing on macOS](#testing-on-macos) for the commands.

## Summary: is sbx suitable?

**Verdict, tested on Linux and macOS (Apple silicon):** sbx is workable as an opt-in
provider for evals that need allowlisted egress or that run capable agents on a laptop.
It is not suitable as the default. On macOS it behaved the same as on Linux, with similar
cost (see [Results on macOS](#results-on-macos)).

**What it does better than the docker provider.** References are to the exposures in
[the design note](../README.md).

- **Unexpected network access.** Egress is denied unless allowed, whatever the task's
  Compose file says.
  - The task's Compose file lists sbx network rules, which apply to that sample's VM
    only. A proxy on the host enforces them, so root in the VM cannot bypass them.
  - Rules that name HTTP methods also block domain fronting and any method not listed.
    Tools that ignore the proxy settings get nothing from those hosts.
  - Plain host rules (`allow_domains`, or a `network` rule without `method`) allow any
    TCP traffic to the host, with or without the proxy.
  - Host loopback services, cloud metadata, UDP and raw TCP are blocked.
  - At the end of each sample the provider stops the VM and audits it on the host. The
    VM's rules must be exactly the ones it was given, and everything its policy log
    shows as allowed must still be allowed by them. A failed audit makes the sample error. Examples
    this catches: an approval, or a global rule added mid-run.
  - The docker provider cannot allowlist hosts without extra enforcement.
- **Host files and Docker privileges.** The VM has no host mounts. `privileged`, or the
  Docker socket inside the VM, reaches only that VM. A bind of the host's Docker socket is
  refused. Read-only bind mounts and file-based configs and secrets are copied into the
  VM. Paths that hold credentials or sbx state are refused, and so are copies over
  1 GiB.
  - Files a task names are copied into a VM that may have egress. Only unnamed host
    files are out of reach.
  - Each VM still has a virtio-fs device backed by the host's `/`. A path filter in the
    host-side VM process reduces it to an empty, read-only directory (finding 9).
- **Scope of a container escape.** An escape lands in a throwaway VM with its own kernel
  and engine. This matters on macOS as well as Linux: an escape into Docker Desktop's VM
  reaches `/Users` and the user's other containers.
- **Workstation availability.** Each sample gets a hard budget for CPU, memory and the
  disk behind its Docker engine (`disk`, default 10 GiB), plus its own kernel resources.
  The VM's root filesystem is a further 20 GiB overlay.
- **Compatibility.** Compose runs unchanged inside the VM. These work:
  - a two-service eval with a built image and a digest-pinned image;
  - a read-only bind mount;
  - exec, files, users, timeouts and cancellation.

**What counts against it.**

- **Security posture.** sbx is built for coding agents, not adversarial workloads.
  Docker publishes no threat model, audit or bounty. It shipped VM-to-host escape-class
  fixes in host-side services within the last three months (0.42.0, macOS). Releases are
  frequent, the runtime is proprietary, and Docker sign-in is required.
- **Machine-wide state.** Per-sandbox egress rules are added on top of the global
  policy, so the provider needs the global policy to be deny-all with no grants. That
  conflicts with anyone who also uses sbx day to day with the Balanced preset. Two ways
  round it don't work:
  - Policy profiles could have separated the two, but they come only from org
    governance.
  - A per-VM `deny **` also overrides the VM's own allow rules (tested).

  Other machine-wide state:
  - Risky host features (browser, clipboard, SSH agent forwarding, Remote Control) are
    machine-wide settings. There are 62 settings and the number is growing. We refuse
    only on the known-dangerous ones, so users must review new features themselves.
  - Blocked requests show up as approval prompts. Users must ignore them, because
    approving one widens egress mid-run. The end-of-sample audit catches this after the
    fact, but it cannot prevent the request from going through. One case it misses: a
    rule that widened an already-allowed host (more methods, say) and was removed again
    before the sample ended. The policy log records only `host:port`, not the method.
- **Behaviour built for interactive use.** VMs stop automatically 30s after the last
  session ends. Detached mode prevents this, but VMs then survive a hard kill until
  cleanup (`python cleanup.py`).
- **Allowlist trade-off.** Each eval chooses its own rules:
  - Rules that list HTTP methods work only for proxy-aware web traffic, and block domain
    fronting.
  - Plain host rules allow any TCP traffic to the host, but permit domain fronting
    through shared CDNs.
- **Cost.** Compared with the docker provider:
  - Setup is about 10–14s per sample, against about 4s.
  - Each exec is about 2–3× slower.
  - Each sample uses about 1 GiB, which gives a default concurrency of 11 on this box.
  - Images are built on the host engine and loaded into every VM.
- **Gaps.**
  - Writable bind mounts are refused, because the copy in the VM is never written back.
  - There is no `connection()`, port publishing or `exec_remote`.
  - Windows and org governance are untested.

**Open questions:**

- How common is domain fronting? This decides whether TCP rules are acceptable.
- Would Docker document the `host` virtio-fs share and its path filter (finding 9)? The
  filter is now the only thing between a VM escape and the user's files.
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
cd design/sandbox-security/docker-sbx
PYTHONPATH=. uv run --project ../../.. --locked python -m pytest test_provider.py
```

**Runs.** In a second terminal, start a service on the Mac's loopback interface so that
the probe's host-loopback checks have something to reach:
`python3 -m http.server 8765 --bind 127.0.0.1`.

```sh
alias ie='PYTHONPATH=. uv run --project ../../.. --locked inspect eval'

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
PYTHONPATH=. uv run --project ../../.. --locked python bench.py logs/bench-*

# 4. Interrupts. Ctrl-C during a 4-sample run: `sbx ls` should be empty afterwards.
#    Then `kill -9` the inspect process during a run: VMs remain in `sbx ls`
#    until `PYTHONPATH=. uv run --project ../../.. --locked python cleanup.py`.
```

Record the following during the runs:

- **Resources:** peak memory in Activity Monitor during the 4-sample run, plus `df -h /`
  before and after. Also record the default concurrency:
  `PYTHONPATH=. uv run --project ../../.. --locked python -c "from inspect_docker_sbx import DockerSbx; print(DockerSbx.default_concurrency())"`.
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
x-inspect_docker_sbx:
  allow_domains:    # shorthand: plain host rules, as in the k8s provider
    - pypi.org
    - files.pythonhosted.org
  network:          # sbx rules as written; omit both keys for no network access
    - allow: [pypi.org:443, files.pythonhosted.org:443]
      method: [GET, HEAD]
    - allow: "**.example.com"
      method: ANY
      path: /api/**
    - allow: 10.1.2.0/24
      protocol: both
    - deny: bad.example.com
  cpus: 2
  memory: 2g
  disk: 10g   # the VM's /var/lib/docker: images, containers and volumes
```

The extension name follows the docker provider's (`x-inspect_docker_sandbox`).

**`allow_domains`** is a list of hosts, with the same name as the k8s provider's
setting. It becomes one plain `sbx policy allow network` rule for those hosts: any
port, any TCP traffic, wildcards as below. Use `network` for anything else.

**`network`** is a list of sbx network rules. The provider does not interpret them.
- **Mapping.** Each rule becomes one `sbx policy allow|deny network` command, with
  `--sandbox <vm>` added:
  - `allow` or `deny` holds the hosts;
  - `method`, `path`, `query` and `protocol` map to the flags of the same name.
- **Syntax and matching** are sbx's own, from `sbx policy allow network --help`: hosts,
  wildcards (`*.` for one label, `**.` for any number), ports, IP addresses and CIDR
  ranges.
- **Example:** pip needs `files.pythonhosted.org`, where the wheels are served, as well
  as `pypi.org`.

Choose between the two kinds of rule:
- **With `method`**, a rule is an HTTP rule. The sandbox proxy decrypts each request
  and checks its host, method and path. That blocks domain fronting, but only
  proxy-aware web traffic gets through.
- **Without `method`** (and for `allow_domains`), a rule allows any TCP traffic to the
  host, through the proxy or directly. The proxy does not decrypt it. That suits
  non-web protocols, but permits domain fronting through shared CDNs (finding 2) and
  any HTTP method.

Measured with the sample eval on Linux (2026-12-14): with `allow_domains: [pypi.org,
files.pythonhosted.org]`, pip installs work, but a fronted request (SNI `pypi.org`, Host
`www.python.org`), a POST to `pypi.org` and a direct connection to `pypi.org` that
bypasses the proxy all got through. With the GET/HEAD rule in `compose.yaml`, all three
are blocked.

Nothing stops a task from allowing `**`, an IP address or a local name. That is the eval
author's decision, as it is in the docker provider today.
- **`disk`** is checked inside the VM after creation. The provider sets it through
  `DOCKER_SANDBOXES_DOCKER_SIZE`, so the user's `sandbox.disk.dockerVolume` setting does
  not apply.

**Host files.** A bind mount must be `read_only`. The provider copies it into the VM
(`/home/agent/inspect-sbx/files/<n>`) at sample start and rewrites the source. It copies
file-based `configs` and `secrets` the same way.
- A writable bind mount is refused: writes would land in the VM's copy and never reach
  the host. So is `volumes_from: [svc:rw]` on a service that has bind mounts.
- Symlinks inside a copied directory are copied as links, as a bind mount would show
  them. Nothing outside the named paths is read.
- These sources are refused:
  - anything that is neither a regular file nor a directory, such as the Docker socket;
  - device nodes and FIFOs inside a copied directory;
  - copies totalling more than 1 GiB;
  - `/` and the home directory;
  - paths under `/proc`, `/sys` or `/dev`;
  - any path overlapping a credentials or sbx state directory in the home directory,
    such as `~/.ssh`, `~/.aws`, `~/.docker`, `~/.sbx` or `~/.local/state/sandboxes`.

  Copied files sit in a VM that may have egress, so the last two rules mirror sbx's own
  `mounts.allowSensitiveState` guard.

The copy is archived once per task, so changes to the host files during a run are not
seen.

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
     injection, mounts over sbx's own state, and a `shell` kit shortcut. If one of them is missing from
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
   Archive the host files the project names into a second tarball.

**Each sample:**

1. Create the VM with no workspace path, so nothing is mounted. The disk size goes in
   the environment:

   ```sh
   DOCKER_SANDBOXES_DOCKER_SIZE=<disk> sbx create docker.io/sbx/shell@sha256:<pinned> \
     --name inspect-sbx-<id> --skills off --static-mcp none --cpus <n> --memory <size>
   ```

   `sbx inspect` then confirms `host_mounts` and `runtime_mounts` are empty.
2. Switch the VM to detached mode (`sbx run -d --name <vm>`). `sbx inspect` must then
   report `detached: true` and `state: running`, or the sample fails. See finding 3.
3. Add the task's network rules, each scoped to the VM, then verify:
   - `sbx policy ls <vm>` must show no foreign grants, before or after the rules are
     added. The IDs of the VM's rules are recorded.
   - `sbx policy check` must deny a control URL and report governance inactive.
4. Stream the image tarball into the VM's private engine with
   `sbx exec -i <vm> docker load`. Stream the host-file tarball through `tar -x`.
5. Write the CA file (the proxy CA followed by the VM's public roots, since plain host
   rules are not decrypted) and the rewritten Compose file into the VM. Check that
   `/var/lib/docker` is no larger than `disk`. Then run `docker compose up --wait`. The
   rewritten file has no builds, sets `pull_policy: never`, and gives every service the
   proxy env and CA.
6. Run `exec`, `read_file` and `write_file` through
   `sbx exec <vm> docker exec <container> ...`. The container ID is resolved once per
   service, because `docker compose exec` adds about 60 ms per call.
7. Unless the sample was interrupted, audit its egress:
   1. `sbx stop <vm>` (about 0.2s), so nothing reaches the network between the audit
      and removal.
   2. Re-read `sbx policy ls <vm>`. There must be no foreign grants, and the VM's rule
      IDs must be exactly those recorded at sample start.
   3. Read `sbx policy log <vm> --limit 0`; 0 means all entries. For every destination
      allowed, `sbx policy check` (network, then HTTP) must say the VM's rules still
      allow it. sbx does the matching, so the provider never reimplements it.
8. Remove the VM with `sbx rm -f <vm>`, which also removes its scoped rules and pending
   approvals. Removal happens even if the audit fails or raises. A failed audit then
   raises from sample cleanup, which Inspect records as a sample error.
   - With `retry_on_error`, the sample may be retried and pass. The failed attempt
     stays in the log's error retries.
   - `fail_on_error` tolerance can absorb the error.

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
- Mid-run grant test (2026-12-14): a global `allow network github.com:443` was added
  while a sample idled, after its start-up checks. The probe then reached github.com.
  The end-of-sample audit made the sample error. It reported two problems: the global
  rule (`egress grant not made by docker-sbx: allow network github.com:443 …`) and the
  log entry (`allowed github.com:443`). A 4-sample run with no change passed the same
  audit. The rule was removed afterwards; removing it with `--no-input` needs `--force`.
- Host files, disk and wildcards (2026-12-14):
  - `web_server` serves a read-only bind mount (`./site`), copied into the VM.
  - Writing to the mount fails inside the container.
  - `disk: 4g` gave a 4 GiB `/var/lib/docker`.
  - A variant allowing `**.pythonhosted.org:443` passed the probe and the audit.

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
   start and again for every VM after the grant. A per-VM deny cannot stand in for the
   global one. With `deny network **` and an HTTP allow for `pypi.org` both scoped to
   one VM, `policy check` denied pypi.org ("Denied by local rule").
2. **Host-name TCP rules do not limit egress to one site.** With
   `allow network pypi.org:443`, a client can connect to any IP with SNI `pypi.org`. The
   proxy re-resolves the name, so the IP is not a bypass. But an inner
   `Host: www.python.org` returned python.org's page, which is domain fronting through
   Fastly. HTTP rules (`--method`/`--path`) make the proxy decrypt and check Host and
   method. That enforcement only happens on the **forward-proxy** path. Transparent
   connections to an HTTP-ruled host are refused ("L7 enforcement unavailable"), so they
   fail closed. The example eval therefore uses HTTP rules; the choice is each eval's.
   The provider always injects `HTTP(S)_PROXY`,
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
   cannot detect a later approval. The end-of-sample audit of `sbx policy log` does, and
   fails the sample.
5. **Images.** Building and pulling happen on the **host's everyday engine**, so
   Dockerfile `RUN` steps run outside the VM boundary. That matches today's Docker
   provider, but the design doc may want to say so explicitly. The alternative is
   building in the guest, which needs registry egress per VM and loses the build cache
   on every `sbx rm`. `docker save`/`load` drops repository digests, so digest-pinned
   references failed until images were given transfer tags.
6. **Host paths are copied, not mounted.** Inside the VM, a Compose bind path refers to
   the VM's filesystem. The provider therefore copies read-only bind mounts and
   file-based `configs`/`secrets` in at sample start, and refuses writable binds (see
   [Task configuration](#task-configuration)). Named volumes work, since they live in
   the VM's engine.

   The security property comes from the VM having no host mounts. `privileged`, or the
   Docker socket inside the VM, reaches the sample's VM, not the workstation. Copying
   keeps the VM free of mounts, but whatever a task names is copied in. That is why
   credential and sbx state directories are refused.

   The alternative, `sbx create shell PATH:ro`, would expose a host directory through
   the share described in finding 9, widening its path filter.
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

   Four settings that are on by default were reviewed and left alone:
   - **`sandbox.fuse`** gives `/dev/fuse` and SYS_ADMIN inside the VM. That matters only
     after an escape, which already gives root in the VM.
   - **`model.server.enabled`** runs a model server on the host. It is unreachable from
     a sample under deny-all.
   - **`kit.allowLocalKits`** does not matter, because the kit is pinned by registry
     digest.
   - **`platform.allowExperimentalFeatures`** has no reviewed effect on a plain `shell`
     kit.

   `mounts.allowSensitiveState` is off by default and must stay off. It would let a
   mount expose sbx's own state and credentials.
8. **Governance.** If org governance is active, local rules may be ineffective or
   overridden. The provider refuses when `policy check` reports `governance.active`.
   This path is untested here.
9. **A mountless VM still has a virtio-fs share backed by the host's `/`.** `sbx
   inspect` reports no host or runtime mounts. Even so, the daemon logs "virtiofs
   caching enabled for runtime" for each VM. A throwaway VM on Linux (sbx 0.56.0) has
   two virtio-fs devices:
   - tag `bind-10`, mounted read-only at `/etc/resolv.conf`;
   - tag `host`, which is not mounted.

   The `sbx exec` shell is root-capable: `sudo` gives full capabilities in a privileged
   container in the VM. From there, a mount syscall on `host` succeeded. `mount(8)` is
   not installed, but `python3` is.
   - **What the VM sees:** an empty directory reporting the size of the host's root
     filesystem (96 GiB).
   - **Host paths:** direct lookups returned "No such file or directory"
     (`etc/hostname`, `home/<user>/.ssh`, `tmp`, `proc/self/status`, sbx's state
     directory). `..` stayed in the guest.
   - **Writes:** file and symlink creation failed with "Permission denied", even on a
     read-write mount.
   - **Host side:** the VM process (`/usr/libexec/docker-docklet`, running as the user)
     serves the share itself and holds open handles to `/`.

   So the VM-to-host file boundary is a path filter inside a process that runs as the
   user, over a share rooted at `/`. With no mounts the filter exposes nothing. A bug in
   it would expose everything the user can read. That is the class of the 0.42.0 macOS
   fix ("read or modify host files outside the workspace"). The provider cannot remove
   the device. Keeping VMs mountless keeps the filter at its narrowest. Not checked on
   macOS.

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

- Windows was not tested. macOS was tested once, on Apple silicon, before the host-file
  copies, the disk setting and the egress audit were added.
- The `host` virtio-fs share was inspected on Linux only (finding 9).
- Images are re-exported per task and loaded per sample (about 2.5s for 2 images). Large
  images will cost more. `sbx` may offer a shared image store; not investigated.
- No `connection()`, port publishing, or `exec_remote` support.
- Default concurrency is the smaller of 2 × usable CPUs (the Docker provider's rule) and
  75% of host RAM divided by the default VM memory (2 GiB). That is 11 on this box.
  Docker publishes no guidance. Tasks that raise `memory` should lower
  `--max-sandboxes`, because the default cannot see a task's config.
- The egress audit runs at sample cleanup. It detects widened egress after the fact; it
  does not stop it. Its gaps:
  - It is skipped for interrupted samples and with `--no-sandbox-cleanup`.
  - It misses a rule that widened an already-allowed host and was removed before
    cleanup.
  - Whether sbx ever truncates or rotates the policy log is unknown.
