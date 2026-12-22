# 0024. Bundle a packaged app for each operating system

- Status: Accepted
- Date: 2026-12-22
- Supplements: 0010

## Context

A packaged app reaches a customer as a Docker image (ADR 0010), so the customer needs Docker,
which not every customer can install. A customer should also be able to unpack a folder for
their own system and double-click it.

ADR 0010 turned down an executable per operating system for two reasons. Executables need a build
for each system, and they do not fit the worker and viewer subprocesses, which run `python -m`.
A relocatable Python fixes the second reason: python-build-standalone, which uv installs, runs
from any folder, so `sys.executable -m optopus_studio.worker` works inside a bundle as it does
in a checkout. Two parts of a bundle are native and need a build for each system. One is optopus,
which is built from a pinned commit (ADR 0008); optopus-py's releases have no wheel for Windows
and lag the commit. The other is a project's Rust port.

This repository is public. A customer's model must not pass through its CI.

## Options

1. One executable per system (PyInstaller or Nuitka), built on that system.
2. A folder per system: a relocatable Python with the app's dependencies, the studio's code, the
   package, the port and a launcher script. The part that needs a build for each system is
   built by CI and holds nothing of a customer. The rest is put together on the developer's
   machine.
3. A native installer per system (MSI, a signed `.app` in a DMG, AppImage).

## Decision

Option 2.

- **Runtime.** `optopus-studio runtime` installs CPython `PYTHON_VERSION` with `uv python
  install` and installs the dependencies of `uv.lock` into it, from `uv export
  --no-default-groups`, so the runtime has no Agent SDK. It is named by a hash of `uv.lock`, the
  Python version and `RUNTIME_FORMAT`. `.github/workflows/runtime.yml` builds one for each
  system when these change on `main` and publishes it on the release `runtimes`. The Linux
  runtime is built in a `manylinux_2_28` container, and macOS's for macOS 11 and later.
- **Bundle.** `optopus-studio bundle <package> --os windows|macos|linux|all` takes the runtime in
  this order: `--runtime`, one kept under `<home>/runtimes/`, one from the release (checked
  against the digest GitHub gives), or, for the system it runs on, one built there. It adds the
  checkout's `src/`, built frontend and `workers/rust`, at the paths the code finds them, as the
  image does. A runtime therefore changes only with the dependencies, and a fix to the studio
  reaches the next bundle without a new runtime.
- **Rust port.** It is built on the developer's machine, for the bundle's system: with cargo for
  macOS, and with cargo-zigbuild (through uv) for Windows (`x86_64-pc-windows-gnu`) and Linux
  (glibc 2.28). `rust.build` names the binary by the same hash as before, with `.exe` on
  Windows, so the bundle runs it without cargo.
- **Launcher.** `start.cmd`, `start.command` or `start.sh` sets `PYTHONPATH`, `PYTHONUTF8`
  (Windows reads text in the system's code page otherwise) and `OPTOPUS_APP_IMAGE` to the
  bundle's name, which an exported case carries. It then runs `optopus-studio app package.zip
  --open`, which opens the browser when the app is ready and takes a free port when 8766 is in
  use. Cases stay in `~/.optopus-studio/apps/`, outside the bundle, so a newer bundle finds them.
- **Checks.** A bundle for the system it is built on solves the packaged data with its own
  Python before it is archived. A bundle for another system is reported as untested. CI builds
  and runs a bundle on all three systems (`pytest -m bundle`).
- **Not signed.** The bundle's README tells the customer how to allow it: the Unblock box on
  Windows, and on macOS one `xattr` command run by the customer. The launcher does not remove
  these marks itself.
- Windows x64, macOS on Apple Silicon and Linux x64 are built. Intel Macs and ARM Linux use the
  Docker image.

An executable (option 1) still needs a machine for each system to build it on. It also unpacks
itself on every start and would need its own way to start the worker and viewer. An installer
(option 3) needs the tools of each system and, to avoid warnings, certificates. A folder can
become an installer later without changing what is in it.

## Consequences

- A developer on macOS builds the three bundles. The ports need `rustup target add` for Windows
  and Linux, and the error says so.
- A bundle for Windows or Linux can be built only once `runtime.yml` has published a runtime for
  the current `uv.lock`, so a dependency change merged to `main` comes before bundles that need
  it. A branch that changes `uv.lock` builds a runtime with `optopus-studio runtime` on each
  system and passes it with `--runtime`.
- A bundle is about 40 MB packed and 110 MB unpacked.
- A model's own bundle has not run on another system until someone starts it there. CI tests the
  runtime and the launcher, not every model.
- The customer sees a warning the first time unless the bundles are signed. Signing can be added
  to `build_bundle` later.
