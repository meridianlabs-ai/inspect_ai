# Docker hardening considerations

Docker defaults we could change to make Inspect's Docker sandbox more secure. This follows on from [README.md](README.md). Nothing here has been tested against real evals yet.

| Setting | Docker default | Suggested change | What it costs |
|---|---|---|---|
| CPU, memory, process count | Unlimited | Set limits on generated services (already in the design doc's Harden row) | A limit set too low makes heavy evals fail |
| Internet access | On for a task's Compose file unless it sets `network_mode: none` | Require an explicit opt-in | Breaks Compose-based evals that need the internet until they opt in |
| Docker socket, privileged mode | Allowed | Reject unsafe config, e.g. a Docker socket mount or `privileged: true` | Breaks evals that rely on these until they opt in |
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
