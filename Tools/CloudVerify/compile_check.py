#!/usr/bin/env python3
"""Compile every script assembly of the project the way the Unity Editor does, without Unity.

The assemblies come from the same rules Unity uses (asmdef and asmref files, the predefined `Assembly-CSharp*`
assemblies, define constraints, version defines, plugin import settings) and are compiled in dependency order
with the Editor's own C# compiler against the Editor's own assemblies and packages (`fetch_unity.py`).

Configurations (`--config`, default: all), one per platform of `Tools/Template/Platform`; each takes the scripting
defines committed for its build target and swaps the committed PLATFORM_* define for its own:

    editor-crazygames   the Editor with CrazyGames selected (WebGL)
    editor-yandex       the Editor with Yandex Games selected (WebGL)
    editor-googleplay   the Editor with Google Play selected (Android)
    player-webgl        the WebGL player of the committed web platform (CrazyGames unless Yandex is committed):
                        no UNITY_EDITOR, no Editor or test assemblies; compiled against the Android player's
                        engine assemblies, as the image has no WebGL player
    player-android      the Android player with Google Play selected

What it cannot tell: see `LIMITS` below, printed with every run.

    python3 Tools/CloudVerify/compile_check.py
    python3 Tools/CloudVerify/compile_check.py --config editor --warnings
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import fetch_unity

REPO_ROOT = fetch_unity.REPO_ROOT

LIMITS = [
    "The image has the Android module only: code that needs UnityEditor.WebGL is not checked, and the WebGL "
    "player is compiled against the Android player's engine assemblies.",
    "A clean compile says nothing about behaviour, scene wiring or shaders.",
]

# Project assemblies that need a platform module the image does not have: {(build target, assembly): why}.
# When they fail they are reported as not checked and do not fail the run.
MODULE_NOT_IN_IMAGE = {
    ("WebGL", "CrazyGames.SDK.Editor"): "needs UnityEditor.WebGL.Extensions (WebGL module)",
}

# Unity adds these references to package assemblies that do not name them (they were Editor extensions once).
IMPLICIT_RUNTIME = ["UnityEngine.UI"]
IMPLICIT_EDITOR = ["UnityEditor.UI", "UnityEngine.TestRunner", "UnityEditor.TestRunner"]
TEST_RUNNER = ["UnityEngine.TestRunner", "UnityEditor.TestRunner"]

# Folders Unity never compiles scripts from.
SKIPPED_ASSET_FOLDERS = ("Assets/WebGLTemplates/", "Assets/StreamingAssets/")
FIRSTPASS_FOLDERS = ("Assets/Plugins/", "Assets/Standard Assets/", "Assets/Pro Standard Assets/")

UNITY_OR_NEWER = (
    ["5_3", "5_4", "5_5", "5_6"]
    + [f"{year}_{minor}" for year in (2017, 2018, 2019) for minor in (1, 2, 3, 4)]
    + [f"{year}_{minor}" for year in (2020, 2021, 2022, 2023) for minor in (1, 2, 3)]
    + ["6000_0", "6000_1", "6000_2", "6000_3"]
)

COMMON_DEFINES = """
PLATFORM_ARCH_64 UNITY_64 ENABLE_AR ENABLE_AUDIO ENABLE_CACHING ENABLE_CLOTH ENABLE_EVENT_QUEUE ENABLE_MICROPHONE
ENABLE_MULTIPLE_DISPLAYS ENABLE_PHYSICS ENABLE_TEXTURE_STREAMING ENABLE_VIRTUALTEXTURING ENABLE_LZMA
ENABLE_UNITYEVENTS ENABLE_VR ENABLE_WEBCAM ENABLE_UNITYWEBREQUEST ENABLE_WWW ENABLE_CLOUD_SERVICES
ENABLE_CLOUD_SERVICES_ADS ENABLE_CLOUD_SERVICES_USE_WEBREQUEST ENABLE_CLOUD_SERVICES_CRASH_REPORTING
ENABLE_CLOUD_SERVICES_PURCHASING ENABLE_CLOUD_SERVICES_ANALYTICS ENABLE_CLOUD_SERVICES_BUILD
ENABLE_EDITOR_GAME_SERVICES ENABLE_UNITY_GAME_SERVICES_ANALYTICS_SUPPORT ENABLE_CLOUD_LICENSE
ENABLE_EDITOR_HUB_LICENSE ENABLE_WEBSOCKET_CLIENT ENABLE_GENERATE_NATIVE_PLUGINS_FOR_ASSEMBLIES_API
ENABLE_DIRECTOR_AUDIO ENABLE_DIRECTOR_TEXTURE ENABLE_MANAGED_JOBS ENABLE_MANAGED_TRANSFORM_JOBS
ENABLE_MANAGED_ANIMATION_JOBS ENABLE_MANAGED_AUDIO_JOBS ENABLE_MANAGED_UNITYTLS INCLUDE_DYNAMIC_GI
ENABLE_SCRIPTING_GC_WBARRIERS PLATFORM_SUPPORTS_MONO RENDER_SOFTWARE_CURSOR ENABLE_VIDEO
ENABLE_NAVIGATION_OFFMESHLINK_TO_NAVMESHLINK TEXTCORE_1_0_OR_NEWER EDITOR_ONLY_NAVMESH_BUILDER_DEPRECATED
ENABLE_CUSTOM_RENDER_TEXTURE ENABLE_DIRECTOR ENABLE_LOCALIZATION ENABLE_SPRITES ENABLE_TERRAIN ENABLE_TILEMAP
ENABLE_TIMELINE TEXTCORE_FONT_ENGINE_1_5_OR_NEWER TEXTCORE_TEXT_ENGINE_1_5_OR_NEWER CSHARP_7_OR_LATER
CSHARP_7_3_OR_NEWER NET_STANDARD_2_0 NET_STANDARD NET_STANDARD_2_1 NETSTANDARD NETSTANDARD2_1 ENABLE_PROFILER
ENABLE_BURST_AOT
""".split()

EDITOR_DEFINES = """
UNITY_EDITOR UNITY_EDITOR_64 UNITY_EDITOR_WIN ENABLE_MONO DEBUG TRACE UNITY_ASSERTIONS UNITY_INCLUDE_TESTS
ENABLE_UNITY_COLLECTIONS_CHECKS UNITY_TEAM_LICENSE USE_SEARCH_ENGINE_API USE_SEARCH_TABLE USE_SEARCH_MODULE
USE_PROPERTY_DATABASE USE_QUERY_BUILDER USE_SEARCH_EXTENSION_API SCENE_TEMPLATE_MODULE
""".split()

TARGET_DEFINES = {
    "Android": """
