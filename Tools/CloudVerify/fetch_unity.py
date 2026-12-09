#!/usr/bin/env python3
"""Fetch what a compile check needs from the Unity Editor of this project, without installing Unity.

The Editor's managed assemblies, its C# compiler, the built-in packages and the registry packages it bundles as
tarballs are taken out of the public `unityci/editor` Docker image (one layer, read through the registry API, no
Docker daemon). A registry package the Editor does not bundle comes from `EXTRA_SOURCES` or its registry, a git
package from the Go module proxy or GitHub, and an embedded or local package is read where it is.

Everything lands in a cache folder outside the repository (`CLOUDVERIFY_CACHE`, default `~/.cache/cloudverify`):

    <cache>/unity-<version>/
        Managed/ NetStandard/ UnityReferenceAssemblies/ DotNetSdkRoslyn/ NetCoreRuntime/ SourceGenerators/
        AndroidPlayer/                 the Android module's Editor extension and player engine assemblies
        BuiltInPackages/<name>/        packages built into the Editor
        packages/<name>/               registry and git packages of Packages/packages-lock.json
                                       (embedded and local packages stay in the repository)
        fetch.json                     what was found, where, and in which version

Only code and `.meta` files are kept (about 0.7 GB); the 8 GB layer is deleted after extraction unless
`--keep-layer`, so the first run needs about 10 GB of free disk and a few minutes.

    python3 Tools/CloudVerify/fetch_unity.py            # fetch once, then a no-op
    python3 Tools/CloudVerify/fetch_unity.py --force    # fetch again
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.parse
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
IMAGE = "unityci/editor"
IMAGE_TAG = "ubuntu-{version}-android-3"      # the Editor with the Android module
EDITOR_DATA = "opt/unity/Editor/Data/"

# The Editor layer of the image, pinned per Unity version. Docker Hub limits anonymous manifest requests per
# address and hour (the address is shared by every cloud session), but not blob downloads: with a pin the fetch
# asks for no manifest. A version without a pin is looked up, and its line printed to add here.
EDITOR_LAYERS = {
    "6000.3.21f1": {"digest": "sha256:662d7e3b589e147a278f666ebcae7d72a5929303080849dace9c54df675ccac8",
                    "size": 8357433049},
}

# Kept from the Editor layer: (path under Data/, folder in the cache, which files).
EDITOR_PARTS = [
    ("Managed/", "Managed", "dll"),
    ("NetStandard/", "NetStandard", "dll"),
    ("UnityReferenceAssemblies/", "UnityReferenceAssemblies", "dll"),
    ("DotNetSdkRoslyn/", "DotNetSdkRoslyn", "all"),
    ("NetCoreRuntime/", "NetCoreRuntime", "all"),
    ("Tools/BuildPipeline/Unity.SourceGenerators/", "SourceGenerators", "dll"),
    ("PlaybackEngines/AndroidPlayer/Variations/il2cpp/Managed/", "AndroidPlayer/Managed", "dll"),
    ("PlaybackEngines/AndroidPlayer/", "AndroidPlayer", "top-dll"),
]
BUILTIN_PREFIX = "Resources/PackageManager/BuiltInPackages/"
TARBALL_PREFIX = "Resources/PackageManager/Editor/"

# File types the checks read. Every `.meta` is kept too: the asset check resolves GUIDs through them.
CODE_SUFFIXES = (".cs", ".asmdef", ".asmref", ".dll", ".rsp", ".meta")

# Registry packages the Editor does not bundle, tried before their registry. `go` is a public GitHub repository
# read through the Go module proxy (a host cloud sessions reach, unlike most package registries; it serves a zip of
# a tagged commit); `subdir` is where the package sits in that zip. Git packages need no line: their URL and commit
# are in the lock file.
EXTRA_SOURCES = {
    "com.google.ads.mobile": {
        "go": "github.com/googleads/googleads-mobile-unity",
        "tag": "v{version}",
        "subdir": "packages/com.google.ads.mobile",
    },
}
GIT_URL = re.compile(r"^(?:git\+)?https://github\.com/(?P<owner>[^/]+)/(?P<repo>[^/?#]+?)(?:\.git)?/?"
                     r"(?:\?path=(?P<path>[^#]*))?(?:#(?P<rev>.*))?$")


def cache_root() -> Path:
    return Path(os.environ.get("CLOUDVERIFY_CACHE", Path.home() / ".cache" / "cloudverify"))


def unity_version() -> str:
    text = (REPO_ROOT / "ProjectSettings" / "ProjectVersion.txt").read_text()
    return re.search(r"m_EditorVersion:\s*(\S+)", text).group(1)


def unity_dir(version: str | None = None) -> Path:
    return cache_root() / f"unity-{version or unity_version()}"


def curl(url: str, *extra: str, output: Path | None = None) -> bytes:
    """curl honours the session's proxy and CA settings, which urllib does not everywhere."""
    cmd = ["curl", "-fsSL", "--retry", "5", "--retry-delay", "3", *extra, url]
    if output is not None:
        cmd += ["-o", str(output)]
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(f"curl failed for {url}: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def keep_code(name: str) -> bool:
    return name.endswith(CODE_SUFFIXES) or name.endswith("package.json")


# ---------------------------------------------------------------------------------------------------------------
# Docker registry

def registry_token() -> str:
    url = f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{IMAGE}:pull"
    return json.loads(curl(url))["token"]


def registry_json(token: str, reference: str) -> dict:
    accept = ", ".join([
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ])
    url = f"https://registry-1.docker.io/v2/{IMAGE}/manifests/{reference}"
    return json.loads(curl(url, "-H", f"Authorization: Bearer {token}", "-H", f"Accept: {accept}"))


def editor_layer(token: str, tag: str) -> dict:
    """The Editor is copied into the image as one layer, by far the largest."""
    manifest = registry_json(token, tag)
    if "manifests" in manifest:
        entry = next(m for m in manifest["manifests"]
                     if m.get("platform", {}).get("architecture") == "amd64"
                     and m.get("platform", {}).get("os") == "linux")
        manifest = registry_json(token, entry["digest"])
    return max(manifest["layers"], key=lambda layer: layer["size"])


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 22), b""):
            digest.update(block)
    return digest.hexdigest()


