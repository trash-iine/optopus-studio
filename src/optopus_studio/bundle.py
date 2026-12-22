"""An app's bundle for an operating system (docs/adr/0024): a folder that runs without Docker.

A bundle is the package, a Python runtime with the app's dependencies (``python/``), the studio's
own code and built frontend (``app/``), the package's Rust port built for that system
(``rust/``), and a script to double-click (``start.*``). Whoever runs it needs nothing else.

The runtime holds no code of the studio and no data of a customer, so it is built once per
``uv.lock`` and system, by CI (``.github/workflows/runtime.yml``), and published on the release
``runtimes``. A bundle is put together where the package is: the runtime is fetched or built,
the rest comes from this checkout, and the port is cross-compiled (``rust.Target``).

The runtime's part, ``build_runtime``, imports nothing outside the standard library, so CI runs
it before anything is installed.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform as host
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from optopus_studio.rust import Target

REPO = Path(__file__).resolve().parents[2]
# The Python a runtime holds. A change here, to RUNTIME_FORMAT or to uv.lock makes a new runtime.
PYTHON_VERSION = "3.12.13"
RUNTIME_FORMAT = 1
RELEASE_REPO = "trash-iine/optopus-studio"
RELEASE_TAG = "runtimes"
FETCH_TIMEOUT = 60.0
# The studio's files a bundle carries, at the paths the code finds them (frontend.py, rust.py).
APP_FILES = ("src/optopus_studio", "frontend/dist", "workers/rust/Cargo.toml", "workers/rust/src")
IGNORED = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")


class BundleError(Exception):
    """A bundle or runtime that cannot be built, with what to do about it."""


@dataclass(frozen=True)
class System:
    """An operating system and processor a bundle is built for.

    Attributes:
        name: What ``--os`` calls it.
        label: The name its files carry, with the processor.
        sys_platform: ``sys.platform`` where it runs.
        machines: ``platform.machine()`` where it runs.
        uv_platform: What ``uv pip install --python-platform`` calls it.
        rust_triple: rustc's name of it.
        zig: cargo-zigbuild's name of it when cargo alone cannot link for it, else None.
        launcher: The script that starts a bundle.
    """

    name: str
    label: str
    sys_platform: str
    machines: tuple[str, ...]
    uv_platform: str
    rust_triple: str
    zig: str | None
    launcher: str

    @property
    def windows(self) -> bool:
        """Whether this is Windows."""
        return self.sys_platform == "win32"

    @property
    def archive_suffix(self) -> str:
        """The bundle's archive: a zip for Windows, which opens it alone, else a tar.gz."""
        return ".zip" if self.windows else ".tar.gz"

    def python(self, root: Path) -> Path:
        """The runtime's interpreter.

        Args:
            root: The runtime's ``python`` folder.

        Returns:
            The interpreter's path.
        """
        return root / "python.exe" if self.windows else root / "bin" / "python3"


SYSTEMS = {
    s.name: s
    for s in (
        System(
            "windows",
            "windows-x64",
            "win32",
            ("AMD64", "x86_64"),
            "x86_64-pc-windows-msvc",
            "x86_64-pc-windows-gnu",
            "x86_64-pc-windows-gnu",
            "start.cmd",
        ),
        System(
            "macos",
            "macos-arm64",
            "darwin",
            ("arm64",),
            "aarch64-apple-darwin",
            "aarch64-apple-darwin",
            None,
            "start.command",
        ),
        # glibc 2.28 (RHEL 8, Debian 10, Ubuntu 18.10) and later, as the runtime's manylinux.
        System(
            "linux",
            "linux-x64",
            "linux",
            ("x86_64",),
            "x86_64-manylinux_2_28",
            "x86_64-unknown-linux-gnu",
            "x86_64-unknown-linux-gnu.2.28",
            "start.sh",
        ),
    )
}


def this_system() -> System | None:
    """The system the studio runs on, if bundles are built for it.

    Returns:
        The system, or None.
    """
    for system in SYSTEMS.values():
        if sys.platform == system.sys_platform and host.machine() in system.machines:
            return system
    return None


