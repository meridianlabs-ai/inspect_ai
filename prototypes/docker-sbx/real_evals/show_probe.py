import sys
from inspect_ai.log import read_eval_log
for path in sys.argv[1:]:
    log = read_eval_log(path)
    print("####", log.eval.task_args.get("profile"), log.status, log.error and log.error.message[:300])
    for s in log.samples or []:
        if s.error: print("  SAMPLE ERROR:", s.error.message[:800])
        for k, v in (s.metadata.get("probes") or {}).items():
            out = " ".join(v["out"].split())[-160 if k != "host policy log" else -900:]
            print(f"  {k:40} rc={v['rc']:<4} {out}")
