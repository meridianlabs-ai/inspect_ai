# Docker hardening considerations

Docker defaults we could change to make Inspect's Docker sandbox more secure. This follows on from [README.md](README.md). Nothing here has been tested against real evals yet.

**Design philosophy.** Inspect doesn't stop a user from explicitly opting in to something potentially unsafe. If a Compose file sets `privileged: true`, the risk is the user's to take. Inspect blocks only what is unsafe by default or easy to enable by mistake, such as internet access that Compose turns on when `network_mode` is left out, or a read-only Docker socket mount that looks safe but gives control of the host. A block is an error that fails the sample, naming the setting and the opt-in that allows it. Inspect prefers not to issue warnings, as a user may not see them and if there's not a clear fix/way to disable warning, they become blind to all warnings.

| Setting | Docker default | Suggested change | What it costs |
|---|---|---|---|
| CPU, memory, process count | Unlimited | Set limits on generated services (already in the design doc's Harden row) | A limit set too low makes heavy evals fail |
| Internet access | On for a task's Compose file unless it sets `network_mode: none` | Block unless the Compose file opts in | Breaks Compose-based evals that need the internet until they opt in. Only 27 of 144 inspect_evals Compose files set `network_mode: none` |
| Docker socket mount | Allowed, even read-only | Block unless the Compose file opts in | Breaks evals that mount it until they opt in. A `:ro` mount passes Inspect's mount check but still gives full control of Docker, i.e. root on the Docker host |
| `NET_RAW` capability | Granted | Drop it | Breaks `ping` and raw-socket tools, which some cyber evals need |
| `cap_drop: [ALL]` | 14 capabilities granted | Consider for generated services, after testing | May break `apt`, which needs `SETUID`/`SETGID` to switch to its `_apt` user, and anything that changes file owners |
| `no-new-privileges` | Off | On for generated services | Stops setuid binaries from gaining privileges, so `sudo` and privilege-escalation challenges stop working. Can't be a blanket default for user Compose files |
| User | Root in most images | Leave it to the eval | Many evals install packages as root. Several known runtime escapes needed root in the container |
| seccomp, AppArmor, masked `/proc` | On | **Keep**, and warn when a Compose file sets `unconfined` or `systempaths=unconfined` | Nothing |
| Remapping container root to an unprivileged user (`userns-remap`) or running Docker rootless | Off | Document as a user-side option on Linux | Docker Desktop doesn't support `userns-remap` ([#6762](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6762)) |

Resource limits, dropping `NET_RAW` and `no-new-privileges` are safe to set in the generated Compose config, which uses a plain Python image and no task Compose file. For a task's own Compose file, Inspect should warn about relaxed seccomp, AppArmor or `/proc` settings rather than change them, since evals legitimately rely on some of these.

Docker has no built-in way to allow only selected sites, so internet access stays all-or-nothing. Allowing selected sites needs a separately maintained filtering proxy beside each sample, as [#4545](https://github.com/UKGovernmentBEIS/inspect_ai/pull/4545) built (closed in favour of a plugin). Even with these changes, a malicious sample could still exhaust host resources, and samples still share a kernel.

## Why not relax seccomp so bubblewrap can run

Docker's [default seccomp profile](https://github.com/moby/profiles/blob/main/seccomp/default.json) is on unless a container is privileged or sets `seccomp=unconfined`. It allows `unshare`, `mount` and namespace-creating `clone` calls only with `CAP_SYS_ADMIN`, so bubblewrap can't run. AppArmor's `docker-default` profile and Docker's masked `/proc` also block it. Making bubblewrap work means unconfining seccomp and AppArmor, a custom profile, or `CAP_SYS_ADMIN`. Each exposes the kernel features Docker blocks to limit escapes, which is risk 1 in the design doc.