def rust_target(system: System) -> Target | None:
    """The platform a port is built for to run on a system.

    Args:
        system: The system.

    Returns:
        The platform, or None when it is the one the studio runs on.
    """
    from optopus_studio.rust import Target

    if system == this_system():
        return None
    return Target(system.rust_triple, windows=system.windows, zig=system.zig)


# --- runtimes ----------------------------------------------------------------------------------


def runtime_key(repo: Path = REPO) -> str:
    """What a runtime is built from: ``uv.lock``, the Python version and the runtime's format.

    Args:
        repo: The checkout whose ``uv.lock`` is read.

    Returns:
        The first 12 hex digits of their hash.
    """
    digest = hashlib.sha256(f"{RUNTIME_FORMAT}\0{PYTHON_VERSION}\0".encode())
    # A checkout on Windows may have the lock with CRLF; the key must not depend on it.
    digest.update((repo / "uv.lock").read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()[:12]


def runtime_name(system: System, key: str) -> str:
    """The file name of a runtime, as the release ``runtimes`` holds it.

    Args:
        system: The system it runs on.
        key: Its ``runtime_key``.

    Returns:
        The file name.
    """
    return f"optopus-runtime-{system.label}-{key}.tar.gz"


def _uv() -> str:
    """Finds uv.

    Returns:
        uv's path.

    Raises:
        BundleError: uv is not installed.
    """
    uv = shutil.which("uv")
    if uv is None:
        raise BundleError("uv is not installed; see https://docs.astral.sh/uv/")
    return uv


def _run(command: list[str], **kwargs: Any) -> None:
    """Runs a command, its output going to this one's.

    Args:
        command: The command's arguments.
        **kwargs: Passed to ``subprocess.run``.

    Raises:
        BundleError: The command failed.
    """
    if subprocess.run(command, **kwargs).returncode != 0:
        raise BundleError(f"{' '.join(command[:3])} ... failed")


def build_runtime(output: Path, repo: Path = REPO) -> Path:
    """Builds the runtime of the system the studio runs on, as a tar.gz.

    The runtime is a relocatable CPython (python-build-standalone, which uv installs) with the
    app's dependencies from ``uv.lock`` installed into it: no ``studio`` or ``dev`` group, so
    no Agent SDK. optopus is built from its pinned commit, which needs a Rust toolchain.

    Args:
        output: The folder to write the tar.gz to.
        repo: The checkout whose ``uv.lock`` is installed.

    Returns:
        The tar.gz's path.

    Raises:
        BundleError: Bundles are not built for this system, or a step failed.
    """
    system = this_system()
    if system is None:
        raise BundleError(f"bundles are not built for {sys.platform} on {host.machine()}")
    uv = _uv()
    key = runtime_key(repo)
    with tempfile.TemporaryDirectory() as scratch:
        scratch_dir = Path(scratch)
        installs = scratch_dir / "installs"
        _run([uv, "python", "install", PYTHON_VERSION, "--install-dir", str(installs)])
        # uv also links cpython-3.12-... to it; the folder is named with the patch version.
        (installed,) = installs.glob(f"cpython-{PYTHON_VERSION}-*")
        root = scratch_dir / "runtime"
        root.mkdir()
        python_dir = root / "python"
        shutil.move(installed, python_dir)
        requirements = scratch_dir / "requirements.txt"
        export = [uv, "export", "--frozen", "--no-default-groups", "--no-emit-project"]
        _run([*export, "--no-header", "--output-file", str(requirements)], cwd=repo)
        env = dict(os.environ)
        if system.name == "macos":
            # optopus is built here; the wheels from PyPI are picked for macOS 12 by uv.
            env["MACOSX_DEPLOYMENT_TARGET"] = "11.0"
        install = [uv, "pip", "install", "--python", str(system.python(python_dir))]
        install += ["--python-platform", system.uv_platform, "--break-system-packages"]
        # No cache: a wheel of optopus built before for this machine alone must not be reused.
        install += ["--no-cache", "--compile-bytecode", "--requirements", str(requirements)]
        _run(install, env=env)
        _strip(python_dir, system)
        manifest = {
            "format": RUNTIME_FORMAT,
            "key": key,
            "system": system.label,
            "python": PYTHON_VERSION,
        }
        (root / "runtime.json").write_text(json.dumps(manifest, indent=2) + "\n")
        output.mkdir(parents=True, exist_ok=True)
        archive = output / runtime_name(system, key)
        with tarfile.open(archive, "w:gz") as tar:
            for path in sorted(root.iterdir()):
                tar.add(path, arcname=path.name)
    return archive


def _strip(python_dir: Path, system: System) -> None:
    """Removes what installing left that a runtime does not need and that names this machine.

    The packages' scripts start with this machine's path to Python; the app starts Python
    itself.

    Args:
        python_dir: The runtime's ``python`` folder.
        system: The system it runs on.
    """
    if system.windows:
        shutil.rmtree(python_dir / "Scripts", ignore_errors=True)
        return
    for path in (python_dir / "bin").iterdir():
        if not path.name.startswith("python"):
            path.unlink()


def fetch_runtime(system: System, key: str, cache: Path) -> Path | None:
    """Downloads a runtime from the release ``runtimes``, checking it against its digest.

    Args:
        system: The system it runs on.
        key: Its ``runtime_key``.
        cache: The folder to keep it in.

    Returns:
        Its path, or None when the release has no such runtime.

    Raises:
        BundleError: GitHub could not be reached, or the download does not match its digest.
    """
    name = runtime_name(system, key)
    url = f"https://api.github.com/repos/{RELEASE_REPO}/releases/tags/{RELEASE_TAG}"
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, headers=headers), timeout=FETCH_TIMEOUT
        ) as response:
            release = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise BundleError(f"cannot read the release {RELEASE_TAG}: {exc}") from exc
    except OSError as exc:
        raise BundleError(f"cannot reach GitHub for the runtime {name}: {exc}") from exc
    assets = {asset["name"]: asset for asset in release.get("assets", [])}
    if name not in assets:
        return None
    asset = assets[name]
    algorithm, _, expected = (asset.get("digest") or "").partition(":")
    cache.mkdir(parents=True, exist_ok=True)
    partial = cache / (name + ".part")
    digest = hashlib.sha256()
    print(f"downloading {name} ({asset['size'] // 2**20} MB)", flush=True)
    try:
        with (
            urllib.request.urlopen(asset["browser_download_url"], timeout=FETCH_TIMEOUT) as source,
            partial.open("wb") as target,
        ):
            while chunk := source.read(2**20):
                digest.update(chunk)
                target.write(chunk)
    except OSError as exc:
        partial.unlink(missing_ok=True)
        raise BundleError(f"cannot download {name}: {exc}") from exc
    if algorithm != "sha256" or digest.hexdigest() != expected:
        partial.unlink(missing_ok=True)
        raise BundleError(f"{name} does not match the digest GitHub gives for it")
    return partial.replace(cache / name)


