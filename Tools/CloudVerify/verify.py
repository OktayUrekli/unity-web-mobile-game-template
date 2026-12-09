#!/usr/bin/env python3
"""Every check of the project that runs without Unity, with one line per step at the end.

    python3 Tools/CloudVerify/verify.py              # all steps
    python3 Tools/CloudVerify/verify.py compile      # only the named steps
    python3 Tools/CloudVerify/verify.py --list

Exit code 0: every step passed. 1: a step found problems. 2: a step could not run (network, disk).
What each step proves and what it cannot is in `.claude/skills/unity-verify/SKILL.md`.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]

# name -> (what it checks, command). A step passes with exit code 0; 2 means it could not run.
STEPS = {
    "compile": ("every script assembly compiles against the Unity Editor's assemblies",
                [sys.executable, str(HERE / "compile_check.py")]),
    "tests": ("the EditMode tests that need no engine",
              [sys.executable, str(HERE / "test_check.py")]),
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("steps", nargs="*", help="steps to run (default: all)")
    parser.add_argument("--list", action="store_true", help="list the steps and exit")
    args = parser.parse_args()
    if args.list:
        for name, (what, _) in STEPS.items():
            print(f"{name:10} {what}")
        return 0
    unknown = [name for name in args.steps if name not in STEPS]
    if unknown:
        parser.error(f"unknown step(s): {', '.join(unknown)} (known: {', '.join(STEPS)})")

    outcomes = {}
    for name in args.steps or list(STEPS):
        what, command = STEPS[name]
        print(f"\n===== {name}: {what} =====", flush=True)
        started = time.time()
        code = subprocess.run(command, cwd=REPO_ROOT).returncode
        outcomes[name] = (code, time.time() - started, "")

    print("\n===== summary =====")
    for name, (code, seconds, hint) in outcomes.items():
        verdict = {0: "PASSED", 2: "COULD NOT RUN"}.get(code, "FAILED")
        print(f"{name:10} {verdict:14} {seconds:6.0f} s" + (f"  ({hint})" if hint else ""))
    codes = [code for code, _, _ in outcomes.values()]
    if any(code not in (0, 2) for code in codes):
        print("CLOUD VERIFY FAILED")
        return 1
    if 2 in codes:
        print("CLOUD VERIFY INCOMPLETE")
        return 2
    print("CLOUD VERIFY PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