def download_layer(token: str, layer: dict, target: Path) -> None:
    expected = layer["digest"].split(":", 1)[1]
    if target.exists() and target.stat().st_size == layer["size"] and sha256_of(target) == expected:
        print(f"  layer already downloaded: {target}")
        return
    print(f"  downloading the Editor layer ({layer['size'] / 1e9:.1f} GB) ...", flush=True)
    url = f"https://registry-1.docker.io/v2/{IMAGE}/blobs/{layer['digest']}"
    for _ in range(4):
        try:
            curl(url, "-C", "-", "-H", f"Authorization: Bearer {token}", output=target)
        except RuntimeError as error:
            print(f"  retrying: {error}")
            token = registry_token()
            continue
        break
    if sha256_of(target) != expected:
        target.unlink()
        raise RuntimeError("the downloaded layer does not match its digest")


# ---------------------------------------------------------------------------------------------------------------
# Extraction

def locked_packages() -> dict:
    lock = json.loads((REPO_ROOT / "Packages" / "packages-lock.json").read_text())
    manifest = json.loads((REPO_ROOT / "Packages" / "manifest.json").read_text())
    for name in manifest.get("dependencies", {}):
        if name not in lock["dependencies"]:
            print(f"  WARNING: {name} is in Packages/manifest.json but not in packages-lock.json, so it is not checked:"
                  " open the project in Unity and commit the lock file it writes")
    return {name: info for name, info in lock["dependencies"].items()
            if not name.startswith("com.unity.modules.")}


def local_package(info: dict) -> Path | None:
    """The folder of an embedded or local (`file:`) package, which stays in the repository."""
    version = info["version"]
    if info["source"] not in ("embedded", "local") or not version.startswith("file:"):
        return None
    folder = (REPO_ROOT / "Packages" / version[len("file:"):]).resolve()
    return folder if (folder / "package.json").exists() else None


def extract_layer(layer_path: Path, out: Path, packages: dict) -> dict:
    """One pass over the layer. Returns {package name: bundled tarball file name}."""
    builtin = {name for name, info in packages.items() if info["source"] == "builtin"}
    wanted_tarballs = {name for name, info in packages.items() if info["source"] != "builtin"}
    tarballs: dict[str, str] = {}
    tarball_re = re.compile(r"^(?P<name>.+)-(?P<version>\d+\.\d+\.\d+[^/]*)\.tgz$")
    kept = 0
    with tarfile.open(layer_path, "r|gz") as archive:
        for member in archive:
            if not member.isfile() or not member.name.startswith(EDITOR_DATA):
                continue
            rel = member.name[len(EDITOR_DATA):]
            dest = None
            for prefix, folder, which in EDITOR_PARTS:
                inner = rel[len(prefix):]
                if not rel.startswith(prefix) or (which != "all" and not inner.endswith((".dll", ".json"))):
                    continue
                if which == "top-dll" and "/" in inner:
                    continue
                dest = out / folder / inner
                break
            if rel.startswith(BUILTIN_PREFIX):
                inner = rel[len(BUILTIN_PREFIX):]
                if inner.split("/", 1)[0] in builtin and keep_code(inner):
                    dest = out / "BuiltInPackages" / inner
            elif rel.startswith(TARBALL_PREFIX):
                match = tarball_re.match(rel[len(TARBALL_PREFIX):])
                if match and match["name"] in wanted_tarballs:
                    tarballs[match["name"]] = match["version"]
                    unpack_tarball(archive.extractfile(member).read(), out / "packages" / match["name"])
                continue
            if dest is None:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as source, dest.open("wb") as handle:
                shutil.copyfileobj(source, handle)
            if member.mode & 0o111:
                dest.chmod(0o755)
            kept += 1
    print(f"  kept {kept} Editor files, {len(tarballs)} bundled packages")
    return tarballs