def find_runtime(system: System, given: Path | None = None) -> Path:
    """The runtime a bundle for a system is built on.

    In order: the file given; one kept from before; one from the release ``runtimes``; for the
    system the studio runs on, one built here.

    Args:
        system: The system.
        given: A runtime's tar.gz to use, such as one ``optopus-studio runtime`` built.

    Returns:
        The runtime's tar.gz.

    Raises:
        BundleError: There is none, and none can be fetched or built here.
    """
    from optopus_studio.projects import studio_home

    if given is not None:
        if not given.is_file():
            raise BundleError(f"no runtime at {given}")
        return given
    key = runtime_key()
    cache = studio_home() / "runtimes"
    kept = cache / runtime_name(system, key)
    if kept.is_file():
        return kept
    fetched = fetch_runtime(system, key, cache)
    if fetched is not None:
        return fetched
    if system == this_system():
        print(f"no runtime {key} for {system.label} is published; building one here", flush=True)
        return build_runtime(cache)
    raise BundleError(
        f"no runtime for {system.label} matches this uv.lock ({runtime_name(system, key)}). "
        f"The workflow runtime.yml publishes one on the release {RELEASE_TAG} when uv.lock "
        f"changes on main; run it, or build one on {system.name} with "
        "`optopus-studio runtime` and pass it with --runtime"
    )


