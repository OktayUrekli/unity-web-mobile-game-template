// Runs the NUnit tests of assemblies compile_check.py built, on the .NET runtime that ships with the Unity Editor,
// with Unity's own NUnit build. There is no Unity engine behind UnityEngine.dll here: a test that reaches native
// engine code fails with an "ECall" or "internal call" error and is reported as needing Unity, not as a failure.
// Debug.Log* goes to a managed log handler. As in Unity's runner, a test that logs an error or an exception fails;
// tests that expect a log (LogAssert) need Unity's log scope and are reported as needing Unity.
//
//   dotnet TestRun.dll out.json <folder with every referenced dll> [more folders...] -- test1.dll [test2.dll ...]
//
// Output: [ { "name": "...", "assembly": "...", "result": "Passed|Failed|Skipped|NeedsUnity", "message": "..." } ]

using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.Loader;
using System.Text.Json;
using NUnit.Framework.Api;
using NUnit.Framework.Interfaces;
using NUnit.Framework.Internal;

internal static class TestRun
{
    private static readonly List<Dictionary<string, string>> Results = new List<Dictionary<string, string>>();

    private static int Main(string[] args)
    {
        int split = Array.IndexOf(args, "--");
        if (args.Length < 4 || split < 2)
        {
            Console.Error.WriteLine("usage: TestRun out.json folder [folder...] -- tests.dll [...]");
            return 2;
        }
        string[] folders = args.Skip(1).Take(split - 1).ToArray();
        AssemblyLoadContext.Default.Resolving += (context, name) =>
        {
            foreach (string folder in folders)
            {
                string candidate = Path.Combine(folder, name.Name + ".dll");
                if (File.Exists(candidate))
                    return context.LoadFromAssemblyPath(candidate);
            }
            return null;
        };

        InstallLogHandler();
        WatchEngineCalls();
        foreach (string path in args.Skip(split + 1))
            RunAssembly(Path.GetFullPath(path));

        File.WriteAllText(args[0], JsonSerializer.Serialize(Results));
        return 0;
    }

    private static void RunAssembly(string path)
    {
        string assemblyName = Path.GetFileNameWithoutExtension(path);
        try
        {
            Assembly assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(path);
            var runner = new NUnitTestAssemblyRunner(new DefaultTestAssemblyBuilder());
            runner.Load(assembly, new Dictionary<string, object>());
            runner.Run(new Listener(assemblyName), TestFilter.Empty);
        }
        catch (Exception error)
        {
            Results.Add(new Dictionary<string, string>
            {
                ["name"] = assemblyName, ["assembly"] = assemblyName, ["result"] = "Failed",
                ["message"] = "could not load or run: " + error,
            });
        }
    }

    internal static readonly List<string> Logged = new List<string>();

    // In its own method so UnityEngine.CoreModule is resolved after the Resolving handler is in place.
    private static void InstallLogHandler()
    {
        UnityEngine.Debug.unityLogger.logHandler = new LogHandler();
    }

    private sealed class LogHandler : UnityEngine.ILogHandler
    {
        public void LogFormat(UnityEngine.LogType logType, UnityEngine.Object context, string format, params object[] args)
        {
            if (logType == UnityEngine.LogType.Error || logType == UnityEngine.LogType.Exception
                                                     || logType == UnityEngine.LogType.Assert)
                Logged.Add(logType + ": " + (args == null || args.Length == 0 ? format : string.Format(format, args)));
        }

        public void LogException(Exception exception, UnityEngine.Object context)
        {
            Logged.Add("Exception: " + exception);
        }
    }

    private static bool NeedsEngine(string text)
    {
        return text.Contains("ECall") || text.Contains("No log scope is available") || text.Contains("InternalCall") || text.Contains("internal call")
               || text.Contains("SecurityException") && text.Contains("UnityEngine")
               || text.Contains("UnityEngine.Bindings") || text.Contains("is not supported on this platform")
               && text.Contains("UnityEngine");
    }

    private sealed class LaterFrames : System.Threading.SynchronizationContext
    {
        public override void Post(System.Threading.SendOrPostCallback callback, object state)
        {
            // Unity's Mono runs every continuation of a task that completes on this context inline; .NET Core inlines
            // only the last one and posts the others, which would then never run here (a later frame never comes).
            if (Current == this && new System.Diagnostics.StackTrace().ToString()
                    .Contains("SynchronizationContextAwaitTaskContinuation"))
                callback(state);
        }
    }

    // An engine call the code under test caught (it returns null or a default instead) can make the test fail for a
    // reason that is not in its message; such a failure needs Unity too.
    private static string _engineCall;

    private static void WatchEngineCalls()
    {
        AppDomain.CurrentDomain.FirstChanceException += (sender, args) =>
        {
            string text = args.Exception.GetType().FullName + ": " + args.Exception.Message;
            if (_engineCall == null && NeedsEngine(text))
                _engineCall = text;
        };
    }

    private sealed class Listener : ITestListener
    {
        private readonly string _assembly;

        public Listener(string assembly) => _assembly = assembly;

        public void TestStarted(ITest test)
        {
            if (!test.IsSuite)
            {
                Logged.Clear();
                _engineCall = null;
                // Unity runs EditMode tests on its main thread, whose context runs posted continuations on a later
                // frame, never during a synchronous test. Without one, `await Task.Yield()` would resume on the thread
                // pool and race the test.
                System.Threading.SynchronizationContext.SetSynchronizationContext(new LaterFrames());
            }
        }

        public void TestOutput(TestOutput output) { }

        public void TestFinished(ITestResult result)
        {
            if (result.Test.IsSuite)
            {
                // A fixture whose setup failed reports it once; its tests carry the same message.
                return;
            }
            string message = (result.Message ?? "") + (result.StackTrace != null ? "\n" + result.StackTrace : "");
            string status = result.ResultState.Status.ToString();
            string logs = string.Join("\n", Logged);
            if (result.ResultState.Status == TestStatus.Passed && Logged.Count > 0)
            {
                status = NeedsEngine(logs) ? "NeedsUnity" : "Failed";
                message = "logged during the test:\n" + logs;
            }
            else if (result.ResultState.Status == TestStatus.Failed && NeedsEngine(message + logs))
                status = "NeedsUnity";
            else if (result.ResultState.Status == TestStatus.Failed && _engineCall != null)
            {
                status = "NeedsUnity";
                message = "an engine call failed during the test (" + _engineCall + "), then:\n" + message;
            }
            else if (result.ResultState.Status == TestStatus.Inconclusive)
                status = "Skipped";
            Results.Add(new Dictionary<string, string>
            {
                ["name"] = result.Test.FullName, ["assembly"] = _assembly, ["result"] = status,
                ["message"] = message.Length > 1500 ? message.Substring(0, 1500) : message,
            });
        }
    }
}
