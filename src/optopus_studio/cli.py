"""``optopus-studio``: start the studio on localhost, run a packaged app, or build its image.

``optopus-studio app <package>`` runs a packaged app instead of the studio, and ``optopus-studio
image <package>`` builds the app's Docker image.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import socket
import sys
from pathlib import Path

# The agent on Claude signs in with Claude Code's login. An exported key would take precedence in
# the Claude Code CLI the SDK starts, so drop it before anything reads the environment. (The agent
# on Codex starts its app-server without OpenAI's keys: agent_codex.py.)
CREDENTIAL_VARIABLES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
# The port an app serves on unless told otherwise.
APP_PORT = 8766
# The systems `bundle --os` takes (bundle.SYSTEMS), here so --help needs no import.
SYSTEM_NAMES = ("windows", "macos", "linux")


def use_claude_code_login() -> list[str]:
    """Drops the Anthropic credentials from the environment, so the agent uses Claude Code's login.

    Returns:
        The names of the variables that were set and are now dropped.
    """
    return [name for name in CREDENTIAL_VARIABLES if os.environ.pop(name, None) is not None]


def main() -> None:
    """Parses the command line and runs the studio, an app, or an image build."""
    parser = argparse.ArgumentParser(description="Chat-driven optimization studio on optopus.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--reload", action="store_true", help="restart on source changes")
    parser.add_argument(
        "--agent",
        choices=("claude", "codex"),
        help="the agent a new project starts on (each project can switch in the chat); the "
        "first available by default",
    )
    commands = parser.add_subparsers(dest="command")
    run_app = commands.add_parser(
        "app", help="run a packaged app, without the agent (docs/adr/0009)"
    )
    run_app.add_argument(
        "package",
        type=Path,
        help="a zip the studio's Package button made, or the folder it unpacked into",
    )
    run_app.add_argument("--host", default="127.0.0.1")
    run_app.add_argument("--port", type=int, help=f"the port to serve on; {APP_PORT} by default")
    run_app.add_argument(
        "--open",
        action="store_true",
        help="open the app in the browser once it serves; another port when the default is taken",
    )
    checks = run_app.add_mutually_exclusive_group()
    checks.add_argument(
        "--prepare",
        action="store_true",
        help="check the package and build its Rust port, then exit",
    )
    checks.add_argument(
        "--self-test", action="store_true", help="solve the packaged data once, then exit"
    )
    image = commands.add_parser(
        "image", help="build a packaged app's Docker image, to hand over (docs/adr/0010)"
    )
    image.add_argument(
        "package",
        type=Path,
        help="a zip the studio's Package button made, or the folder it unpacked into",
    )
    image.add_argument("--tag", help="the image's tag; optopus-app-<project>:r<rev> by default")
    image.add_argument("--platform", help="the platform to build for; linux/amd64 by default")
    image.add_argument("--save", type=Path, help="also write the image to this tar file")
    image.add_argument(
        "--no-test", action="store_true", help="skip solving the packaged data in the image"
    )
    bundle = commands.add_parser(
        "bundle",
        help="build a packaged app into a folder for Windows, macOS or Linux that runs without "
        "Docker (docs/adr/0024)",
    )
    bundle.add_argument(
        "package",
        type=Path,
        help="a zip the studio's Package button made, or the folder it unpacked into",
    )
    bundle.add_argument(
        "--os",
        dest="systems",
        action="append",
        choices=(*SYSTEM_NAMES, "all"),
        required=True,
        help="the system to build for; repeat it, or give all",
    )
    bundle.add_argument(
        "--runtime", type=Path, help="a runtime's tar.gz to use, as `runtime` builds it"
    )
    bundle.add_argument(
        "--output", type=Path, default=Path(), help="the folder to write the archives to"
    )
    bundle.add_argument(
        "--no-test", action="store_true", help="skip solving the packaged data in the bundle"
    )
    runtime = commands.add_parser(
        "runtime",
        help="build the Python runtime a bundle for this system runs on, as CI publishes it",
    )
    runtime.add_argument(
        "--output", type=Path, default=Path(), help="the folder to write the tar.gz to"
    )
    runtime.add_argument(
        "--name", action="store_true", help="only print the file name the runtime would have"
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # Before uvicorn: CI builds a runtime with nothing of the studio's dependencies installed.
    if args.command == "runtime":
        build_runtime(parser, args)
        return
    if args.command == "bundle":
        build_bundles(parser, args)
        return
    import uvicorn

    if args.command == "image":
        build_image(parser, args)
        return
    if args.command == "app":
        if args.prepare or args.self_test:
            check_app(parser, args.package, args.self_test)
            return
        from optopus_studio.appserver import create_app
        from optopus_studio.projects import ProjectError

        try:
            server = create_app(args.package)
        except (OSError, ProjectError) as exc:
            parser.error(f"cannot open {args.package}: {exc}")
        if args.open:
            serve_and_open(parser, server, args.host, args.port)
        else:
            uvicorn.run(server, host=args.host, port=args.port or APP_PORT)
        return

    from optopus_studio.agent import agent_choices

    if args.agent:
        os.environ["OPTOPUS_STUDIO_AGENT"] = args.agent
    choices = {c.name: c for c in agent_choices()}
    named = os.environ.get("OPTOPUS_STUDIO_AGENT")
    if named and named not in choices:
        parser.error(f"OPTOPUS_STUDIO_AGENT={named}: expected one of {', '.join(choices)}")
    if named and not choices[named].available:
        parser.error(f"the agent cannot run on {named}: {choices[named].reason}")
    if not any(c.available for c in choices.values()):
        reasons = "; ".join(f"{c.name}: {c.reason}" for c in choices.values())
        parser.error(f"the studio needs an agent, and none can run here ({reasons})")

    dropped = use_claude_code_login()
    if dropped:
        names = ", ".join(dropped)
        logging.info("ignoring %s; the agent on Claude uses the Claude Code login", names)
    uvicorn.run("optopus_studio.app:app", host=args.host, port=args.port, reload=args.reload)


def bind(host: str, port: int | None) -> socket.socket:
    """A socket listening on ``port``, or, when none is given and the default is taken, on any.

    Args:
        host: The address to listen on.
        port: The port asked for; ``APP_PORT``, or a free one, when None.

    Returns:
        The bound socket.

    Raises:
        OSError: The port asked for is taken.
    """
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    for candidate in [port] if port is not None else [APP_PORT, 0]:
        sock = socket.socket(family, socket.SOCK_STREAM)
        # On Windows the option would let another server take a port in use.
        if sys.platform != "win32":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, candidate))
        except OSError:
            sock.close()
            if candidate != 0 and port is None:
                continue
            raise
        return sock
    raise OSError("no port to bind")  # pragma: no cover


def serve_and_open(parser: argparse.ArgumentParser, server, host: str, port: int | None) -> None:
    """Serves an app and opens it in the browser once it is ready, as a bundle starts it.

    Args:
        parser: The command line's parser, to exit through.
        server: The app's ASGI application.
        host: The address to listen on.
        port: The port asked for; ``APP_PORT``, or a free one when that is taken, when None.
    """
    import threading
    import time
    import webbrowser

    import uvicorn

    try:
        sock = bind(host, port)
    except OSError as exc:
        parser.error(f"cannot listen on {host}:{port}: {exc}")
    shown = f"[{host}]" if ":" in host else host
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else shown}:{sock.getsockname()[1]}"
    uvicorn_server = uvicorn.Server(uvicorn.Config(server))

    def open_when_ready() -> None:
        """Waits for the server to start, then opens its page."""
        while not uvicorn_server.started:
            if uvicorn_server.should_exit:
                return
            time.sleep(0.1)
        print(f"the app is at {url}; close this window or press Ctrl+C to stop it", flush=True)
        webbrowser.open(url)

    threading.Thread(target=open_when_ready, daemon=True).start()
    uvicorn_server.run(sockets=[sock])


def check_app(parser: argparse.ArgumentParser, package: Path, self_test: bool) -> None:
    """What an app's image runs while it is built (docker/app.Dockerfile).

    Opens the package, then builds its Rust port or, with ``self_test``, solves its packaged data
    once. Exits with status 1 when the package cannot be opened or solved.

    Args:
        parser: The command line's parser, to exit through.
        package: The package's zip, or the folder it unpacked into.
        self_test: Whether to solve the packaged data instead of only building the port.
    """
    from optopus_studio.apps import App
    from optopus_studio.projects import ProjectError

    try:
        app = App.open_package(package)
        if self_test:
            summary = asyncio.run(app.self_test())
            best = summary.runs[summary.best_run].best_objective if summary.runs else None
            print(f"{app.spec.title}: the packaged data solves (best objective {best})")
        else:
            binary = asyncio.run(app.prebuild())
            print(f"{app.spec.title}: ready" + (f", Rust port at {binary}" if binary else ""))
    except (OSError, ProjectError) as exc:
        parser.exit(1, f"{package}: {exc}\n")


def build_image(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Builds a packaged app's Docker image and says how to run it.

    Exits with status 1 when the image cannot be built.

    Args:
        parser: The command line's parser, to exit through.
        args: The parsed arguments of ``optopus-studio image``.
    """
    from optopus_studio.image import DEFAULT_PLATFORM, build_image, run_command
    from optopus_studio.projects import ProjectError

    try:
        tag = build_image(
            args.package,
            tag=args.tag,
            platform=args.platform or DEFAULT_PLATFORM,
            save=args.save,
            test=not args.no_test,
        )
    except (OSError, ProjectError) as exc:
        parser.exit(1, f"{args.package}: {exc}\n")
    steps = [f"docker load -i {args.save.name}"] if args.save else []
    steps += [run_command(tag), "then open http://127.0.0.1:8766"]
    print(f"built {tag}" + (f" and saved it to {args.save}" if args.save else ""))
    print("whoever runs it:\n" + "\n".join(f"  {step}" for step in steps))


