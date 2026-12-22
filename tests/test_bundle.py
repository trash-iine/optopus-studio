"""An app's bundle for an operating system (docs/adr/0024): what goes into it, and that it runs."""

import io
import json
import os
import socket
import subprocess
import tarfile
import time
import urllib.request
import zipfile
from pathlib import Path

import pytest

from optopus_studio import bundle, cli, rust
from optopus_studio.bundle import SYSTEMS, BundleError
from tests.test_apps import packaged


def fake_repo(tmp_path: Path, frontend: bool = True) -> Path:
    repo = tmp_path / "repo"
    (repo / "src" / "optopus_studio" / "__pycache__").mkdir(parents=True)
    (repo / "src" / "optopus_studio" / "cli.py").write_text("print('app')\n")
    (repo / "src" / "optopus_studio" / "__pycache__" / "cli.pyc").write_bytes(b"x")
    (repo / "workers" / "rust" / "src").mkdir(parents=True)
    (repo / "workers" / "rust" / "Cargo.toml").write_text("[package]\n")
    (repo / "workers" / "rust" / "src" / "lib.rs").write_text("\n")
    if frontend:
        (repo / "frontend" / "dist").mkdir(parents=True)
        (repo / "frontend" / "dist" / "index.html").write_text('<div id="root">')
    (repo / "uv.lock").write_text("version = 1\n")
    return repo


def fake_runtime(tmp_path: Path, system, label: str | None = None) -> Path:
    path = tmp_path / f"runtime-{system.name}.tar.gz"
    python = "python/python.exe" if system.windows else "python/bin/python3"
    manifest = json.dumps({"system": label or system.label}).encode()
    with tarfile.open(path, "w:gz") as tar:
        for name, content in [("runtime.json", manifest), (python, b"python")]:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(content))
    return path


def test_the_runtime_is_named_by_the_lock_and_not_by_its_line_endings(tmp_path):
    repo = fake_repo(tmp_path)
    key = bundle.runtime_key(repo)
    (repo / "uv.lock").write_bytes(b"version = 1\r\n")
    assert bundle.runtime_key(repo) == key
    (repo / "uv.lock").write_text("version = 2\n")
    assert bundle.runtime_key(repo) != key
    assert bundle.runtime_name(SYSTEMS["linux"], key) == f"optopus-runtime-linux-x64-{key}.tar.gz"


def test_the_launchers_start_the_bundles_python_on_the_package():
    windows = bundle.launcher(SYSTEMS["windows"], "optopus-app-p-r1-windows-x64")
    assert windows.count("\r\n") == windows.count("\n")
    assert '"%HERE%python\\python.exe" -m optopus_studio.cli app "%HERE%package.zip" --open' in (
        windows
    )
    assert "set PYTHONUTF8=1" in windows
    assert "set OPTOPUS_APP_IMAGE=optopus-app-p-r1-windows-x64" in windows
    posix = bundle.launcher(SYSTEMS["linux"], "optopus-app-p-r1-linux-x64")
    assert posix.startswith("#!/bin/sh\n")
    assert "\r" not in posix
    assert 'exec "$here/python/bin/python3" -m optopus_studio.cli app' in posix
    assert 'PYTHONPATH="$here/app/src"' in posix


def test_a_windows_bundle_is_a_zip_of_the_package_runtime_and_app(home, tmp_path):
    system = SYSTEMS["windows"]
    path = packaged(home, tmp_path)
    # The fake runtime cannot run, so no self-test even when Windows is this machine's system.
    built = bundle.build_bundle(
        path,
        system,
        tmp_path / "out",
        fake_runtime(tmp_path, system),
        test=False,
        repo=fake_repo(tmp_path),
    )
    assert built.archive.suffix == ".zip"
    assert not built.tested
    name = built.archive.name.removesuffix(".zip")
    assert name.endswith("-r1-windows-x64")
    with zipfile.ZipFile(built.archive) as archive:
        names = set(archive.namelist())
        assert archive.read(f"{name}/package.zip") == path.read_bytes()
        assert b"\r\n" in archive.read(f"{name}/README.txt")
        manifest = json.loads(archive.read(f"{name}/bundle.json"))
    assert {
        f"{name}/start.cmd",
        f"{name}/python/python.exe",
        f"{name}/app/src/optopus_studio/cli.py",
        f"{name}/app/frontend/dist/index.html",
        f"{name}/app/workers/rust/Cargo.toml",
        f"{name}/app/workers/rust/src/lib.rs",
    } <= names
    assert not any("__pycache__" in n or n.endswith("runtime.json") for n in names)
    assert manifest["system"] == "windows-x64"
    assert "not tested here" in bundle.describe(built)


