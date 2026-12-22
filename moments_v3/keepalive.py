"""
Run a slow job while the HTTP response stays open.

Leading spaces are valid JSON, so one is sent every few seconds and the browser still
parses the body normally. Identical requests share one running job: pressing the button
again while it works must not spend the free quota twice.
"""

import json
import threading
from typing import Any, Callable, Dict, Iterator

_jobs: Dict[str, Dict[str, Any]] = {}
_lock = threading.Lock()


def _start(key: str, fn: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    with _lock:
        job = _jobs.get(key)
        if job:
            return job
        job = {"done": threading.Event(), "result": None}
        _jobs[key] = job

    def run() -> None:
        try:
            job["result"] = fn()
        except Exception as e:
            print(f"[MomentsV3] discover failed: {e}", flush=True)
            job["result"] = {"moments": [], "detail": f"Moment discovery failed: {e}"}
        finally:
            with _lock:
                _jobs.pop(key, None)
            job["done"].set()

    threading.Thread(target=run, daemon=True).start()
    return job


def json_with_keepalive(key: str, fn: Callable[[], Dict[str, Any]], every_s: float = 10.0) -> Iterator[str]:
    job = _start(key, fn)
    while not job["done"].wait(every_s):
        yield " "
    yield json.dumps(job["result"], ensure_ascii=False)
