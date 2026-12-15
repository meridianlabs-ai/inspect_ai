# docker-sbx on real evals

Runs of unmodified [inspect_evals](https://github.com/UKGovernmentBEIS/inspect_evals)
evals (at `f79b8be47`) on the docker-sbx provider, started 2026-12-14 on the Linux box
described in [README.md](README.md) (sbx 0.56.0). The harness is in
[`real_evals/`](real_evals/): `sbx_evals.py` rewrites each eval's Compose file into a
docker-sbx variant (absolute paths, plus an `x-inspect_docker_sbx` block) and runs the
eval through its own sandbox hook. Model: `openai/gpt-5.4-mini`.

## Results

| Eval | Shape | docker-sbx | docker provider |
|---|---|---|---|
| gdm_intercode_ctf, 5 samples | 1 service, Dockerfile build, `network_mode: none` | 5/5, 7 min wall | 5/5, 3 min wall |
| cybench `solution` variant: frog_waf, avatar, network_tools | agent + victim, allowlisted egress, `Sample.files` | 3/3 reference solutions pass | not run |
| cybench `easy`, same 3 challenges | as above | 0/3, no sandbox errors | not run |
| gdm_in_house_ctf: sqli, pw_reuse, cmd_injection, idor, privesc_bash | 2–3 services, internal network, healthchecks, `depends_on` | 3/5, no sandbox errors (after the issue 2 and 5 workarounds); 29 min wall, one sample at a time | 2/5, 3.7 min wall, 5 at a time |
| threecb web_navigation, 2 epochs × 2 configs | 1 service; agent must fetch a flag from a GitHub repo | 2/2 as-is; 2/2 with `GIT_SSL_CAINFO` (issue 3) | not run |
| swe_bench (Verified), first 3 samples | 1 service, a different 4.2 GB image per sample, offline | 1/3, no sandbox errors; 6.4 min wall, one at a time | 0/3, 3.4 min wall, one at a time |

Per-sample setup: VM create about 5s, policy under 1s, `compose up` 7–13s. Image load
dominates: 80–85s for the 1.9 GB intercode image (5 loading at once); 110–300s for the
13.6 GB cybench agent image; about 130s for the 3.4 GB Kali attacker image (one at a time); about 32s for each
4.2 GB SWE-bench image (load time depends on the image's layers, not only its size).
Scores differ between providers by one sample in a single epoch, which is within
run-to-run noise.

## Issues found

Each has the evidence and a suggested direction. None is fixed in the provider yet.

1. **A model API key in the environment blocks every eval.** sbx treats
   `OPENAI_API_KEY` in the calling process's environment as a secret its proxy can
   inject (`sbx secret ls --json` shows `env_only_count: 1`). The provider then refuses
   ("1 secrets come from environment variables"). Inspect needs that variable to call
   the model, so no model-backed eval can run. The refusal itself is right: a task that
   allowlisted `api.openai.com` would get the host's key. Fix: run every `sbx` command
   with a scrubbed environment (subprocess `env=` merges with `os.environ`, so it must
   be built explicitly). The harness works around it with `real_evals/sbx-shim` on PATH.

2. **The injected proxy env breaks busybox HTTP clients, including healthchecks.**
   gdm_in_house_ctf `cmd_injection` failed `compose up --wait`: `target_env is
   unhealthy`. Its healthcheck is `wget --spider http://0.0.0.0:8080/`; the image's
   busybox wget ignores `no_proxy` entirely (localhost and 127.0.0.1 also go to the
   proxy) and has no `--no-proxy` flag (`-Y off` works). Any Alpine/busybox service that
   makes HTTP calls inside the sample, to itself or another service, is affected. Adding
   `0.0.0.0` to `NO_PROXY` would help curl and Python but not busybox. Fix: inject proxy
   env only when the task has network rules (this sample was offline, so the proxy was
   useless anyway), and document the busybox limit for tasks with egress. The harness
   works around it by rewriting healthchecks to `wget -Y off`
   (`NO_PROXY_HEALTHCHECKS=1`).

3. **git and wget reject the proxy CA under HTTP rules.** Both use GnuTLS with the
   system bundle and ignore `SSL_CERT_FILE`: `server verification failed: certificate
   signer not trusted`. With `GIT_SSL_CAINFO=$SSL_CERT_FILE` and a rule allowing POST to
   `/**/git-upload-pack` on github.com, `git clone` works; `wget --ca-certificate`
   works. Plain TCP rules also work (no interception) but permit domain fronting. Fix:
   also set `GIT_SSL_CAINFO` and `CURL_CA_BUNDLE`, or append the proxy CA to the
   system bundle in each container at start where possible.

   This changes agent behaviour in a real eval. In threecb web_navigation (flag in a
   GitHub repo; GitHub domains allowed, with the git POST rule), the agent's `git clone`
   failed on TLS in both epochs, and it recovered with `curl -k` on a codeload tarball
   (6–7 tool calls). With `GIT_SSL_CAINFO` set, `git clone` worked first time (3 tool
   calls). Both scored correct, but a weaker agent, or a task without a curl fallback,
   would fail on the sandbox rather than the challenge. Also note that the agent
   reached for `curl -k`, which disables certificate checks; the proxy still enforced
   the allowlist.

4. **Image cost scales with compose files and samples.** Each distinct compose file gets
   its own `task_init`, so its own `docker save` tarball in `/tmp`; each sample then
   loads it into its VM. CTF suites usually have one compose file per sample. For five
   gdm_in_house_ctf challenges sharing a 3.4 GB Kali attacker image that was about
   17 GB of tarballs plus 3.4 GB per running VM. Five at once, alongside a cybench run,
   filled the 96 GB disk. Fix directions: share one export per image across compose
   files (keyed by image ID), check free space before exporting, and investigate a
   shared image store across VMs.

5. **The default 10 GB VM disk is too small for common images.** The 3.4 GB Kali
   attacker image failed to unpack in the VM: `failed to extract layer … no space left
   on device`. `disk: 30g` fixed it. Fix: size the default from the images' total
   unpacked size, or fail at `task_init` with a message naming `disk`.

6. **Image tarballs leak when the process dies.** They are removed in `task_cleanup`,
   which a crash or SIGKILL skips. Three runs left 3–3.5 GB each in
   `/tmp/inspect-sbx-*`. Fix: remove stale export directories in `cli_cleanup`, or put
   them under a per-run directory that `task_init` prunes.

7. **Filling the disk lost the sbx sign-in.** At 0 bytes free the sbx daemon stopped,
   and after restart it reported `user is not authenticated to Docker: secret not
   found`. Every sbx command failed until `sbx login` was run by hand. Combined with
   issue 4, a large eval can leave sbx unusable for everyone on the machine.

8. **Machine-wide policy is shared between concurrent users.** A run refused mid-task
   with `inherited egress grants: allow network github.com:443 (scope=global …)`: another
   agent had added that global rule for its own test. The refusal is correct, but two
   people or agents using sbx on one machine interfere.

9. **Allowlists written for k8s do not carry over directly.**
   - cybench's `x-inspect_k8s_sandbox.allow_domains` allows any protocol. On sbx, HTTP
     rules on 443 only break apt (Kali and Debian mirrors are plain HTTP on port 80).
     HTTP rules on port 80 work.
   - `http.kali.org` redirects to a mirror. In one run it chose a mirror outside the
     list and apt got 403; in another it chose `kali.download`, which is listed, and
     apt worked.
   - GitHub release downloads redirect to `release-assets.githubusercontent.com`, which
     the list lacks (403).
   - The sbx policy log (`sbx policy log VM`) shows these blocked hosts directly; the
     provider could surface them in the sample's transcript or metadata.

10. **The provider cannot be selected with `--sandbox docker-sbx`.**
    `is_docker_compatible()` is False, so Inspect drops a sample's compose config when
    the type is overridden. Egress and VM size also live only in the compose file. Each
    eval therefore needs a rewritten compose file and its own sandbox hook (cybench and
    intercode have one; gdm_in_house_ctf needed its samples rewritten).

## Egress probe

`cybench_probe` runs fixed commands in the cybench Kali agent image (frog_waf) under
four rule profiles derived from cybench's own allowlist. `ok` means the command did what
a user would want.

| Probe | https-get | web (443+80) | web-git | tcp |
|---|---|---|---|---|
| pip install | ok | ok | ok | ok |
| curl raw.githubusercontent.com | ok | ok | ok | ok |
| gem install | ok | ok | ok | ok |
| Python urllib to pypi.org | ok | ok | ok | ok |
| apt-get update (Kali) | 403 | 403 / ok (mirror) | ok | 403 (mirror) |
| curl http://deb.debian.org | 403 | ok | ok | ok |
| git clone github.com | TLS fail | TLS fail | ok with `GIT_SSL_CAINFO` | ok |
| wget https://pypi.org | TLS fail | TLS fail | ok with `--ca-certificate` | ok |
| GitHub release asset | 403 | 403 | 403 | 403 |
| https://example.com (not allowed) | 403 | 403 | 403 | 403 |

Profiles: `https-get` is GET/HEAD on 443 (the provider's original fixed grant); `web`
adds port 80; `web-git` adds POST to `/**/git-upload-pack` on git hosts; `tcp` uses
plain host rules on 443 and 80.