# --- bundles -----------------------------------------------------------------------------------


def bundle_name(manifest: dict[str, Any], system: System) -> str:
    """A bundle's folder and archive name: ``optopus-app-<project>-r<rev>-<system>``.

    Args:
        manifest: The package's manifest.
        system: The system it runs on.

    Returns:
        The name.
    """
    return f"optopus-app-{manifest['project']}-r{manifest['rev']}-{system.label}"


def launcher(system: System, name: str) -> str:
    """The script that starts a bundle: Python on the package, the browser on the app.

    Args:
        system: The system it runs on.
        name: The bundle's name, which an exported case carries as where it ran.

    Returns:
        The script's text.
    """
    if system.windows:
        lines = [
            "@echo off",
            f"rem Starts the app {name} and opens it in the browser. Close this window to stop.",
            "setlocal",
            'set "HERE=%~dp0"',
            'set "PYTHONPATH=%HERE%app\\src"',
            "set PYTHONUTF8=1",
            "set PYTHONNOUSERSITE=1",
            "set PYTHONHOME=",
            'set "OPTOPUS_STUDIO_RUST_DIR=%HERE%rust"',
            f"set OPTOPUS_APP_IMAGE={name}",
            '"%HERE%python\\python.exe" -m optopus_studio.cli app "%HERE%package.zip" --open %*',
            "if errorlevel 1 pause",
        ]
        return "\r\n".join(lines) + "\r\n"
    lines = [
        "#!/bin/sh",
        f"# Starts the app {name} and opens it in the browser. Close this window to stop.",
        'here="$(cd "$(dirname "$0")" && pwd)"',
        'PYTHONPATH="$here/app/src"',
        "PYTHONUTF8=1",
        "PYTHONNOUSERSITE=1",
        'OPTOPUS_STUDIO_RUST_DIR="$here/rust"',
        f"OPTOPUS_APP_IMAGE={name}",
        "export PYTHONPATH PYTHONUTF8 PYTHONNOUSERSITE OPTOPUS_STUDIO_RUST_DIR OPTOPUS_APP_IMAGE",
        "unset PYTHONHOME",
        'exec "$here/python/bin/python3" -m optopus_studio.cli app "$here/package.zip" --open "$@"',
    ]
    return "\n".join(lines) + "\n"


_README_START = {
    "windows": (
        "1. Before unzipping, right-click the zip, choose Properties, tick Unblock and press OK.\n"
        "   Unzip it to a short path, such as C:\\apps.\n"
        "2. Double-click start.cmd. If Windows says it protected your PC, choose More info,\n"
        "   then Run anyway.",
        "1. 展開する前に zip を右クリックし、プロパティで「許可する」にチェックして\n"
        "   OK を押します。C:\\apps のような短いパスに展開してください。\n"
        "2. start.cmd をダブルクリックします。「PC が保護されました」と出たら「詳細情報」から\n"
        "   「実行」を選びます。",
    ),
    "macos": (
        "1. Open the tar.gz in Finder. The bundle is not signed, so once, in Terminal, run\n"
        "     xattr -dr com.apple.quarantine <the folder>\n"
        "   (type the command, then drag the folder onto the Terminal window and press Return).\n"
        "2. Double-click start.command.",
        "1. tar.gz を Finder で開きます。署名がないので、最初に一度だけターミナルで\n"
        "     xattr -dr com.apple.quarantine <フォルダ>\n"
        "   を実行します(コマンドを入力し、フォルダをターミナルにドラッグして Return)。\n"
        "2. start.command をダブルクリックします。",
    ),
    "linux": (
        "1. tar -xzf the archive.\n2. Run ./start.sh in the folder.",
        "1. tar -xzf でアーカイブを展開します。\n2. フォルダの中で ./start.sh を実行します。",
    ),
}