def unpack_tarball(data: bytes, dest: Path) -> None:
    """A UPM tarball holds the package under `package/`."""
    if dest.exists():
        shutil.rmtree(dest)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            name = member.name.split("/", 1)[1] if "/" in member.name else ""
            if not member.isfile() or not name or not keep_code(name):
                continue
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as source, target.open("wb") as handle:
                shutil.copyfileobj(source, handle)


def go_escape(path: str) -> str:
    """The Go proxy writes an upper-case letter as `!` + its lower case."""
    return re.sub(r"[A-Z]", lambda m: "!" + m.group(0).lower(), path)


def go_zip(repository: str, tags: list) -> tuple[bytes, str]:
    """The zip of the first of `tags` the Go module proxy serves for a GitHub repository, and that tag."""
    module = go_escape(repository)
    for tag in tags:
        for candidate in (tag, tag + "+incompatible"):
            try:
                url = f"https://proxy.golang.org/{module}/@v/{urllib.parse.quote(candidate, safe='+')}.zip"
                return curl(url), candidate
            except RuntimeError:
                continue
    raise RuntimeError(f"{repository} {' or '.join(tags)} is not on the Go module proxy")


def unpack_go_zip(data: bytes, dest: Path, subdir: str) -> None:
    """A Go module zip holds the repository under `<module>@<version>/`."""
    if dest.exists():
        shutil.rmtree(dest)
    subdir = subdir.strip("/")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for info in archive.infolist():
            inner = info.filename.split("@", 1)[1].split("/", 1)[1] if "@" in info.filename else ""
            if subdir:
                if not inner.startswith(subdir + "/"):
                    continue
                inner = inner[len(subdir) + 1:]
            if info.is_dir() or not keep_code(inner) or "~/" in inner:
                continue
            target = dest / inner
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(info))


def fetch_extra(name: str, version: str, dest: Path) -> str:
    """Unpack a package of `EXTRA_SOURCES` from the Go module proxy. Returns where it came from."""
    source = EXTRA_SOURCES[name]
    data, tag = go_zip(source["go"], [source["tag"].format(version=version)])
    unpack_go_zip(data, dest, source["subdir"])
    return f"go proxy {source['go']}@{tag}"


def fetch_registry(name: str, version: str, registry: str, dest: Path) -> str:
    """Unpack a package from its npm-style registry (packages.unity.com, OpenUPM). Returns where it came from."""
    document = json.loads(curl(f"{registry.rstrip('/')}/{name}"))
    tarball = document["versions"][version]["dist"]["tarball"]
    unpack_tarball(curl(tarball), dest)
    return f"registry {registry}"


def fetch_git(name: str, info: dict, dest: Path) -> str:
    """Unpack a git package hosted on GitHub: its tag from the Go module proxy, else its locked commit from GitHub
    (codeload.github.com, which GitHub's runners reach). Returns where it came from."""
    match = GIT_URL.match(info["version"])
    if not match:
        raise RuntimeError(f"{name}: only GitHub git packages can be fetched ({info['version']})")
    repository = f"github.com/{match['owner']}/{match['repo']}"
    subdir = urllib.parse.unquote(match["path"] or "")
    errors = []
    rev = match["rev"] or ""
    if rev and not re.fullmatch(r"[0-9a-f]{40}", rev):
        try:
            data, tag = go_zip(repository, [rev] if rev.startswith("v") else [rev, "v" + rev])
            unpack_go_zip(data, dest, subdir)
            return f"go proxy {repository}@{tag}"
        except RuntimeError as error:
            errors.append(str(error))
    commit = info.get("hash") or rev
    if not commit:
        raise RuntimeError("; ".join(errors) or f"{name}: the lock file names no commit")
    try:
        data = curl(f"https://codeload.github.com/{match['owner']}/{match['repo']}/tar.gz/{commit}")
    except RuntimeError as error:
        raise RuntimeError("; ".join(errors + [str(error)]))
    if dest.exists():
        shutil.rmtree(dest)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            inner = member.name.split("/", 1)[1] if "/" in member.name else ""
            if subdir.strip("/"):
                prefix = subdir.strip("/") + "/"
                if not inner.startswith(prefix):
                    continue
                inner = inner[len(prefix):]
            if not member.isfile() or not inner or not keep_code(inner) or "~/" in inner:
                continue
            target = dest / inner
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as source, target.open("wb") as handle:
                shutil.copyfileobj(source, handle)
    return f"github {repository}@{commit[:12]}"