def build_bundles(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Builds a packaged app's bundle for each system asked for, and says what was built.

    Exits with status 1 when a bundle cannot be built.

    Args:
        parser: The command line's parser, to exit through.
        args: The parsed arguments of ``optopus-studio bundle``.
    """
    from optopus_studio.bundle import SYSTEMS, BundleError, build_bundle, describe

    names = list(SYSTEMS) if "all" in args.systems else list(dict.fromkeys(args.systems))
    if args.runtime and len(names) > 1:
        parser.error("--runtime is for one system; give --os once")
    for name in names:
        try:
            built = build_bundle(
                args.package, SYSTEMS[name], args.output, args.runtime, not args.no_test
            )
        except BundleError as exc:
            parser.exit(1, f"{name}: {exc}\n")
        print(describe(built), flush=True)


def build_runtime(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Builds the runtime of this system, or prints its file name.

    Exits with status 1 when the runtime cannot be built.

    Args:
        parser: The command line's parser, to exit through.
        args: The parsed arguments of ``optopus-studio runtime``.
    """
    from optopus_studio import bundle

    system = bundle.this_system()
    if system is None:
        parser.exit(1, "bundles are not built for this system\n")
    if args.name:
        print(bundle.runtime_name(system, bundle.runtime_key()))
        return
    try:
        print(bundle.build_runtime(args.output))
    except bundle.BundleError as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
