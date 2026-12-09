#!/usr/bin/env python3
"""Run the project's EditMode tests without Unity.

    python3 Tools/CloudVerify/test_check.py
    python3 Tools/CloudVerify/test_check.py --list-unity     # also name the tests that need Unity

The test assemblies are the ones `compile_check.py` builds for the Editor of the committed platform: every
EditMode test assembly of the project (`UNITY_INCLUDE_TESTS`, Editor only). They run with Unity's own NUnit on
the .NET runtime that ships with the Editor (TestRun/TestRun.cs). There is no engine behind the Unity assemblies, so:

- tests of plain logic run for real; a failed assertion fails the step;
- as in Unity's runner, a test that logs an error or an exception fails;
- a test that reaches native engine code (JsonUtility, GameObject, the profiler, LogAssert) is reported as
  "needs Unity", not as a failure: run it in the Editor (`unity-verify`) when it matters.

Exit code 0: no test failed. 1: a test failed or a test assembly does not compile. 2: the check could not run.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import compile_check  # noqa: E402
import fetch_unity  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list-unity", action="store_true", help="list the tests that need Unity")
    args = parser.parse_args()
    try:
        unity = fetch_unity.fetch()
        build = compile_check.Build(compile_check.committed_editor_config(), unity,
                                    fetch_unity.cache_root() / "build" / compile_check.build_key())
        build.run(os.cpu_count() or 2)
        nunit = unity / "BuiltInPackages" / "com.unity.ext.nunit" / "net40" / "unity-custom" / "nunit.framework.dll"
        engine = unity / "Managed" / "UnityEngine"
        runner = compile_check.build_tool(unity, build.out, HERE / "TestRun" / "TestRun.cs",
                                          (nunit, engine / "UnityEngine.CoreModule.dll"))
    except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
        print(f"ENV ERROR: {error}")
        return 2

    suites = sorted(name for name, assembly in build.active.items()
                    if assembly.project and assembly.is_test and assembly.editor_only)
    broken = [name for name in suites if build.results[name]["status"] != "ok"]
    runnable = [name for name in suites if name not in broken]
    out = build.out / "test-results.json"
    out.unlink(missing_ok=True)
    process = subprocess.run([str(unity / "NetCoreRuntime" / "dotnet"), str(runner), str(out), str(build.out),
                              str(engine), str(unity / "Managed"), str(nunit.parent), "--",
                              *[str(build.out / (name + ".dll")) for name in runnable]],
                             capture_output=True, text=True, timeout=1800)
    if not out.exists():
        print(f"ENV ERROR: the test runner stopped ({process.returncode}): {(process.stdout + process.stderr)[-1500:]}")
        return 2
    results = json.loads(out.read_text())

    counts = Counter((r["assembly"], r["result"]) for r in results)
    for name in suites:
        if name in broken:
            print(f"{name}: NOT RUN (does not compile, see the compile step)")
            continue
        parts = [f"{counts[(name, kind)]} {label}" for kind, label in (
            ("Passed", "passed"), ("Failed", "failed"), ("NeedsUnity", "need Unity"), ("Skipped", "skipped"))
            if counts[(name, kind)]]
        print(f"{name}: {', '.join(parts) or 'no tests'}")
    failed = [r for r in results if r["result"] == "Failed"]
    for result in failed:
        print(f"\nFAILED {result['name']}\n  " + result["message"].strip().replace("\n", "\n  ")[:1500])
    if args.list_unity:
        print("\nneed Unity:")
        for result in results:
            if result["result"] == "NeedsUnity":
                print(f"  {result['name']}: {result['message'].splitlines()[0][:120] if result['message'] else ''}")

    passed = sum(1 for r in results if r["result"] == "Passed")
    unity_only = sum(1 for r in results if r["result"] == "NeedsUnity")
    print(f"\n{passed} passed, {len(failed)} failed, {unity_only} need Unity"
          + ("" if args.list_unity or not unity_only else " (--list-unity names them)"))
    if failed or broken:
        print("TESTS FAILED")
        return 1
    print("TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