UNITY_ANDROID UNITY_ANDROID_API PLATFORM_ANDROID ENABLE_EGL ENABLE_NETWORK ENABLE_RUNTIME_GI
ENABLE_CRUNCH_TEXTURE_COMPRESSION UNITY_CAN_SHOW_SPLASH_SCREEN UNITY_HAS_GOOGLEVR UNITY_HAS_TANGO
ENABLE_SPATIALTRACKING ENABLE_ETC_COMPRESSION PLATFORM_EXTENDS_VULKAN_DEVICE PLATFORM_HAS_MULTIPLE_SWAPCHAINS
UNITY_ANDROID_SUPPORTS_SHADOWFILES PLATFORM_HAS_ADDITIONAL_API_CHECKS ENABLE_UNITYADS_RUNTIME UNITY_UNITYADS_API
""".split(),
    "WebGL": """
UNITY_WEBGL UNITY_WEBGL_API PLATFORM_WEBGL UNITY_DISABLE_WEB_VERIFICATION ENABLE_NETWORK ENABLE_RUNTIME_GI
ENABLE_CRUNCH_TEXTURE_COMPRESSION UNITY_CAN_SHOW_SPLASH_SCREEN ENABLE_WEBSOCKET_HOST
""".split(),
}


# Content hashes of references, by (path, size, time): one read per file and run.
_CONTENT_STAMPS: dict = {}


@dataclass(frozen=True)
class Config:
    name: str
    target: str            # Unity build target name, as written in asmdef platforms and plugin metas
    editor: bool
    platform_define: str   # PLATFORM_* define of the template (PlatformSetup); replaces the committed one
    describe: str


# Build target -> its group in ProjectSettings' scriptingDefineSymbols.
DEFINE_GROUPS = {"WebGL": "WebGL", "Android": "Android"}


def committed_platform() -> str:
    """The PLATFORM_* define committed on the WebGL and Android targets ("" for none)."""
    for group in ("WebGL", "Android"):
        for symbol in scripting_defines(group):
            if symbol.startswith("PLATFORM_"):
                return symbol
    return ""


def make_configs() -> dict:
    web = "PLATFORM_YANDEX" if committed_platform() == "PLATFORM_YANDEX" else "PLATFORM_CRAZYGAMES"
    configs = [
        Config("editor-crazygames", "WebGL", True, "PLATFORM_CRAZYGAMES", "Editor with CrazyGames selected"),
        Config("editor-yandex", "WebGL", True, "PLATFORM_YANDEX", "Editor with Yandex Games selected"),
        Config("editor-googleplay", "Android", True, "PLATFORM_GOOGLEPLAY", "Editor with Google Play selected"),
        Config("player-webgl", "WebGL", False, web, f"WebGL player with {web} (release)"),
        Config("player-android", "Android", False, "PLATFORM_GOOGLEPLAY", "Android player with Google Play (release)"),
    ]
    committed = committed_platform()
    return {c.name: Config(c.name, c.target, c.editor, c.platform_define,
                           c.describe + (", as committed" if c.editor and c.platform_define == committed else ""))
            for c in configs}


def committed_editor_config() -> Config:
    """The Editor configuration of the committed platform: the one the tests and the Editor itself use."""
    configs = make_configs()
    committed = committed_platform()
    return next((c for c in configs.values() if c.editor and c.platform_define == committed),
                configs["editor-crazygames"])


@dataclass
class Assembly:
    name: str
    root: Path                       # folder of the asmdef (or Assets for a predefined assembly)
    project: bool                    # sources live in the repository
    package: str = ""
    references: list = field(default_factory=list)
    include_platforms: list = field(default_factory=list)
    exclude_platforms: list = field(default_factory=list)
    allow_unsafe: bool = False
    override_references: bool = False
    precompiled_references: list = field(default_factory=list)
    auto_referenced: bool = True
    define_constraints: list = field(default_factory=list)
    version_defines: list = field(default_factory=list)
    no_engine_references: bool = False
    test_assemblies: bool = False    # optionalUnityReferences: TestAssemblies (the old way to name a test assembly)
    predefined: str = ""             # "", "runtime" or "editor"
    sources: list = field(default_factory=list)
    rsp: Path | None = None

    @property
    def editor_only(self) -> bool:
        return self.predefined == "editor" or (self.include_platforms == ["Editor"])

    @property
    def is_test(self) -> bool:
        return self.test_assemblies or "UNITY_INCLUDE_TESTS" in self.define_constraints


@dataclass
class Plugin:
    path: Path
    explicit: bool
    platforms: dict
    excludes: set
    define_constraints: list
    in_editor_folder: bool

    def compatible(self, config: Config) -> bool:
        any_enabled = self.platforms.get("Any")
        if not self.platforms:
            any_enabled = not self.in_editor_folder
            editor_enabled = True
        else:
            editor_enabled = self.platforms.get("Editor", False)
        if config.editor:
            return bool(any_enabled and "Editor" not in self.excludes) or (not any_enabled and editor_enabled)
        if any_enabled:
            return config.target not in self.excludes
        return bool(self.platforms.get(config.target, False))


# ---------------------------------------------------------------------------------------------------------------
# Versions and defines

def parse_version(text: str) -> tuple:
    """Semver and Unity versions ("6000.3.21f1") as comparable tuples; a prerelease sorts before its release."""
    match = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?(.*)$", text.strip())
    if not match:
        return (0, 0, 0, 1, ())
    numbers = tuple(int(part or 0) for part in match.groups()[:3])
    rest = match.group(4)
    unity = re.match(r"^([abfp])(\d+)", rest)
    if unity:
        return numbers + (1, ("abfp".index(unity.group(1)), int(unity.group(2))))
    if rest.startswith("-"):
        parts = tuple((0, int(p)) if p.isdigit() else (1, p) for p in re.split(r"[.\-]", rest[1:]) if p)
        return numbers + (0, parts)
    return numbers + (1, ())


def version_matches(expression: str, version: str) -> bool:
    expression = expression.strip()
    if not expression:
        return True
    have = parse_version(version)
    interval = re.match(r"^([\[(])\s*([^,]*)\s*(?:,\s*([^\])]*)\s*)?([\])])$", expression)
    if not interval:
        return have >= parse_version(expression)
    low, high = interval.group(2), interval.group(3)
    if high is None:                       # "[1.2.3]" is an exact version
        return have == parse_version(low)
    if low and (have < parse_version(low) or (interval.group(1) == "(" and have == parse_version(low))):
        return False
    if high and (have > parse_version(high) or (interval.group(4) == ")" and have == parse_version(high))):
        return False
    return True


def constraint_holds(constraint: str, defines: set) -> bool:
    """One entry of defineConstraints: `A`, `!A` or alternatives joined with `||`."""
    for option in constraint.split("||"):
        option = option.strip()
        if option.startswith("!"):
            if option[1:].strip() not in defines:
                return True
        elif option in defines:
            return True
    return False


def project_setting(name: str) -> str:
    text = (REPO_ROOT / "ProjectSettings" / "ProjectSettings.asset").read_text()
    match = re.search(rf"^\s*{name}:\s*(.*)$", text, re.M)
    return match.group(1).strip() if match else ""


def scripting_defines(target: str) -> list:
    text = (REPO_ROOT / "ProjectSettings" / "ProjectSettings.asset").read_text()
    block = re.search(r"^  scriptingDefineSymbols:\n((?:    .*\n)*)", text, re.M)
    if not block:
        return []
    match = re.search(rf"^    {target}:\s*(.*)$", block.group(1), re.M)
    return [d for d in (match.group(1).split(";") if match else []) if d]


def global_defines(config: Config, unity: str) -> set:
    numbers = re.match(r"(\d+)\.(\d+)\.(\d+)", unity).groups()
    defines = {f"UNITY_{numbers[0]}", f"UNITY_{numbers[0]}_{numbers[1]}", f"UNITY_{'_'.join(numbers)}"}
    defines |= {f"UNITY_{version}_OR_NEWER" for version in UNITY_OR_NEWER}
    defines |= set(COMMON_DEFINES) | set(TARGET_DEFINES[config.target])
    if config.editor:
        defines |= set(EDITOR_DEFINES)
    else:
        defines |= {"ENABLE_IL2CPP", "UNITY_AOT"} if config.target == "Android" else {"ENABLE_IL2CPP"}
    handler = project_setting("activeInputHandler")
    if handler in ("1", "2"):
        defines.add("ENABLE_INPUT_SYSTEM")
    if handler in ("0", "2"):
        defines.add("ENABLE_LEGACY_INPUT_MANAGER")
    # The committed symbols belong to the selected platform; another platform keeps them and swaps its own in.
    symbols = scripting_defines(DEFINE_GROUPS[config.target])
    if config.platform_define:
        symbols = [s for s in symbols if not s.startswith("PLATFORM_")] + [config.platform_define]
    return defines | set(symbols)


# ---------------------------------------------------------------------------------------------------------------
# Discovery

def is_hidden(part: str) -> bool:
    return part.startswith(".") or part.endswith("~") or part.lower() == "cvs"


def walk_scripts(root: Path):
    """Yield (folder, [script names], [asmdef names], [asmref names]) the way Unity sees the folder tree."""
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not is_hidden(d))
        yield (Path(folder),
               sorted(f for f in files if f.endswith(".cs") and not is_hidden(f)),
               [f for f in files if f.endswith(".asmdef")],
               [f for f in files if f.endswith(".asmref")])


def meta_guid(path: Path) -> str:
    meta = Path(str(path) + ".meta")
    if not meta.exists():
        return ""
    match = re.search(r"^guid:\s*([0-9a-f]{32})", meta.read_text(errors="replace"), re.M)
    return match.group(1) if match else ""


def package_roots(unity: Path) -> dict:
    """{package name: (folder, version)} for every package that was fetched."""
    info = json.loads((unity / "fetch.json").read_text())
    roots = {}
    for name, entry in info["packages"].items():
        if not entry["found"]:
            continue
        folder = Path(entry["path"]) if entry.get("path") else (
            unity / ("BuiltInPackages" if entry["source"] == "builtin" else "packages") / name)
        nested = [p for p in folder.rglob("package.json") if not any(is_hidden(x) for x in p.parts)]
        if not (folder / "package.json").exists() and nested:
            folder = min(nested, key=lambda p: len(p.parts)).parent
        roots[name] = (folder, entry["found"])
    return roots


def discover(unity: Path):
    """All assemblies (asmdef and predefined) and all precompiled plugins of the project and its packages."""
    assemblies: dict[str, Assembly] = {}
    by_guid: dict[str, str] = {}
    asmrefs: list[tuple[Path, str]] = []
    owner_dirs: dict[Path, str] = {}
    script_dirs: list[tuple[Path, list, bool, str]] = []
    plugins: list[Plugin] = []

    roots = [(REPO_ROOT / "Assets", True, "")]
    roots += [(folder, False, name) for name, (folder, _) in sorted(package_roots(unity).items())]
    for root, project, package in roots:
        for folder, scripts, asmdefs, refs in walk_scripts(root):
            for file in asmdefs:
                data = json.loads((folder / file).read_text(encoding="utf-8-sig"))
                assembly = Assembly(
                    name=data["name"], root=folder, project=project, package=package,
                    references=data.get("references") or [],
                    include_platforms=data.get("includePlatforms") or [],
                    exclude_platforms=data.get("excludePlatforms") or [],
                    allow_unsafe=bool(data.get("allowUnsafeCode")),
                    override_references=bool(data.get("overrideReferences")),
                    precompiled_references=data.get("precompiledReferences") or [],
                    auto_referenced=data.get("autoReferenced", True),
                    define_constraints=data.get("defineConstraints") or [],
                    version_defines=data.get("versionDefines") or [],
                    no_engine_references=bool(data.get("noEngineReferences")),
                    test_assemblies="TestAssemblies" in (data.get("optionalUnityReferences") or []))
                assemblies[assembly.name] = assembly
                by_guid[meta_guid(folder / file)] = assembly.name
                owner_dirs[folder] = assembly.name
                if (folder / "csc.rsp").exists():
                    assembly.rsp = folder / "csc.rsp"
            for file in refs:
                data = json.loads((folder / file).read_text(encoding="utf-8-sig"))
                asmrefs.append((folder, data.get("reference", "")))
            if scripts:
                script_dirs.append((folder, scripts, project, package))
            for file in sorted(os.listdir(folder)):
                if file.endswith(".dll") and is_managed(folder / file):
                    plugins.append(read_plugin(folder / file))

    def resolve(reference: str) -> str:
        return by_guid.get(reference[5:], "") if reference.startswith("GUID:") else reference

    for folder, reference in asmrefs:
        if folder not in owner_dirs and resolve(reference) in assemblies:
            owner_dirs[folder] = resolve(reference)
    for assembly in assemblies.values():
        assembly.references = [r for r in (resolve(ref) for ref in assembly.references) if r]

    predefined = {
        "Assembly-CSharp-firstpass": Assembly("Assembly-CSharp-firstpass", REPO_ROOT / "Assets", True,
                                              predefined="runtime"),
        "Assembly-CSharp-Editor-firstpass": Assembly("Assembly-CSharp-Editor-firstpass", REPO_ROOT / "Assets",
                                                     True, predefined="editor"),
        "Assembly-CSharp": Assembly("Assembly-CSharp", REPO_ROOT / "Assets", True, predefined="runtime"),
        "Assembly-CSharp-Editor": Assembly("Assembly-CSharp-Editor", REPO_ROOT / "Assets", True,
                                           predefined="editor"),
    }
    for folder, scripts, project, package in script_dirs:
        owner = None
        current = folder
        while True:
            if current in owner_dirs:
                owner = assemblies[owner_dirs[current]]
                break
            if current.parent == current or current == REPO_ROOT:
                break
            current = current.parent
        if owner is None:
            if not project:
                continue                              # a package script outside every asmdef is not compiled
            rel = folder.relative_to(REPO_ROOT).as_posix() + "/"
            if rel.startswith(SKIPPED_ASSET_FOLDERS):
                continue
            editor = "/editor/" in ("/" + rel.lower())
            first = rel.startswith(FIRSTPASS_FOLDERS)
            owner = predefined[("Assembly-CSharp-Editor" if editor else "Assembly-CSharp")
                               + ("-firstpass" if first else "")]
        owner.sources += [folder / script for script in scripts]
    if (REPO_ROOT / "Assets" / "csc.rsp").exists():
        for assembly in predefined.values():
            assembly.rsp = REPO_ROOT / "Assets" / "csc.rsp"
    for name, assembly in predefined.items():
        if assembly.sources:
            assemblies[name] = assembly
    return assemblies, plugins


def is_managed(path: Path) -> bool:
    """A .NET assembly has a CLI header data directory in its PE header."""
    try:
        with path.open("rb") as handle:
            head = handle.read(4096)
        if head[:2] != b"MZ":
            return False
        pe = struct.unpack_from("<I", head, 0x3C)[0]
        if head[pe:pe + 4] != b"PE\0\0":
            return False
        magic = struct.unpack_from("<H", head, pe + 24)[0]
        directories = pe + 24 + (96 if magic == 0x10B else 112)
        rva, size = struct.unpack_from("<II", head, directories + 14 * 8)
        return rva != 0 and size != 0
    except (OSError, struct.error):
        return False


def read_plugin(path: Path) -> Plugin:
    meta = Path(str(path) + ".meta")
    text = meta.read_text(errors="replace") if meta.exists() else ""
    platforms: dict[str, bool] = {}
    excludes: set[str] = set()
    fallback_any = None
    lines = text.splitlines()
    in_platform_data = False
    for index, line in enumerate(lines):
        if re.match(r"^  platformData:", line):
            in_platform_data = True
            continue
        if in_platform_data and re.match(r"^  \w", line):
            in_platform_data = False
        if not in_platform_data:
            continue
        new_style = re.match(r"^\s*- first:\s*$", line)
        old_style = None if "- first:" in text else re.match(r"^    ([A-Za-z0-9]+):\s*$", line)
        holds_excludes = False
        if new_style and index + 1 < len(lines):
            # `Any: ` is the "any platform" switch; `: Any` only carries the Exclude settings;
            # `Editor: Editor`, `Android: Android`, `Standalone: Win64` name one platform.
            key = re.match(r"^\s*('')?([^:]*):\s*(.*)$", lines[index + 1])
            left, right = (key.group(2).strip(), key.group(3).strip()) if key else ("", "")
            holds_excludes = right == "Any"
            name = "" if holds_excludes else (right or left)
        elif old_style:
            name = old_style.group(1)
            holds_excludes = name == "Any"
        else:
            continue
        indent = len(line) - len(line.lstrip())
        for follow in lines[index + 1:]:
            stripped = follow.strip()
            if stripped and len(follow) - len(follow.lstrip()) <= indent and not stripped.startswith("second:"):
                break
            enabled = re.match(r"^\s*enabled:\s*(\d)", follow)
            if enabled:
                if name and name not in platforms:
                    platforms[name] = enabled.group(1) == "1"
                elif not name and fallback_any is None:
                    fallback_any = enabled.group(1) == "1"
            exclude = re.match(r"^\s*Exclude (\w+):\s*1", follow)
            if exclude and holds_excludes:
                excludes.add(exclude.group(1))
    if "Any" not in platforms and fallback_any is not None:
        platforms["Any"] = fallback_any
    constraints = []
    block = re.search(r"^  defineConstraints:\n((?:  - .*\n)+)", text, re.M)
    if block:
        constraints = [line[4:].strip() for line in block.group(1).splitlines()]
    return Plugin(path=path, explicit=bool(re.search(r"isExplicitlyReferenced:\s*1", text)),
                  platforms=platforms, excludes=excludes, define_constraints=constraints,
                  in_editor_folder="/editor/" in path.as_posix().lower())


# ---------------------------------------------------------------------------------------------------------------
# Compilation

class Build:
    def __init__(self, config: Config, unity: Path, out: Path):
        self.config = config
        self.unity = unity
        self.out = out / config.name
        self.out.mkdir(parents=True, exist_ok=True)
        info = json.loads((unity / "fetch.json").read_text())
        self.unity_version = info["unity"]
        self.packages = {name: entry["found"] for name, entry in info["packages"].items() if entry["found"]}
        self.missing_packages = sorted(name for name, entry in info["packages"].items() if not entry["found"])
        lock = json.loads((REPO_ROOT / "Packages" / "packages-lock.json").read_text())["dependencies"]
        self.resources = {name: entry["version"] for name, entry in lock.items()}
        self.resources.update(self.packages)
        self.resources["Unity"] = self.unity_version
        self.package_dependencies = {name: list(entry.get("dependencies", {})) for name, entry in lock.items()}
        self.defines = global_defines(config, self.unity_version)
        self.assemblies, plugins = discover(unity)
        self.plugins = [p for p in plugins if p.compatible(config)
                        and all(constraint_holds(c, self.defines) for c in p.define_constraints)]
        self.results: dict[str, dict] = {}
        self.engine = sorted((unity / "Managed" / "UnityEngine").glob("UnityEngine*.dll"))
        player_engine = sorted((unity / "AndroidPlayer" / "Managed").glob("UnityEngine*.dll"))
        # A player sees the engine without the Editor's safety checks. The image has the Android player only, whose
        # engine assemblies stand in for the WebGL player's (the same API, plus AndroidJNI).
        if not config.editor and player_engine:
            self.engine = player_engine
        # Editor code sees the Editor extension of every installed module, whatever the active target is.
        self.editor_engine = (sorted((unity / "Managed" / "UnityEngine").glob("UnityEditor*.dll"))
                              + sorted((unity / "AndroidPlayer").glob("Unity*.dll")))
        standard = unity / "NetStandard"
        self.netstandard = ([standard / "ref" / "2.1.0" / "netstandard.dll"]
                            + sorted((standard / "compat" / "2.1.0" / "shims" / "netstandard").glob("*.dll"))
                            + sorted((standard / "compat" / "2.1.0" / "shims" / "netfx").glob("*.dll"))
                            + sorted((standard / "Extensions" / "2.0.0").glob("*.dll")))
        framework = unity / "UnityReferenceAssemblies" / "unity-4.8-api"
        self.framework = sorted(framework.glob("*.dll")) + sorted((framework / "Facades").glob("*.dll"))
        self.generators = sorted((unity / "SourceGenerators").glob("*.dll"))
        self.editor_net48 = project_setting("editorAssembliesCompatibilityLevel") != "2"

    # -- which assemblies take part ---------------------------------------------------------------------------

    def assembly_defines(self, assembly: Assembly) -> set:
        defines = set(self.defines)
        for entry in assembly.version_defines:
            version = self.resources.get(entry.get("name", ""))
            if version is not None and version_matches(entry.get("expression", ""), version):
                defines.add(entry["define"])
        if assembly.editor_only:
            defines.add("UNITY_EDITOR_ONLY_COMPILATION")
            if self.editor_net48:
                defines -= {"NET_STANDARD_2_0", "NET_STANDARD", "NET_STANDARD_2_1", "NETSTANDARD", "NETSTANDARD2_1"}
                defines |= {"NET_4_6", "NET_UNITY_4_8"}
        return defines

    def takes_part(self, assembly: Assembly) -> bool:
        if not assembly.sources:
            return False
        if assembly.predefined:
            return self.config.editor or assembly.predefined == "runtime"
        if self.config.editor:
            compatible = ("Editor" in assembly.include_platforms if assembly.include_platforms
                          else "Editor" not in assembly.exclude_platforms)
        else:
            compatible = (self.config.target in assembly.include_platforms if assembly.include_platforms
                          else self.config.target not in assembly.exclude_platforms)
        if not compatible:
            return False
        if not all(constraint_holds(c, self.assembly_defines(assembly)) for c in assembly.define_constraints):
            return False
        # A package's tests are compiled only for packages named in the manifest's "testables".
        if not assembly.project and (assembly.is_test or self.looks_like_test(assembly)):
            return False
        return True

    @staticmethod
    def looks_like_test(assembly: Assembly) -> bool:
        test_references = {"UnityEngine.TestRunner", "UnityEditor.TestRunner"}
        if assembly.name in test_references or assembly.package == "com.unity.test-framework":
            return False
        return bool(test_references & set(assembly.references)) or "nunit.framework.dll" in (
            assembly.precompiled_references)

    def dependencies(self, assembly: Assembly, active: dict) -> list:
        if assembly.predefined:
            names = [a.name for a in active.values()
                     if not a.predefined and a.auto_referenced and (self.config.editor and
                                                                    assembly.predefined == "editor"
                                                                    or not a.editor_only)]
            order = ["Assembly-CSharp-firstpass", "Assembly-CSharp-Editor-firstpass", "Assembly-CSharp",
                     "Assembly-CSharp-Editor"]
            for other in order[:order.index(assembly.name)]:
                if other in active and (assembly.predefined == "editor" or active[other].predefined == "runtime"):
                    names.append(other)
            return names
        return [name for name in assembly.references if name in active and name != assembly.name]

    def dependency_graph(self, active: dict) -> dict:
        graph = {name: self.dependencies(assembly, active) for name, assembly in active.items()}

        def reaches(start: str, goal: str) -> bool:
            seen, stack = set(), [start]
            while stack:
                current = stack.pop()
                if current == goal:
                    return True
                if current not in seen:
                    seen.add(current)
                    stack += graph.get(current, [])
            return False

        implicit = IMPLICIT_RUNTIME + (IMPLICIT_EDITOR if self.config.editor else [])
        ui = IMPLICIT_RUNTIME + (["UnityEditor.UI"] if self.config.editor else [])
        for name in sorted(active):
            assembly = active[name]
            codegen = name.endswith(".CodeGen")
            wanted = []
            if not assembly.project and not assembly.predefined:
                wanted += implicit
            elif assembly.test_assemblies and self.config.editor:
                wanted += TEST_RUNNER
            # Unity (AutoReferencedPackageAssemblies) adds the UI assemblies to every asmdef.
            if (not assembly.predefined and not assembly.no_engine_references and not codegen
                    and name not in ui + TEST_RUNNER):
                wanted += ui
            # Unity (TestRunnerHelpers) adds the test runner to every Editor-only assembly, or to every assembly when
            # the PlayMode test runner is enabled for players.
            if (self.config.editor and not codegen and name not in TEST_RUNNER and self.implicit_tests(assembly)
                    and not set(TEST_RUNNER) & set(graph[name])):
                wanted += TEST_RUNNER
            for reference in wanted:
                if reference in active and reference not in graph[name] and not reaches(reference, name):
                    graph[name].append(reference)
        return graph

    def implicit_tests(self, assembly: Assembly) -> bool:
        """Whether Unity gives the assembly the test runner and NUnit without its asking."""
        return (self.config.editor and not assembly.name.endswith(".CodeGen")
                and (assembly.editor_only or project_setting("playModeTestRunnerEnabled") == "1"))

    # -- one assembly ------------------------------------------------------------------------------------------

    def plugin_references(self, assembly: Assembly) -> list:
        if assembly.override_references or assembly.test_assemblies:
            wanted = set(assembly.precompiled_references)
            if (assembly.test_assemblies or (not assembly.project and self.config.editor)
                    or self.implicit_tests(assembly)):
                wanted.add("nunit.framework.dll")       # comes with the implicit test runner references
            found: dict[str, Path] = {}
            for plugin in self.plugins:
                if plugin.path.name in wanted:
                    found.setdefault(plugin.path.name, plugin.path)
            return list(found.values())
        found = {}
        for plugin in self.plugins:
            if not plugin.explicit or (plugin.path.name == "nunit.framework.dll" and (
                    (not assembly.project and not assembly.predefined and self.config.editor)
                    or self.implicit_tests(assembly))):
                found.setdefault(plugin.path.name, plugin.path)
        return list(found.values())

    def arguments(self, assembly: Assembly, dependency_outputs: list) -> list:
        editor_assembly = assembly.editor_only
        references = []
        if not assembly.no_engine_references:
            references += self.engine
            if self.config.editor:
                references += self.editor_engine
            if editor_assembly:
                references.append(self.unity / "Managed" / "UnityEditor.Graphs.dll")
        references += self.framework if (editor_assembly and self.editor_net48) else self.netstandard
        references += self.plugin_references(assembly)
        if assembly.name.endswith(".CodeGen"):           # IL post processors are compiled against the pipeline
            references.append(self.unity / "Managed" / "Unity.CompilationPipeline.Common.dll")
        references += dependency_outputs
        args = ["-nologo", "-noconfig", "-nostdlib+", "-target:library", "-langversion:9.0", "-deterministic",
                "-debug-", "-optimize-", "-nowarn:0169,0649,0282,1701,1702", "-warn:4", "-utf8output",
                "-preferreduilang:en-US", f"-out:{self.out / (assembly.name + '.dll')}"]
        if assembly.allow_unsafe or project_setting("allowUnsafeCode") == "1":
            args.append("-unsafe+")
        args += [f"-define:{define}" for define in sorted(self.assembly_defines(assembly))]
        args += [f"-reference:{path}" for path in references]
        args += [f"-analyzer:{path}" for path in self.generators]
        if assembly.rsp:
            args.append(f"@{assembly.rsp}")
        args += [str(path) for path in assembly.sources]
        return args

    def reference_stamp(self, path: str) -> str:
        """What a reference contributes to an assembly's cache key. The Unity files keep their times when CI restores
        them from its cache, so size and time do. Files in the checkout get a new time on every checkout, and build
        outputs on every rebuild even when the deterministic compiler writes the same bytes, so those are hashed."""
        stat = os.stat(path)
        if Path(path).is_relative_to(self.unity):
            return f"{stat.st_size}:{stat.st_mtime_ns}"
        memo = (path, stat.st_size, stat.st_mtime_ns)
        stamp = _CONTENT_STAMPS.get(memo)
        if stamp is None:
            stamp = _CONTENT_STAMPS[memo] = hashlib.sha1(Path(path).read_bytes()).hexdigest()
        return stamp

    def compile(self, assembly: Assembly, dependency_outputs: list) -> dict:
        args = self.arguments(assembly, dependency_outputs)
        digest = hashlib.sha1()
        for arg in args:
            digest.update(arg.encode())
            reference = arg.split(":", 1)[1] if arg.startswith(("-reference:", "-analyzer:")) else ""
            if reference:
                digest.update(self.reference_stamp(reference).encode())
        for source in assembly.sources:
            digest.update(source.read_bytes())
        if assembly.rsp:
            digest.update(assembly.rsp.read_bytes())
        key = digest.hexdigest()
        output = self.out / (assembly.name + ".dll")
        stamp = self.out / (assembly.name + ".json")
        if stamp.exists():
            cached = json.loads(stamp.read_text())
            if cached.get("key") == key and (cached["errors"] or output.exists()):
                return cached
        rsp = self.out / (assembly.name + ".rsp")
        rsp.write_text("\n".join(f'"{arg}"' if " " in arg else arg for arg in args) + "\n")
        output.unlink(missing_ok=True)
        dotnet = self.unity / "NetCoreRuntime" / "dotnet"
        csc = self.unity / "DotNetSdkRoslyn" / "csc.dll"
        process = subprocess.run([str(dotnet), str(csc), f"@{rsp}"], capture_output=True, text=True,
                                 env={**os.environ, "DOTNET_SYSTEM_GLOBALIZATION_INVARIANT": "1",
                                      "DOTNET_CLI_UI_LANGUAGE": "en"})
        errors, warnings = [], []
        for line in (process.stdout + process.stderr).splitlines():
            if re.search(r"\berror [A-Z]+\d+:", line):
                errors.append(relative(line))
            elif re.search(r"\bwarning [A-Z]+\d+:", line):
                warnings.append(relative(line))
        if process.returncode != 0 and not errors:
            errors.append(f"compiler exited with {process.returncode}: {(process.stdout + process.stderr)[-600:]}")
        result = {"key": key, "errors": by_position(errors), "warnings": by_position(warnings)}
        stamp.write_text(json.dumps(result))
        return result

    # -- everything -------------------------------------------------------------------------------------------

    def run(self, jobs: int) -> dict:
        active = {name: a for name, a in self.assemblies.items() if self.takes_part(a)}
        dependencies = self.dependency_graph(active)
        done: dict[str, dict] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
            running: dict = {}
            while len(done) < len(active):
                for name, assembly in active.items():
                    if name in done or name in running.values():
                        continue
                    needs = dependencies[name]
                    if any(n not in done for n in needs):
                        continue
                    broken = [n for n in needs if done[n]["status"] != "ok"]
                    # A predefined assembly only loses the reference; an asmdef that names it cannot compile.
                    hard = [n for n in broken if not assembly.predefined
                            or (active[n].project and not done[n].get("known"))]
                    missing = self.missing_dependencies(assembly)
                    if hard or (missing and not assembly.project):
                        reason = ("needs " + ", ".join(hard)) if hard else (
                            "its package needs " + ", ".join(missing) + ", which could not be fetched")
                        done[name] = {"status": "skipped", "reason": reason, "errors": [], "warnings": []}
                        continue
                    outputs = [self.out / (n + ".dll") for n in needs if done[n]["status"] == "ok"]
                    running[pool.submit(self.compile, assembly, outputs)] = name
                if not running:
                    if len(done) < len(active):
                        for name in active:
                            done.setdefault(name, {"status": "skipped", "reason": "circular reference",
                                                   "errors": [], "warnings": []})
                    break
                finished, _ = concurrent.futures.wait(running, return_when=concurrent.futures.FIRST_COMPLETED)
                for future in finished:
                    name = running.pop(future)
                    result = future.result()
                    result["status"] = "failed" if result["errors"] else "ok"
                    known = MODULE_NOT_IN_IMAGE.get((self.config.target, name))
                    if known and result["errors"]:
                        result = {"status": "skipped", "reason": known, "known": True, "errors": [],
                                  "warnings": []}
                    done[name] = result
        self.results = done
        self.active = active
        return done

    def missing_dependencies(self, assembly: Assembly) -> list:
        if not assembly.package:
            return []
        return [name for name in self.package_dependencies.get(assembly.package, [])
                if name in self.missing_packages]


def by_position(lines: list) -> list:
    """Compiler messages without repeats, ordered by file, line and column."""
    def position(line: str):
        match = re.match(r"^(.*?)\((\d+),(\d+)\)", line)
        return (match.group(1), int(match.group(2)), int(match.group(3))) if match else (line, 0, 0)
    return sorted(set(lines), key=position)


def relative(line: str) -> str:
    prefix = str(REPO_ROOT) + os.sep
    return line.replace(prefix, "")


def report(build: Build, show_warnings: bool) -> tuple[int, int]:
    """Print one configuration. Returns (project errors, project assemblies not checked)."""
    config, results, active = build.config, build.results, build.active
    project = {n: r for n, r in results.items() if active[n].project}
    packages = {n: r for n, r in results.items() if not active[n].project}
    errors = sum(len(r["errors"]) for r in project.values())
    unchecked = [n for n, r in project.items() if r["status"] == "skipped" and not r.get("known")]
    ok = sum(1 for r in project.values() if r["status"] == "ok")
    verdict = "FAILED" if errors else ("INCOMPLETE" if unchecked else "ok")
    print(f"\n[{config.name}] {config.describe}: {verdict}  "
          f"({ok}/{len(project)} project assemblies, {sum(1 for r in packages.values() if r['status'] == 'ok')}"
          f"/{len(packages)} package assemblies)")
    for name in sorted(project):
        result = project[name]
        if result["status"] == "failed":
            print(f"  {name}: {len(result['errors'])} error(s)")
            for line in result["errors"][:60]:
                print(f"    {line}")
            if len(result["errors"]) > 60:
                print(f"    ... {len(result['errors']) - 60} more")
        elif result["status"] == "skipped":
            print(f"  {name}: NOT CHECKED ({result['reason']})")
        elif show_warnings and result["warnings"]:
            print(f"  {name}: {len(result['warnings'])} warning(s)")
            for line in result["warnings"]:
                print(f"    {line}")
    bad_packages = {n: r for n, r in packages.items() if r["status"] != "ok"}
    if bad_packages:
        print("  package assemblies that were not built (project code was compiled without them):")
        for name in sorted(bad_packages):
            result = bad_packages[name]
            detail = result.get("reason") or f"{len(result['errors'])} error(s), first: {result['errors'][0]}"
            print(f"    {name} [{active[name].package}]: {detail[:300]}")
    return errors, len(unchecked)


def build_tool(unity: Path, out: Path, source: Path, extra_references: tuple = ()) -> Path:
    """Compile a small helper program (one .cs file) for the .NET runtime that ships with the Editor."""
    target = out / (source.stem + ".dll")
    if target.exists() and target.stat().st_mtime >= source.stat().st_mtime:
        return target
    framework = sorted((unity / "NetCoreRuntime" / "shared" / "Microsoft.NETCore.App").iterdir())[-1]
    names = ("System.Runtime", "System.Private.CoreLib", "System.Reflection.Metadata", "System.Collections.Immutable",
             "System.Collections", "System.Console", "System.IO", "System.Text.Json", "System.Linq", "System.Memory",
             "System.Runtime.Loader", "System.Threading", "netstandard", "mscorlib")
    references = [f"-r:{framework / (name + '.dll')}" for name in names if (framework / (name + ".dll")).exists()]
    references += [f"-r:{path}" for path in extra_references]
    process = subprocess.run([str(unity / "NetCoreRuntime" / "dotnet"), str(unity / "DotNetSdkRoslyn" / "csc.dll"),
                              "-nologo", "-noconfig", "-nostdlib", "-langversion:9", "-nowarn:1701,1702",
                              "-target:exe", f"-out:{target}", *references, str(source)],
                             capture_output=True, text=True)
    if process.returncode != 0:
        raise RuntimeError(f"could not build {source.name}: {process.stdout[-1500:]}")
    (out / (source.stem + ".runtimeconfig.json")).write_text(json.dumps({"runtimeOptions": {
        "tfm": "net6.0", "framework": {"name": "Microsoft.NETCore.App", "version": framework.name}}}))
    return target


def build_key() -> str:
    """Build outputs are kept per checkout."""
    return hashlib.sha1(str(REPO_ROOT).encode()).hexdigest()[:10]


def run(configs: list, jobs: int, show_warnings: bool) -> int:
    unity = fetch_unity.fetch()
    info = json.loads((unity / "fetch.json").read_text())
    print(f"Compile check against Unity {info['unity']} ({info['image']})")
    differing = {n: e for n, e in info["packages"].items() if e["found"] != e["wanted"]}
    for name, entry in sorted(differing.items()):
        found = f"checked against {entry['found']}" if entry["found"] else "NOT AVAILABLE"
        print(f"  package {name} {entry['wanted']}: {found}")
    out = fetch_unity.cache_root() / "build" / build_key()
    configs_by_name = make_configs()
    total_errors = total_unchecked = 0
    for name in configs:
        build = Build(configs_by_name[name], unity, out)
        build.run(jobs)
        errors, unchecked = report(build, show_warnings)
        total_errors += errors
        total_unchecked += unchecked
    print()
    for limit in LIMITS:
        print(f"note: {limit}")
    if total_errors:
        print(f"COMPILE FAILED: {total_errors} error(s)")
        return 1
    if total_unchecked:
        print(f"COMPILE INCOMPLETE: {total_unchecked} project assembly(ies) could not be checked")
        return 2
    print("COMPILE PASSED")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", action="append", choices=sorted(make_configs()),
                        help="configuration to compile (repeatable; default: all)")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 2)
    parser.add_argument("--warnings", action="store_true", help="list compiler warnings of project assemblies")
    args = parser.parse_args()
    try:
        return run(args.config or list(make_configs()), args.jobs, args.warnings)
    except (RuntimeError, OSError) as error:
        print(f"ENV ERROR: {error}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
