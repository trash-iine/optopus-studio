"""The agent on Codex: a ``codex app-server`` per session, spoken to as JSON-RPC.

The studio speaks to it over its stdin and stdout, with the studio's tools as dynamic tools
(docs/adr/0012). Codex calls a dynamic tool by asking the client (``item/tool/call``), so the tools
run here, in the studio's process, as they do for Claude. Its own tools (shell, apply_patch, MCP,
images, plugins) are turned off with ``-c`` overrides, and the thread runs read-only with no
approvals; a request for one is answered with an error. Its web search is the one exception: it is
live in a project whose ``web_search`` switch is on, and disabled otherwise (docs/adr/0016).

Authentication is the Codex login (``codex login``, kept in ``$CODEX_HOME``). The app-server starts
without ``OPENAI_API_KEY`` and ``CODEX_API_KEY``, so an exported key is not used instead.

The models to choose from are the ones the app-server lists (``model/list``), so a model Codex adds
is offered without a change here.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import importlib.metadata
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from collections import deque
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

from optopus_studio.agent import (
    SYSTEM_PROMPT,
    AgentError,
    AgentEvent,
    SessionLost,
    ToolSpec,
    TurnResult,
    text_result,
    tool_activity,
)
from optopus_studio.protocol import AssistantDelta, AssistantText, ModelChoice

log = logging.getLogger(__name__)

# The release the studio was built and checked against; dynamic tools are an experimental part
# of the app-server protocol, so older ones may lack what it needs.
MIN_VERSION = (0, 153, 0)
CREDENTIAL_VARIABLES = ("OPENAI_API_KEY", "CODEX_API_KEY")
# Codex's own tools and the instructions that come with them, none of which the agent may use.
FEATURES_OFF = (
    "shell_tool",
    "unified_exec",
    "view_image",
    "apps",
    "plugins",
    "multi_agent",
    "image_generation",
    "browser_use",
    "computer_use",
    "memories",
    "sleep_tool",
    "goals",
    "tool_suggest",
    "skill_search",
)
SETTINGS = (
    "skills.include_instructions=false",
    "skills.bundled.enabled=false",
    "project_doc_max_bytes=0",
    "include_permissions_instructions=false",
    "include_environment_context=false",
    "include_apps_instructions=false",
    "include_collaboration_mode_instructions=false",
)
LINE_LIMIT = 64 * 1024 * 1024
UNSUPPORTED = "optopus-studio does not offer this; ask the user in your reply instead"


def codex_binary() -> str | None:
    """Finds the Codex CLI: ``OPTOPUS_STUDIO_CODEX``, or ``codex`` on the PATH.

    Returns:
        The executable's path, or None when there is none.
    """
    return shutil.which(os.environ.get("OPTOPUS_STUDIO_CODEX") or "codex")


def codex_home() -> Path:
    """Codex's home: ``CODEX_HOME``, or ``~/.codex``.

    Returns:
        The directory's path.
    """
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


@functools.cache
def version_of(binary: str) -> tuple[int, ...] | str:
    """``codex --version`` as numbers, or why it could not be read.

    Args:
        binary: The Codex executable.

    Returns:
        The version's numbers, or the reason as text.
    """
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"`{binary} --version` failed: {exc}"
    found = re.search(r"(\d+)\.(\d+)\.(\d+)", out.stdout)
    if found is None:
        return f"`{binary} --version` printed no version: {out.stdout or out.stderr}".strip()
    return tuple(int(part) for part in found.groups())


def codex_unavailable() -> str | None:
    """Why the agent cannot run on Codex here, or None when it can.

    Returns:
        The reason, or None.
    """
    binary = codex_binary()
    if binary is None:
        named = os.environ.get("OPTOPUS_STUDIO_CODEX")
        if named:
            return f"OPTOPUS_STUDIO_CODEX={named} is not an executable"
        return "Codex is not installed: see https://developers.openai.com/codex/cli"
    version = version_of(binary)
    if isinstance(version, str):
        return version
    if version < MIN_VERSION:
        found, need = (".".join(map(str, v)) for v in (version, MIN_VERSION))
        return f"Codex {found} is too old, the studio needs {need} or later: run `codex update`"
    return None


def configured_mcp_servers(home: Path) -> list[str]:
    """The MCP servers Codex's config names.

    Args:
        home: Codex's home, which holds ``config.toml``.

    Returns:
        The servers' names; empty when the config cannot be read.
    """
    try:
        config = tomllib.loads((home / "config.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return []
    servers = config.get("mcp_servers")
    return list(servers) if isinstance(servers, dict) else []


def config_overrides(home: Path, web: bool = False) -> list[str]:
    """The ``-c`` overrides: Codex's own tools off, and the MCP servers of its config too.

    Its web search is on when the project lets the agent search the web (docs/adr/0016).

    Args:
        home: Codex's home, whose MCP servers are turned off.
        web: Whether Codex's web search is on.

    Returns:
        The overrides, each a ``key=value``.
    """
    overrides = [f"features.{name}=false" for name in FEATURES_OFF] + list(SETTINGS)
    overrides.append(f'web_search="{"live" if web else "disabled"}"')
    overrides += [
        f"mcp_servers.{json.dumps(n)}.enabled=false" for n in configured_mcp_servers(home)
    ]
    return overrides


def dynamic_tool(spec: ToolSpec) -> dict[str, Any]:
    """A studio tool as a Codex dynamic tool.

    Args:
        spec: The tool.

    Returns:
        The tool's definition for ``thread/start``.
    """
    return {
        "type": "function",
        "name": spec.name,
        "description": spec.description,
        "inputSchema": spec.input_schema,
    }


def thread_params(cwd: Path, model: str | None = None) -> dict[str, Any]:
    """The parameters a thread starts or resumes with: the system prompt, read-only, no approvals.

    Args:
        cwd: The project's directory.
        model: The model the project chose, if any.

    Returns:
        The parameters, with the project's model, else ``OPTOPUS_STUDIO_CODEX_MODEL``, when there
        is one.
    """
    params: dict[str, Any] = {
        "baseInstructions": SYSTEM_PROMPT,
        "cwd": str(cwd),
        "sandbox": "read-only",
        "approvalPolicy": "never",
    }
    if model := model or os.environ.get("OPTOPUS_STUDIO_CODEX_MODEL"):
        params["model"] = model
    return params


def studio_version() -> str:
    """The installed studio's version, which the app-server is told.

    Returns:
        The version, or "0" when the studio is not installed as a package.
    """
    try:
        return importlib.metadata.version("optopus-studio")
    except importlib.metadata.PackageNotFoundError:
        return "0"


class RpcError(Exception):
    """An error the app-server answered a request with."""


class CodexBackend:
    """The agent's session on Codex: one app-server and its thread."""

    def __init__(
        self,
        specs: list[ToolSpec],
        cwd: Path,
        resume: str | None,
        web: bool = False,
        model: str | None = None,
        effort: str | None = None,
    ):
        """Prepares a session; ``open`` starts it.

        Args:
            specs: The studio's tools, which Codex gets as dynamic tools.
            cwd: The project's directory.
            resume: The thread to resume, if any.
            web: Whether Codex's web search is on (docs/adr/0016).
            model: The model the project chose, if any.
            effort: The reasoning effort the project chose, if any; each turn asks for it.
        """
        self.specs = {spec.name: spec for spec in specs}
        self.cwd = cwd
        self.web = web
        self.model = model
        self.effort = effort
        self.thread_id = resume
        self.process: asyncio.subprocess.Process | None = None
        self.pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.next_id = 0
        self.events: asyncio.Queue[AgentEvent | Exception] = asyncio.Queue()
        self.tasks: set[asyncio.Task[None]] = set()
        self.stderr: deque[str] = deque(maxlen=20)
        self.turn_id: str | None = None
        self.turn_error: str | None = None

    async def open(self) -> None:
        """Starts the app-server, checks the login, and starts or resumes the thread.

        Raises:
            AgentError: Codex is missing, too old, or not signed in.
            SessionLost: The thread to resume is gone.
        """
        await self.start()
        account = await self.request("account/read", {})
        if account.get("account") is None and account.get("requiresOpenaiAuth", True):
            raise AgentError(
                "Codex is not signed in: run `codex login` in a terminal, then send the message "
                "again"
            )
        params = thread_params(self.cwd, self.model)
        if self.thread_id:
            try:
                await self.request(
                    "thread/resume", {**params, "threadId": self.thread_id, "excludeTurns": True}
                )
            except RpcError as exc:
                raise SessionLost(f"the Codex session cannot be resumed: {exc}") from exc
        else:
            started = await self.request(
                "thread/start",
                {**params, "dynamicTools": [dynamic_tool(s) for s in self.specs.values()]},
            )
            self.thread_id = started["thread"]["id"]

    async def start(self) -> None:
        """Starts the app-server and introduces the studio to it.

        Raises:
            AgentError: Codex is missing or too old.
        """
        reason = codex_unavailable()
        binary = codex_binary()
        if reason or binary is None:
            raise AgentError(reason or "Codex is not installed")
        env = {k: v for k, v in os.environ.items() if k not in CREDENTIAL_VARIABLES}
        overrides = [arg for o in config_overrides(codex_home(), self.web) for arg in ("-c", o)]
        self.process = await asyncio.create_subprocess_exec(
            binary,
            "app-server",
            *overrides,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=self.cwd,
            limit=LINE_LIMIT,
        )
        self.spawn(self.read())
        self.spawn(self.read_stderr())
        await self.request(
            "initialize",
            {
                "clientInfo": {"name": "optopus-studio", "version": studio_version()},
                "capabilities": {"experimentalApi": True},
            },
        )
        await self.send({"method": "initialized"})

    async def close(self) -> None:
        """Stops the app-server and the tasks that read it."""
        for task in list(self.tasks):
            task.cancel()
        if self.process and self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 5)
            except TimeoutError:
                self.process.kill()
                await self.process.wait()

    async def interrupt(self) -> None:
        """Stops the turn in progress, if there is one."""
        if self.turn_id:
            await self.request(
                "turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id}
            )

    async def turn(self, text: str, images: Sequence[Path] = ()) -> AsyncIterator[AgentEvent]:
        """Sends the user's message and streams the turn.

        Args:
            text: The user's message.
            images: The images to show Codex with it; the app-server reads them from disk.

        Yields:
            What the chat shows of the turn, ending with the turn's result.

        Raises:
            AgentError: The app-server stopped during the turn.
        """
        # What a late notification left behind belongs to no turn; that Codex stopped still does.
        for _ in range(self.events.qsize()):
            event = self.events.get_nowait()
            self.events.task_done()
            if isinstance(event, Exception):
                self.events.put_nowait(event)
        self.turn_error = None
        shown = [{"type": "localImage", "path": str(path.resolve())} for path in images]
        params: dict[str, Any] = {
            "threadId": self.thread_id,
            "input": [*shown, {"type": "text", "text": text}],
        }
        if self.effort:
            params["effort"] = self.effort
        started = await self.request("turn/start", params)
        self.turn_id = started["turn"]["id"]
        try:
            while True:
                event = await self.events.get()
                try:
                    if isinstance(event, Exception):
                        raise event
                    yield event
                finally:
                    self.events.task_done()
                if isinstance(event, TurnResult):
                    return
        finally:
            self.turn_id = None

    # --- JSON-RPC ------------------------------------------------------------------------------

    def spawn(self, coroutine: Any) -> None:
        """Runs a coroutine as a task the session keeps until it is done or the session closes.

        Args:
            coroutine: The coroutine.
        """
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def send(self, message: dict[str, Any]) -> None:
        """Writes one JSON-RPC message to the app-server.

        Args:
            message: The message.
        """
        assert self.process is not None
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        await self.process.stdin.drain()

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Sends a JSON-RPC request and waits for its answer.

        Args:
            method: The request's method.
            params: The request's parameters.

        Returns:
            The answer's result.

        Raises:
            RpcError: The app-server answered with an error.
            AgentError: The app-server stopped before answering.
        """
        self.next_id += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.pending[self.next_id] = future
        await self.send({"id": self.next_id, "method": method, "params": params})
        return await future

    async def read(self) -> None:
        """Reads the app-server's messages until it stops, and reports that it did."""
        assert self.process is not None
        assert self.process.stdout is not None
        try:
            async for line in self.process.stdout:
                message = json.loads(line)
                if "method" not in message:
                    self.resolve(message)
                elif "id" in message:
                    self.spawn(self.answer(message))
                else:
                    self.notice(message["method"], message.get("params") or {})
        except Exception as exc:
            log.exception("reading codex app-server failed")
            self.stopped(AgentError(f"the agent stopped: {exc}"))
            return
        tail = "\n".join(self.stderr)
        self.stopped(AgentError(f"Codex stopped{': ' + tail if tail else ''}"))

    async def read_stderr(self) -> None:
        """Keeps the tail of the app-server's stderr, for when it stops."""
        assert self.process is not None
        assert self.process.stderr is not None
        async for line in self.process.stderr:
            text = line.decode(errors="replace").rstrip()
            self.stderr.append(text)
            log.debug("codex: %s", text)

    def stopped(self, error: AgentError) -> None:
        """Fails the waiting requests, and the turn, with the reason the app-server stopped.

        Args:
            error: Why it stopped.
        """
        for future in self.pending.values():
            if not future.done():
                future.set_exception(error)
        self.pending.clear()
        self.events.put_nowait(error)

    def resolve(self, message: dict[str, Any]) -> None:
        """Hands an answer to the request waiting for it.

        Args:
            message: The answer.
        """
        future = self.pending.pop(message.get("id"), None)  # type: ignore[arg-type]
        if future is None or future.done():
            return
        if "error" in message:
            future.set_exception(RpcError(message["error"].get("message", "error")))
        else:
            future.set_result(message.get("result") or {})

    def notice(self, method: str, params: dict[str, Any]) -> None:
        """Turns a notification about this thread into what the chat shows.

        Args:
            method: The notification's method.
            params: The notification's parameters.
        """
        if params.get("threadId") != self.thread_id:
            return
        if method == "item/agentMessage/delta":
            self.events.put_nowait(AssistantDelta(text=params["delta"]))
        elif method == "item/completed":
            item = params.get("item") or {}
            if item.get("type") == "agentMessage" and (item.get("text") or "").strip():
                self.events.put_nowait(AssistantText(text=item["text"]))
            elif item.get("type") == "webSearch":
                self.events.put_nowait(tool_activity("web_search", {"query": item.get("query")}))
        elif method == "error" and not params.get("willRetry"):
            self.turn_error = (params.get("error") or {}).get("message")
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            error = None
            if turn.get("status") == "failed":
                error = (turn.get("error") or {}).get("message") or self.turn_error or "failed"
            self.events.put_nowait(TurnResult(session_id=self.thread_id, error=error))

    async def shown(self, content: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """A tool's answer as the app-server takes it, with its images shown to the model.

        The images go into the turn as the user's input. A dynamic tool may answer with images,
        but a model in code mode calls it from JavaScript, where one is only a long text.

        Args:
            content: The answer's blocks, in MCP's form.

        Returns:
            The items to answer the call with. They hold the images only when the turn did not
            take them.
        """
        items = [{"type": "inputText", "text": b["text"]} for b in content if b["type"] == "text"]
        images = [data_url(block) for block in content if block["type"] == "image"]
        if not images:
            return items
        try:
            await self.request(
                "turn/steer",
                {
                    "threadId": self.thread_id,
                    "expectedTurnId": self.turn_id,
                    "input": [{"type": "image", "url": url} for url in images],
                },
            )
        except RpcError as exc:
            log.warning("codex took no image into the turn: %s", exc)
            return items + [{"type": "inputImage", "imageUrl": url} for url in images]
        return [*items, {"type": "inputText", "text": "The image follows as the next message."}]

    async def answer(self, message: dict[str, Any]) -> None:
        """Answers a request from the app-server: runs a studio tool, or refuses anything else.

        Args:
            message: The request.
        """
        method, params = message["method"], message.get("params") or {}
        if method != "item/tool/call":
            await self.send(
                {"id": message["id"], "error": {"code": -32601, "message": UNSUPPORTED}}
            )
            return
        name, args = params.get("tool", ""), params.get("arguments") or {}
        spec = self.specs.get(name)
        if spec is None:
            result = text_result(f"no tool {name!r}", is_error=True)
        else:
            self.events.put_nowait(tool_activity(name, args))
            # The chat shows the call before what it does (FilesChanged, a solve) reaches the GUI,
            # as with Claude; a call outside a turn is not held up by it.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.events.join(), 5 if self.turn_id else 0)
            try:
                result = await spec.call(args)
            except Exception as exc:
                log.exception("tool %s failed", name)
                result = text_result(f"{name} failed: {exc}", is_error=True)
        with contextlib.suppress(ConnectionError):
            await self.send(
                {
                    "id": message["id"],
                    "result": {
                        "contentItems": await self.shown(result["content"]),
                        "success": not result.get("is_error", False),
                    },
                }
            )


def data_url(image: dict[str, Any]) -> str:
    """An image of a tool's answer as a data URL.

    Args:
        image: The image's block, in MCP's form.

    Returns:
        The URL.
    """
    return f"data:{image['mimeType']};base64,{image['data']}"


async def list_models() -> list[ModelChoice]:
    """The models Codex offers, as its app-server lists them, without the hidden ones.

    Returns:
        The models, in the app-server's order.

    Raises:
        AgentError: Codex is missing or too old, or stopped before answering.
        RpcError: The app-server refused to list them.
    """
    entries: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as cwd:
        backend = CodexBackend([], Path(cwd), None)
        try:
            await backend.start()
            cursor = None
            while True:
                page = await backend.request("model/list", {"cursor": cursor} if cursor else {})
                entries += page.get("data") or []
                cursor = page.get("nextCursor")
                if not cursor:
                    break
        finally:
            await backend.close()
    default = os.environ.get("OPTOPUS_STUDIO_CODEX_MODEL")
    return [model_choice(e, default) for e in entries if not e.get("hidden")]


def model_choice(entry: dict[str, Any], default: str | None) -> ModelChoice:
    """One entry of the app-server's list of models, as the studio offers it.

    Args:
        entry: The entry: ``model``, ``displayName``, ``description``, ``isDefault``,
            ``supportedReasoningEfforts``, ``defaultReasoningEffort`` and ``inputModalities``,
            which an older list leaves out for a model that reads text and images.
        default: ``OPTOPUS_STUDIO_CODEX_MODEL``, which replaces Codex's default, if set.

    Returns:
        The model.
    """
    model = entry["model"]
    efforts = [e["reasoningEffort"] for e in entry.get("supportedReasoningEfforts") or []]
    return ModelChoice(
        id=model,
        name=entry.get("displayName") or model,
        description=entry.get("description") or None,
        efforts=efforts,
        default_effort=entry.get("defaultReasoningEffort") or None,
        is_default=model == default if default else bool(entry.get("isDefault")),
        images="image" in entry.get("inputModalities", ["image"]),
    )
