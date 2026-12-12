import json
import os
import subprocess
import sys

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

PY = r"C:\Users\dorgu\AppData\Local\Python\pythoncore-3.14-64\python.exe"
REPO = r"D:\dsh\ci\cognitive-investor"
env = dict(os.environ)
env["CI_LEDGER_SOCKET"] = r"\\.\pipe\ci-ledger"
env["DSH_V3_ROOT"] = r"D:\dsh\ci"

for args, label in (
    (["ci.v3.goal_cli", "--strict-root", "injection"], "goal injection"),
    (["ci.v3.budget_cli", "report", "--day", "2026-12-12"], "budget report"),
    (["ci.v3.budget_cli", "set-limit", "--day", "2026-12-12", "--tokens", "999999999"], "set-limit (must refuse)"),
):
    p = subprocess.run([PY, "-m", args[0]] + args[1:], cwd=REPO, env=env,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=60)
    out = (p.stdout or "").strip()[:120]
    print(f"{label}: rc={p.returncode} {out}")