def readme(system: System, title: str, name: str) -> str:
    """What a bundle says about itself, in English and Japanese.

    Args:
        system: The system it runs on.
        title: The app's title.
        name: The bundle's name.

    Returns:
        The README's text.
    """
    english, japanese = _README_START[system.name]
    text = f"""{title} ({name})

To start
{english}
3. The app opens in your browser, at http://127.0.0.1:8766 unless that port is taken.
   It runs on this computer only; nothing is sent elsewhere.

To stop, close the window that opened, or press Ctrl+C in it.

Your cases are kept in .optopus-studio/apps in your home folder, so a newer version of this
app, unpacked anywhere, finds them. Export a case from the app to send it back to the developer.

----

{title} ({name})

起動
{japanese}
3. ブラウザでアプリが開きます(ポート 8766 が使用中でなければ http://127.0.0.1:8766)。
   このコンピューターの中だけで動き、外部には何も送りません。

止めるときは、開いたウィンドウを閉じるか、そこで Ctrl+C を押します。

ケースはホームフォルダの .optopus-studio/apps に保存されるので、新しい版をどこに展開しても
引き継がれます。開発者に送るときは、アプリからケースをエクスポートしてください。
"""
    return text.replace("\n", "\r\n") if system.windows else text


@dataclass
class Bundle:
    """A bundle that was built.

    Attributes:
        archive: The archive to hand over.
        system: The system it runs on.
        tested: Whether it solved the packaged data here before it was archived.
    """

    archive: Path
    system: System
    tested: bool


def _copy_app(target: Path, repo: Path) -> None:
    """Copies the studio's code and built frontend into a bundle's ``app`` folder.

    Args:
        target: The bundle's ``app`` folder.
        repo: The checkout to copy from.

    Raises:
        BundleError: The frontend has not been built.
    """
    if not (repo / "frontend" / "dist" / "index.html").is_file():
        raise BundleError("the frontend is not built: run npm ci && npm run build in frontend/")
    for relative in APP_FILES:
        source = repo / relative
        if source.is_dir():
            shutil.copytree(source, target / relative, ignore=IGNORED)
        else:
            (target / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target / relative)


async def _port(package_files: dict[str, bytes], system: System) -> tuple[str, Path] | None:
    """Builds a package's Rust port for a system, if its solve.json asks for the Rust worker.

    Args:
        package_files: The package's files, by their path in the zip.
        system: The system.

    Returns:
        The binary's name in the bundle and where it was built, or None for the Python worker.

    Raises:
        BundleError: The port does not build for the system.
    """
    from optopus_studio import rust
    from optopus_studio.solving import worker_of

    solve = json.loads(package_files["model/solve.json"])
    if worker_of(solve) != "rust":
        return None
    main_rs = package_files.get("model/" + rust.RUST_FILE)
    if main_rs is None:
        raise BundleError(f'solve.json asks for "worker": "rust", but there is no {rust.RUST_FILE}')
    source = main_rs.decode()
    target = rust_target(system)
    built = await rust.build(source, target)
    if not built.ok:
        raise BundleError(f"{rust.RUST_FILE} does not build for {system.label}:\n{built.log}")
    assert built.binary
    return rust.binary_name(source, target), built.binary


