---
name: unity-verify
description: Checks that C# compiles and EditMode tests pass - Unity MCP when the Editor is open, scripts/verify.ps1 when it is closed, the PR's Cloud verify check (Tools/CloudVerify) in a cloud session without Unity - and says where tests and test harnesses go. Use after changing .cs, .asmdef, packages or a hand-edited asset, and for compile errors or tests.
---

# Unity verify (batch-mode compile and EditMode tests)

Prove a C# change compiles before saying it is finished. Pick the path by Editor state:

- **Editor open + Unity MCP connected** (`mcp__unity-mcp__*` tools available) → MCP path below.
  The batch script cannot run while the Editor has the project open (it exits 2).
- **Editor closed** → batch script (`scripts/verify.ps1`).

Never report "done" with a failing or skipped verify.

## No Unity in this environment (cloud sessions)

Without a Unity Editor or PowerShell (a Linux or cloud session: no `mcp__unity-mcp__*` tools, no
`powershell`), don't try to run `verify.ps1`. The verify is the `Cloud verify` check of the pull request
(`.github/workflows/cloud-verify.yml`, about a minute with warm caches), which runs `Tools/CloudVerify`:

- Push and open the PR early, then keep working while the check runs; don't run the whole check yourself first.
  Locally run only the step you are fixing after the check failed (the first local run downloads about 8 GB):

  ```
  python3 Tools/CloudVerify/verify.py            # every step, one PASSED / FAILED / COULD NOT RUN line each
  python3 Tools/CloudVerify/verify.py compile    # only the named steps (--list shows them)
  python3 Tools/CloudVerify/compile_check.py --config editor-googleplay   # one configuration
  ```
- A project that commits straight to `main` gets the same check on the push: read its result on the commit.
- `compile` builds every script assembly by Unity's own rules (asmdef and asmref files, the predefined
  `Assembly-CSharp*`, define constraints, version defines, plugin import settings) with the Editor's C# compiler
  against the Editor's assemblies and the packages' real sources, once per platform of `Tools/Template/Platform`:
  the Editor with CrazyGames, Yandex Games and Google Play selected, and the WebGL and Android players (no
  `UNITY_EDITOR`, no Editor or test assemblies). Errors are `file(line,col): error CSxxxx` lines, as in the Console.
- `tests` runs the EditMode test assemblies with Unity's NUnit on the Editor's .NET runtime. There is no engine:
  a test that reaches native code (JsonUtility, GameObject, LogAssert, the profiler) is reported as "needs Unity"
  and is not a pass; `--list-unity` names them. A test that logs an error fails, as in Unity.
- Report a pass as "compiles in the cloud check" and name what it printed as not covered, the tests that need
  Unity among them. Until it passes, or when a step printed `COULD NOT RUN` or `NOT CHECKED`, the change is
  **compile NOT VERIFIED**; never say it compiles. It proves no Play Mode behaviour.
