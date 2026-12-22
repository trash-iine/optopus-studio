"""Building a project's Rust port (``rust/main.rs``) into a solver worker.

The port is one file; the studio wraps it in a crate that depends on ``workers/rust``
(``optopus-studio-worker``), builds it with cargo, and keeps the binary under a hash of
everything that went into it. A revision's port is therefore built once, and switching back to
an earlier revision costs nothing. All builds share one target directory, so optopus itself is
compiled only the first time.

A port can also be built for another platform (``Target``), for an app's bundle (docs/adr/0024):
for macOS with cargo itself, for Windows and Linux with cargo-zigbuild, which uv runs.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from optopus_studio.projects import studio_home

WORKER_LIB = Path(__file__).resolve().parents[2] / "workers" / "rust"
RUST_FILE = "rust/main.rs"
BUILD_LOG_LIMIT = 8000

# Release code, but compiled for a quick turnaround: a port is rebuilt inside a chat turn.
CARGO_TOML = """\
[package]
name = "studio-model"
version = "0.1.0"
edition = "2024"
publish = false

[dependencies]
optopus-studio-worker = {{ path = "{lib}" }}

[profile.release]
opt-level = 3
codegen-units = 16
incremental = true
"""

_lock = asyncio.Lock()


@dataclass(frozen=True)
class Target:
    """A platform to build a port for, other than the one the studio runs on.

    Attributes:
        triple: rustc's name of the platform, as ``rustup target add`` takes it.
        windows: Whether its binaries end in ``.exe``.
        zig: cargo-zigbuild's name of the platform when cargo alone cannot link for it, with a
            glibc version for Linux; None to build with cargo.
    """

    triple: str
    windows: bool = False
    zig: str | None = None


@dataclass
class Build:
    """The outcome of building a port.

    Attributes:
        binary: The worker binary, or None when the build failed.
        log: The tail of cargo's output.
        seconds: How long the build took.
        cached: Whether an identical port had been built before, so nothing was built.
    """

    binary: Path | None
    log: str
    seconds: float
    cached: bool = False

    @property
    def ok(self) -> bool:
        """Whether the port built."""
        return self.binary is not None


def cargo() -> str | None:
    """Finds cargo on the PATH.

    Returns:
        cargo's path, or None when it is not installed.
    """
    return shutil.which("cargo")


def rust_dir() -> Path:
    """The directory builds go to: ``OPTOPUS_STUDIO_RUST_DIR``, or ``rust/`` in the studio's home.

    Returns:
        The directory's path.
    """
    configured = os.environ.get("OPTOPUS_STUDIO_RUST_DIR")
    return Path(configured) if configured else studio_home() / "rust"


def _fingerprint(main_rs: str) -> str:
    """A hash of everything that goes into a port's binary.

    Args:
        main_rs: The port's source.

    Returns:
        The hash's first 16 hex digits, which name the binary.
    """
    digest = hashlib.sha256()
    digest.update(CARGO_TOML.encode())
    digest.update(main_rs.encode())
    lib_files = [WORKER_LIB / "Cargo.toml", *sorted((WORKER_LIB / "src").rglob("*.rs"))]
    for path in lib_files:
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def binary_name(main_rs: str, target: Target | None = None) -> str:
    """The file name a port's binary is kept under: its hash, with ``.exe`` for Windows.

    Args:
        main_rs: The port's source.
        target: The platform it is built for; the one the studio runs on when None.

    Returns:
        The file name.
    """
    windows = target.windows if target else sys.platform == "win32"
    return _fingerprint(main_rs) + (".exe" if windows else "")


def _binary_path(main_rs: str, target: Target | None) -> Path:
    """Where a port's binary is kept: ``bin/``, or ``bin/<triple>/`` for another platform.

    Args:
        main_rs: The port's source.
        target: The platform it is built for; the one the studio runs on when None.

    Returns:
        The binary's path, whether or not it has been built.
    """
    folder = rust_dir() / "bin"
    if target is not None:
        folder = folder / target.triple
    return folder / binary_name(main_rs, target)


def cached_binary(main_rs: str, target: Target | None = None) -> Path | None:
    """The binary an identical port was built into before, if there is one.

    Args:
        main_rs: The port's source.
        target: The platform it is built for; the one the studio runs on when None.

    Returns:
        The binary's path, or None when this port has not been built.
    """
    binary = _binary_path(main_rs, target)
    return binary if binary.is_file() else None


def _cross_problem(target: Target) -> str | None:
    """Why a port cannot be built for another platform here, if it cannot.

    Args:
        target: The platform.

    Returns:
        What is missing, or None when the build can start.
    """
    rustup = shutil.which("rustup")
    if rustup is None:
        return f"building for {target.triple} needs rustup; see https://rustup.rs"
    installed = subprocess.run(
        [rustup, "target", "list", "--installed"], capture_output=True, text=True
    )
    if target.triple not in installed.stdout.split():
        triple = target.triple
        return f"the Rust target {triple} is not installed: rustup target add {triple}"
    if target.zig and shutil.which("uv") is None:
        return f"building for {target.triple} runs cargo-zigbuild through uv, which is not found"
    return None


def _cargo_command(target: Target | None) -> list[str]:
    """The command that builds the crate in the current directory, for a platform.

    Args:
        target: The platform; the one the studio runs on when None.

    Returns:
        The command's arguments.
    """
    flags = ["--release", "--quiet", "--message-format=short"]
    if target is None:
        return ["cargo", "build", *flags]
    if target.zig is None:
        return ["cargo", "build", *flags, "--target", target.triple]
    uvx = ["uv", "tool", "run", "--from", "cargo-zigbuild", "cargo-zigbuild"]
    return [*uvx, "zigbuild", *flags, "--target", target.zig]


async def build(main_rs: str, target: Target | None = None) -> Build:
    """Builds the port, or returns the binary an identical port was built into before.

    An app's image or bundle holds that binary and no cargo (docs/adr/0010, docs/adr/0024).
    Builds run one at a time.

    Args:
        main_rs: The port's source.
        target: The platform to build for; the one the studio runs on when None.

    Returns:
        The build, with its binary unless cargo is missing or the port does not compile.
    """
    key = _fingerprint(main_rs)
    binary = _binary_path(main_rs, target)
    if binary.is_file():
        return Build(binary, "", 0.0, cached=True)
    if cargo() is None:
        return Build(None, "cargo is not installed; see https://rustup.rs", 0.0)
    if target is not None:
        problem = _cross_problem(target)
        if problem:
            return Build(None, problem, 0.0)
    async with _lock:
        if binary.is_file():
            return Build(binary, "", 0.0, cached=True)
        crate = rust_dir() / "crates" / key
        (crate / "src").mkdir(parents=True, exist_ok=True)
        (crate / "Cargo.toml").write_text(CARGO_TOML.format(lib=WORKER_LIB.as_posix()))
        (crate / "src" / "main.rs").write_text(main_rs)
        target_dir = rust_dir() / "target"
        started = time.monotonic()
        process = await asyncio.create_subprocess_exec(
            *_cargo_command(target),
            cwd=crate,
            env={**os.environ, "CARGO_TARGET_DIR": str(target_dir)},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await process.communicate()
        seconds = time.monotonic() - started
        log = output.decode(errors="replace")
        if process.returncode != 0:
            return Build(None, log[-BUILD_LOG_LIMIT:], seconds)
        release = target_dir / target.triple / "release" if target else target_dir / "release"
        windows = target.windows if target else sys.platform == "win32"
        binary.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(release / ("studio-model.exe" if windows else "studio-model"), binary)
        return Build(binary, log[-BUILD_LOG_LIMIT:], seconds)