def fetch(force: bool = False, keep_layer: bool = False) -> Path:
    version = unity_version()
    out = unity_dir(version)
    stamp = out / "fetch.json"
    packages = locked_packages()
    wanted = {name: info["version"] for name, info in packages.items()}
    if stamp.exists() and not force:
        if json.loads(stamp.read_text()).get("wanted") == wanted:
            return out
        print("Packages/packages-lock.json changed since the last fetch: fetching again")
    print(f"Fetching Unity {version} into {out}")
    out.mkdir(parents=True, exist_ok=True)

    token = registry_token()
    tag = os.environ.get("CLOUDVERIFY_IMAGE_TAG", IMAGE_TAG.format(version=version))
    layer = EDITOR_LAYERS.get(version) if "CLOUDVERIFY_IMAGE_TAG" not in os.environ else None
    if layer is None:
        layer = editor_layer(token, tag)
        print(f'  not pinned; EDITOR_LAYERS line: "{version}": {{"digest": "{layer["digest"]}", '
              f'"size": {layer["size"]}}},')
    layer_path = cache_root() / "layers" / (layer["digest"].split(":", 1)[1] + ".tar.gz")
    layer_path.parent.mkdir(parents=True, exist_ok=True)
    download_layer(token, layer, layer_path)
    for folder in [part[1] for part in EDITOR_PARTS] + ["BuiltInPackages", "packages"]:
        shutil.rmtree(out / folder, ignore_errors=True)
    print("  extracting ...", flush=True)
    bundled = extract_layer(layer_path, out, packages)
    if not keep_layer:
        layer_path.unlink()

    report = {}
    for name, info in sorted(packages.items()):
        want = info["version"] if info["source"] != "git" else info["version"].rsplit("#", 1)[-1]
        entry = {"wanted": want, "source": info["source"]}
        if info["source"] == "builtin":
            present = (out / "BuiltInPackages" / name).is_dir()
            entry.update(found=want if present else None, origin="editor built-in")
        elif local_package(info):
            entry.update(found=want, origin="repository", path=str(local_package(info)))
        elif info["source"] in ("embedded", "local"):
            entry.update(found=None, origin=f"no package.json at {info['version']}")
        elif name in bundled and bundled[name] == want:
            entry.update(found=want, origin="editor tarball")
        else:
            errors = []
            sources = []
            if info["source"] == "git":
                sources.append(lambda: fetch_git(name, info, out / "packages" / name))
            if name in EXTRA_SOURCES:
                sources.append(lambda: fetch_extra(name, want, out / "packages" / name))
            if info["source"] == "registry" and info.get("url"):
                sources.append(lambda: fetch_registry(name, want, info["url"], out / "packages" / name))
            for source in sources:
                try:
                    entry.update(found=want, origin=source())
                    break
                except (RuntimeError, KeyError, ValueError) as error:
                    errors.append(str(error))
            else:
                if name in bundled:     # the Editor's own version is better than none
                    unpack_note = f"editor tarball {bundled[name]}"
                    entry.update(found=bundled[name], origin=unpack_note)
                else:
                    entry.update(found=None, origin="; ".join(errors) or "not bundled with the Editor, no source")
        report[name] = entry
        mark = "ok " if entry["found"] == want else ("~  " if entry["found"] else "-- ")
        print(f"  {mark}{name} {want}" + ("" if entry["found"] == want else f"  (found: {entry['found']})"))

    stamp.write_text(json.dumps({"unity": version, "image": f"{IMAGE}:{tag}", "wanted": wanted,
                                 "packages": report}, indent=2) + "\n")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--force", action="store_true", help="fetch again even when the cache is complete")
    parser.add_argument("--keep-layer", action="store_true", help="keep the downloaded Editor layer in the cache")
    args = parser.parse_args()
    try:
        out = fetch(force=args.force, keep_layer=args.keep_layer)
    except (RuntimeError, OSError) as error:
        print(f"FETCH FAILED: {error}")
        return 2
    print(f"Unity files ready: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