def test_a_linux_bundle_keeps_its_launcher_executable(home, tmp_path):
    system = SYSTEMS["linux"]
    built = bundle.build_bundle(
        packaged(home, tmp_path),
        system,
        tmp_path / "out",
        fake_runtime(tmp_path, system),
        test=False,
        repo=fake_repo(tmp_path),
    )
    assert built.archive.name.endswith("-linux-x64.tar.gz")
    with tarfile.open(built.archive) as tar:
        launcher = next(m for m in tar.getmembers() if m.name.endswith("/start.sh"))
        python = next(m for m in tar.getmembers() if m.name.endswith("/python/bin/python3"))
    assert launcher.mode & 0o111
    assert python.mode & 0o111


def test_a_runtime_of_another_system_is_refused(home, tmp_path):
    system = SYSTEMS["linux"]
    runtime = fake_runtime(tmp_path, system, label="windows-x64")
    with pytest.raises(BundleError, match="runtime for windows-x64"):
        bundle.build_bundle(
            packaged(home, tmp_path), system, tmp_path / "out", runtime, repo=fake_repo(tmp_path)
        )


def test_a_bundle_needs_the_built_frontend(home, tmp_path):
    system = SYSTEMS["linux"]
    with pytest.raises(BundleError, match="npm run build"):
        bundle.build_bundle(
            packaged(home, tmp_path),
            system,
            tmp_path / "out",
            fake_runtime(tmp_path, system),
            repo=fake_repo(tmp_path, frontend=False),
        )


def test_without_a_published_runtime_the_error_says_how_to_get_one(home, monkeypatch):
    other = next(s for s in SYSTEMS.values() if s != bundle.this_system())
    monkeypatch.setattr(bundle, "fetch_runtime", lambda *_: None)
    with pytest.raises(BundleError, match=r"runtime\.yml.*--runtime"):
        bundle.find_runtime(other)
    with pytest.raises(BundleError, match="no runtime at"):
        bundle.find_runtime(other, home / "none.tar.gz")


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def serve_release(monkeypatch, content: bytes, digest: str):
    system = SYSTEMS["linux"]
    name = bundle.runtime_name(system, "k")
    release = {
        "assets": [
            {
                "name": name,
                "size": len(content),
                "digest": digest,
                "browser_download_url": "https://example.invalid/runtime",
            }
        ]
    }

    def urlopen(request, timeout):
        url = request if isinstance(request, str) else request.full_url
        if url.endswith(f"/releases/tags/{bundle.RELEASE_TAG}"):
            return FakeResponse(json.dumps(release).encode())
        return FakeResponse(content)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return system, name


