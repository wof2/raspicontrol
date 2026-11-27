"""Append simulation process lifecycle events to a persistent log."""

import json
import os
import sys
from datetime import datetime


STATE_DIR = "/var/lib/raspicontrol"
LOG_FILE = os.path.join(STATE_DIR, "simulation.log")


def log_event(event, reason=None):
    record = {
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "event": event,
        "pid": os.getpid(),
    }
    if reason is not None:
        record["reason"] = str(reason)
    line = (json.dumps(record, ensure_ascii=True) + "\n").encode("utf-8")
    try:
        os.makedirs(os.path.dirname(LOG_FILE) or ".", exist_ok=True)
        fd = os.open(LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            if os.write(fd, line) != len(line):
                raise OSError("incomplete log write")
        finally:
            os.close(fd)
    except OSError as error:
        print("Cannot write simulation lifecycle log %s: %s" % (LOG_FILE, error),
              file=sys.stderr, flush=True)


def run_logged(run):
    log_event("start")
    try:
        reason = run()
    except KeyboardInterrupt:
        log_event("stop", "interrupted")
        raise
    except BaseException as error:
        log_event("failure", "%s: %s" % (type(error).__name__, error))
        raise
    else:
        log_event("stop", reason)
