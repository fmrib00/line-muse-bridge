"""Stand-in for muse-cli used by the tests. Behaviour is driven by files in FAKE_MUSE_DIR:
  logged_in      present = cookies valid (else exit 2, like muse-cli's auth error)
  calls.log      every invocation is appended here
"""
import json
import os
import sys
from pathlib import Path

d = Path(os.environ["FAKE_MUSE_DIR"])
args = sys.argv[1:]
with open(d / "calls.log", "a", encoding="utf-8") as f:
    f.write(json.dumps(args, ensure_ascii=False) + "\n")

if not (d / "logged_in").exists():
    print("auth error: cookies expired", file=sys.stderr)
    sys.exit(2)

cmd = args[0]
if cmd == "send":
    print(json.dumps({"sent": True, "reply": {"seq": 7, "role": "assistant", "text": "回声：" + args[1]}},
                     ensure_ascii=False))
elif cmd == "session-start":
    print(json.dumps({"session_id": "sess-123", "title": "LINE"}))
elif cmd == "history":
    print(json.dumps([{"seq": 3, "role": "user", "text": "hi"},
                      {"seq": 4, "role": "assistant", "text": "hello"}]))
elif cmd == "status":
    print(json.dumps({"vm_id": "vm-1"}))
else:
    sys.exit(3)