def test_a_runtime_is_fetched_only_when_it_matches_its_digest(tmp_path, monkeypatch):
    import hashlib

    content = b"runtime"
    good = "sha256:" + hashlib.sha256(content).hexdigest()
    system, name = serve_release(monkeypatch, content, good)
    assert bundle.fetch_runtime(system, "k", tmp_path) == tmp_path / name
    assert (tmp_path / name).read_bytes() == content
    assert bundle.fetch_runtime(system, "other", tmp_path) is None
    system, name = serve_release(monkeypatch, content, "sha256:" + "0" * 64)
    (tmp_path / name).unlink()
    with pytest.raises(BundleError, match="digest"):
        bundle.fetch_runtime(system, "k", tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_a_port_is_built_for_another_system_with_the_right_tool():
    windows = bundle.rust_target(SYSTEMS["windows"])
    macos = rust.Target("aarch64-apple-darwin")
    assert bundle.rust_target(bundle.this_system()) is None
    assert rust._cargo_command(None)[:2] == ["cargo", "build"]
    assert rust._cargo_command(macos)[-2:] == ["--target", "aarch64-apple-darwin"]
    command = rust._cargo_command(windows)
    assert "cargo-zigbuild" in command
    assert command[-2:] == ["--target", "x86_64-pc-windows-gnu"]
    assert rust.binary_name("fn main() {}", windows).endswith(".exe")
    assert not rust.binary_name("fn main() {}", macos).endswith(".exe")


def test_an_app_opened_in_the_browser_moves_off_a_taken_port(monkeypatch):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        monkeypatch.setattr(cli, "APP_PORT", port)
        with pytest.raises(OSError, match=r"in use|usage"):
            cli.bind("127.0.0.1", port)
        moved = cli.bind("127.0.0.1", None)
        assert moved.getsockname()[1] not in (port, 0)
        moved.close()


@pytest.mark.bundle
def test_a_bundle_runs_where_nothing_is_installed(home, tmp_path):
    """Builds this system's bundle, unpacks it under a path with a space and Japanese, and runs
    its launcher with nothing on the PATH but the system's own tools.

    The runtime is ``OPTOPUS_TEST_RUNTIME`` when set (CI builds it first), else built here.
    """
    system = bundle.this_system()
    if system is None:
        pytest.skip("bundles are not built for this system")
    given = os.environ.get("OPTOPUS_TEST_RUNTIME")
    runtime = Path(given) if given else bundle.build_runtime(tmp_path / "runtime")
    built = bundle.build_bundle(packaged(home, tmp_path), system, tmp_path / "out", runtime)
    assert built.tested
    place = tmp_path / "展開 先"
    if system.windows:
        with zipfile.ZipFile(built.archive) as archive:
            archive.extractall(place)
    else:
        with tarfile.open(built.archive) as tar:
            tar.extractall(place, filter="tar")
    (root,) = place.iterdir()
    log = tmp_path / "app.log"
    env = {
        "PATH": os.pathsep.join(
            [os.path.join(os.environ.get("SYSTEMROOT", "C:\\Windows"), "System32")]
            if system.windows
            else ["/usr/bin", "/bin"]
        ),
        "HOME": str(tmp_path / "user"),
        "USERPROFILE": str(tmp_path / "user"),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        # The browser is not opened in a test.
        "BROWSER": "echo" if system.windows else "true",
    }
    launcher = [str(root / system.launcher), "--port", "0"]
    if system.windows:
        launcher = ["cmd", "/c", *launcher]
    with log.open("w") as out:
        process = subprocess.Popen(launcher, env=env, stdout=out, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 60
        while "the app is at" not in log.read_text(errors="replace"):
            assert process.poll() is None, log.read_text(errors="replace")
            assert time.monotonic() < deadline, log.read_text(errors="replace")
            time.sleep(0.5)
        url = log.read_text(errors="replace").split("the app is at ")[1].split(";")[0]
        with urllib.request.urlopen(f"{url}/api/app", timeout=10) as response:
            assert json.load(response)["spec"]["title"] == "Pack the bag"
        with urllib.request.urlopen(url, timeout=10) as response:
            assert b'<div id="root">' in response.read()
        post = urllib.request.Request(f"{url}/api/app/cases", method="POST")
        with urllib.request.urlopen(post, timeout=10) as response:
            case = json.load(response)["id"]
        solve = urllib.request.Request(
            f"{url}/api/app/cases/{case}/solve",
            data=b'{"parameters": {}}',
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(solve, timeout=60).close()
        while True:
            with urllib.request.urlopen(f"{url}/api/app/cases/{case}", timeout=10) as response:
                status = json.load(response)["status"]
            if status != "solving":
                break
            assert time.monotonic() < deadline + 60
            time.sleep(0.5)
        assert status == "solved"
        assert (tmp_path / "user" / ".optopus-studio" / "apps").is_dir()
    finally:
        if system.windows:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True)
        else:
            process.terminate()
        process.wait(timeout=30)
    sdk = [str(system.python(root / "python")), "-c", "import claude_agent_sdk"]
    assert subprocess.run(sdk, capture_output=True).returncode != 0