def _environment(root: Path, name: str) -> dict[str, str]:
    """The environment a bundle's launcher sets, for running it from here.

    Args:
        root: The bundle's folder.
        name: The bundle's name.

    Returns:
        The environment.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env.update(
        PYTHONPATH=str(root / "app" / "src"),
        PYTHONUTF8="1",
        PYTHONNOUSERSITE="1",
        OPTOPUS_STUDIO_RUST_DIR=str(root / "rust"),
        OPTOPUS_APP_IMAGE=name,
    )
    return env


def self_test(root: Path, system: System, name: str) -> None:
    """Solves a bundle's packaged data once with the bundle's own Python, as its user would.

    Args:
        root: The bundle's folder.
        system: The system it runs on, which must be this one.
        name: The bundle's name.

    Raises:
        BundleError: The packaged data does not solve in the bundle.
    """
    with tempfile.TemporaryDirectory() as home:
        env = _environment(root, name) | {"OPTOPUS_STUDIO_HOME": home}
        command = [str(system.python(root / "python")), "-m", "optopus_studio.cli", "app"]
        command += [str(root / "package.zip"), "--self-test"]
        done = subprocess.run(command, env=env, cwd=root, capture_output=True, text=True)
    if done.returncode != 0:
        raise BundleError(f"the bundle does not solve the packaged data:\n{done.stderr.strip()}")
    print(done.stdout.strip(), flush=True)


def _extract_runtime(runtime: Path, root: Path, system: System) -> None:
    """Unpacks a runtime's ``python`` folder into a bundle.

    Args:
        runtime: The runtime's tar.gz.
        root: The bundle's folder.
        system: The system the bundle is for.

    Raises:
        BundleError: The runtime is for another system.
    """
    with tarfile.open(runtime) as tar:
        member = tar.extractfile("runtime.json")
        stored = json.load(member) if member else {}
        if stored.get("system") != system.label:
            raise BundleError(f"{runtime.name} is a runtime for {stored.get('system')}")
        members = [m for m in tar.getmembers() if m.name.startswith("python/")]
        tar.extractall(root, members=members, filter="tar")


def _archive(root: Path, output: Path, system: System) -> Path:
    """Writes a bundle's folder as a zip or tar.gz whose top folder has the bundle's name.

    Args:
        root: The bundle's folder.
        output: The folder to write it to.
        system: The system it is for.

    Returns:
        The archive's path.
    """
    output.mkdir(parents=True, exist_ok=True)
    archive = output / (root.name + system.archive_suffix)
    if not system.windows:
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(root, arcname=root.name)
        return archive
    # A file's time may be before 1980, as in a reproducible build; zip cannot hold it.
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as zipped:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                zipped.write(path, f"{root.name}/{path.relative_to(root).as_posix()}")
    return archive


def build_bundle(
    package: Path,
    system: System,
    output: Path,
    runtime: Path | None = None,
    test: bool = True,
    repo: Path = REPO,
) -> Bundle:
    """Builds a package's bundle for a system.

    Args:
        package: The package's zip, or the folder it unpacked into.
        system: The system to build it for.
        output: The folder to write the archive to.
        runtime: A runtime's tar.gz to use; ``find_runtime`` finds one when None.
        test: Whether to solve the packaged data in the bundle, when it is for this system.
        repo: The checkout whose code and frontend the bundle carries.

    Returns:
        The bundle.

    Raises:
        BundleError: The package, the runtime, the frontend or the port is not usable.
    """
    import asyncio

    from optopus_studio.apps import _unpack, package_manifest, read_package
    from optopus_studio.projects import ProjectError

    try:
        data = read_package(package)
        manifest = package_manifest(data)
        files = _unpack(data)
    except (OSError, ProjectError) as exc:
        raise BundleError(f"{package}: {exc}") from exc
    name = bundle_name(manifest, system)
    port = asyncio.run(_port(files, system))
    runtime_path = find_runtime(system, runtime)
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch) / name
        root.mkdir()
        (root / "package.zip").write_bytes(data)
        _copy_app(root / "app", repo)
        _extract_runtime(runtime_path, root, system)
        if port is not None:
            binary_name, built = port
            (root / "rust" / "bin").mkdir(parents=True)
            shutil.copy2(built, root / "rust" / "bin" / binary_name)
        script = root / system.launcher
        script.write_bytes(launcher(system, name).encode())
        script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        title = json.loads(files["model/app.json"]).get("title", name)
        (root / "README.txt").write_bytes(readme(system, title, name).encode())
        info = {
            "name": name,
            "system": system.label,
            "runtime": runtime_path.name,
            "package": {k: manifest.get(k) for k in ("project", "rev", "packaged_at", "optopus")},
        }
        (root / "bundle.json").write_text(json.dumps(info, indent=2) + "\n")
        tested = test and system == this_system()
        if tested:
            self_test(root, system, name)
        return Bundle(_archive(root, output, system), system, tested)


def describe(bundle: Bundle) -> str:
    """What to tell the developer about a bundle that was built.

    Args:
        bundle: The bundle.

    Returns:
        A line or two.
    """
    size = bundle.archive.stat().st_size / 2**20
    said = f"built {bundle.archive} ({size:.0f} MB) for {bundle.system.label}"
    if bundle.tested:
        return said + "; it solved the packaged data here"
    return said + f"; not tested here: start it once on {bundle.system.name} before handing it over"