- What it cannot see is printed with every run: a package the Editor bundles in another version is checked in that
  version, a package that could not be fetched leaves its own assemblies unbuilt (cloud sessions reach the Go module
  proxy but not most package registries; GitHub's runners reach them all), and code that needs `UnityEditor.WebGL`
  is not checked (the Docker image it reads has the Android module only).
- A new Unity version needs its line in `EDITOR_LAYERS` (`fetch_unity.py`), which the fetch prints. A package must
  be in `Packages/packages-lock.json`: commit the lock file Unity writes after a package change.

## MCP path (Editor open)

1. `mcp__unity-mcp__Unity_RunCommand` with `AssetDatabase.Refresh();` so the Editor imports the
   changed files (it may not auto-refresh while unfocused).
2. The refresh triggers a recompile and domain reload; during it MCP calls fail with
   "Unity not detected". That is expected: retry the next call rather than treating it as an error.
3. Read state with another `Unity_RunCommand` logging `EditorApplication.isCompiling` and
   `EditorUtility.scriptCompilationFailed`. If still compiling, retry.
4. `mcp__unity-mcp__Unity_GetConsoleLogs` with `logTypes: "Error"` lists
   `file(line,col): error CSxxxx: msg`. Fix, then repeat from step 1 until
   `scriptCompilationFailed=False` and no errors.

`Unity_RunCommand` still executes while the project has compile errors (it compiles its own
script separately), so this loop works on a broken project.

EditMode tests with the Editor open: run them through `TestRunnerApi` from `Unity_RunCommand`, with
a callback class next to `CommandScript` that logs the summary (the MCP rejects `System.IO` and
reflection, so log instead of writing a file):

```csharp
internal class TestResultLogger : ICallbacks   // UnityEditor.TestTools.TestRunner.Api
{
    public void RunFinished(ITestResultAdaptor r) =>
        Debug.Log($"EDITMODE_RESULTS PASS={r.PassCount} FAIL={r.FailCount} SKIP={r.SkipCount}");
    // also log FullName + Message of each failed leaf; RunStarted/TestStarted/TestFinished empty
}
// in Execute: var api = ScriptableObject.CreateInstance<TestRunnerApi>(); api.RegisterCallbacks(new TestResultLogger());
// api.Execute(new ExecutionSettings(new Filter { testMode = TestMode.EditMode,
//     assemblyNames = new[] { "_Core.Tests.Editor" /* + the game's own test assemblies */ } }) { runSynchronously = true });
```

The call reports "executed partially" because tests log expected errors; that is not a failure.
Read the result with `grep EDITMODE_RESULTS "%LOCALAPPDATA%/Unity/Editor/Editor.log"` (the last
match). A test that sets `Time.timeScale` can make Unity rewrite `ProjectSettings/TimeManager.asset`
in a newer format; restore it with `git checkout` if it shows up in the diff.

## Batch path (Editor closed)

Run from the project root (the folder containing `ProjectSettings/`):

```
powershell -ExecutionPolicy Bypass -File .claude/skills/unity-verify/scripts/verify.ps1
powershell -ExecutionPolicy Bypass -File .claude/skills/unity-verify/scripts/verify.ps1 -Tests
```

- Default: compile-only (`-batchmode -nographics -quit`).
- `-Tests`: compile and run EditMode tests (`-runTests -testPlatform EditMode`): every EditMode
  test assembly in the project plus package tests the runner picks up (e.g. an Addressables stub).
  Failed tests are listed as `FAILED <full name>: <message>`.
- `-DryRun`: only resolve paths and run the environment checks (fast; use it to check whether the
  Editor is open before a long run).
- `-TimeoutSeconds <n>` (default 1800), `-UnityPath <exe>` or env `UNITY_EDITOR_PATH` to override
  the Editor resolved from `ProjectSettings/ProjectVersion.txt`.

Duration: a warm `Library/` usually takes a few minutes (Unity starts, imports changes, compiles).
If `Library/` is missing or stale, the first run imports every asset and can take much longer.
Because the Bash/PowerShell tool timeout is 10 minutes, run it with `run_in_background: true`
(or a 600000 ms timeout) and wait for the completion notification instead of polling.

## Exit codes and output

| Exit | Meaning | What to do |
|---|---|---|
| 0 | `VERIFY PASSED` / `TESTS PASSED` | Report success (and what was not verified, below) |
| 1 | `COMPILE FAILED` (list of `file(line,col): error CSxxxx: msg`) or failed tests | Fix and rerun |
| 2 | `ENV ERROR: ...` (Editor open, Unity not installed, license, timeout) | Tell the user; do not "fix" code |

Output is kept short on purpose. The full Unity log path is printed (`%TEMP%\unity-verify\`);
open it only when the summary is not enough (e.g. exit 2 with an unknown cause, or
"compiler errors but no CS line parsed").

Unity allows one Editor per project: with the project open the script exits 2 ("project is open
in the Unity Editor"). Never kill Unity yourself; use the MCP path or ask the user to save and close it.

## Where tests go

- EditMode tests cover `_Core` logic: `Assets/_Core/Tests/Editor` (assembly `_Core.Tests.Editor`). A game that tests its own logic adds an EditMode assembly under `_Project` and to the MCP filter above. Internal seams for `_Core` tests: `SaveManager.Init(storage, config)`, `Singleton<T>.SetInstanceForTests`, `PlatformFactory.Unregister`, `EventBus.SubscriberCount<T>`, `Shutdown()` on `PauseManager` and `GameplayStateManager`, and the `AdPolicyService` constructor that takes a clock, with `CheckTimeout()`.
- Test-only MonoBehaviours go in `Assets/_Core/Tests/Runtime` (`_Core.Tests.Runtime`): Unity can't attach components from an Editor-only assembly.
- Gameplay, UI and SDK behaviour are checked by hand: keyboard- or ContextMenu-driven harnesses in `Assets/_Project/Testing/` (or `Assets/_Platforms/<Name>/Testing/` when they use SDK types), placed in test scenes under `Assets/_Project/Scenes/Test/`. Test scenes have a `BootstrapGuard` and stay out of Build Settings (`BuildValidator` blocks them).

## What this does not verify

A clean compile says nothing about runtime behaviour. Always tell the user which of these they
still need to check in Play Mode (starting from `00_Bootstrap`):

- Play Mode behaviour, null references at runtime, async/bootstrap ordering.
- Scene and prefab wiring: missing serialized references, "missing script" components,
  config asset entries (UIConfig prefabs, SceneConfig, AudioConfig, PoolConfig), unassigned `SoundData` fields.
- WebGL and portal-only behaviour (ads, SDK, saves); see the `webgl-performance` skill.
- Code under `#if UNITY_WEBGL && !UNITY_EDITOR` or other platform defines is compiled for the
  Editor's active build target only; other targets are not checked. A bridge in `Assets/_Platforms/<Name>`
  compiles only while that platform is selected (`Tools/Template/Platform`).
