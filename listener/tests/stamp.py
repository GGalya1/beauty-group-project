import json, sys, time
for line in sys.stdin:
    if line.startswith("{"):
        e = json.loads(line); e["_recv"] = time.time(); print(json.dumps(e), flush=True)
