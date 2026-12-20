"""Run every tools/test_*.py check script and report one verdict.

    python tools/run_tests.py            # all checks
    python tools/run_tests.py hdr music  # only test_hdr.py and test_music.py

Each script runs in its own process (they patch module globals and start Qt),
with a time limit. Exit code 0 only when every script passed; build.ps1 and the
release workflow run this before building the exe.
"""

import glob
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TIME_LIMIT_S = 600


def main():
    wanted = sys.argv[1:]
    scripts = sorted(glob.glob(os.path.join(ROOT, "tools", "test_*.py")))
    if wanted:
        scripts = [s for s in scripts if os.path.basename(s)[5:-3] in wanted]
    env = dict(os.environ, PYTHONIOENCODING="utf-8", QT_QPA_PLATFORM=os.environ.get("QT_QPA_PLATFORM", "offscreen"))
    failed = []
    for script in scripts:
        name = os.path.basename(script)
        t0 = time.monotonic()
        try:
            proc = subprocess.run([sys.executable, script], cwd=ROOT, env=env, capture_output=True, check=False,
                                  text=True, encoding="utf-8", errors="replace", timeout=TIME_LIMIT_S)
            ok, output = proc.returncode == 0, proc.stdout + proc.stderr
        except subprocess.TimeoutExpired as e:
            ok, output = False, f"timed out after {TIME_LIMIT_S} s\n{e.stdout or ''}"
        print(f"{'PASS' if ok else 'FAIL'}  {name}  ({time.monotonic() - t0:.0f} s)", flush=True)
        if not ok:
            failed.append(name)
            lines = [ln for ln in output.splitlines() if "FAIL" in ln or "Error" in ln or "Traceback" in ln]
            for ln in (lines or output.splitlines())[-15:]:
                print("      " + ln)
    print(f"\n{len(scripts) - len(failed)}/{len(scripts)} test scripts passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
