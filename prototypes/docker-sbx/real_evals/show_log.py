import sys
from inspect_ai.log import read_eval_log
for path in sys.argv[1:]:
    log = read_eval_log(path)
    print("####", log.eval.task, log.status, log.error and log.error.message[:300])
    if log.stats: print("   time", log.stats.started_at, log.stats.completed_at)
    for s in log.samples or []:
        sc = {k: v.value for k, v in (s.scores or {}).items()}
        tools = sum(1 for m in s.messages if m.role == "tool")
        print(f"  {s.id!s:30} ep{s.epoch} score={sc} tool_calls={tools} time={s.total_time and round(s.total_time)}s err={s.error and s.error.message[:400]!r}")
