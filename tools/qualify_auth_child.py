#!/usr/bin/env python3
"""Start server.py with mail captured to a file, for tools/qualify_auth.py only.

Real delivery needs an SMTP server with a trusted certificate on port 587 or 465,
which CI does not have. Everything else is the unchanged server: the outbox only
replaces event_mail.configured() and event_mail.send_system().
"""

import fcntl
import json
import os
from pathlib import Path
import runpy
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import event_mail  # noqa: E402

OUTBOX = Path(os.environ["KEVENOS_QUALIFY_OUTBOX"])


def send_system(s, to, subject, body):
    line = json.dumps({"to": to, "subject": subject, "body": body, "pid": os.getpid()}) + "\n"
    with OUTBOX.open("a", encoding="utf-8") as outbox:
        fcntl.flock(outbox, fcntl.LOCK_EX)
        outbox.write(line)
    return "sent"


event_mail.configured = lambda: True
event_mail.send_system = send_system
sys.argv = [str(ROOT / "server.py"), *sys.argv[1:]]
runpy.run_path(str(ROOT / "server.py"), run_name="__main__")
