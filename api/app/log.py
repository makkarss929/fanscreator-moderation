"""One JSON line per event, so a workspace, media item, job and attempt can be followed with grep."""
import json
import sys
import time


def event(name: str, **fields) -> None:
    line = {"ts": round(time.time(), 3), "event": name, **fields}
    print(json.dumps(line, default=str), file=sys.stdout, flush=True)
