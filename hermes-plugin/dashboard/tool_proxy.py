"""Generic lifecycle + reverse-proxy for a local tool server, meant to be dropped
into a Hermes desktop plugin's ``plugin_api.py`` (the backend half mounted at
``/api/plugins/<plugin-id>/``).

One ``ManagedTool`` instance = one local server (paragone, or any tool that
exposes an HTTP API on localhost). The React/desktop side never
talks to that server directly: it calls ``ctx.rest`` on the plugin's own
namespace, which this router forwards server-to-server via httpx. No browser
CORS, no null/opaque origin, no change needed to the wrapped tool's API or
security posture.

Reuse recipe for a new tool: write zero new proxy code, just instantiate a
new ``ManagedTool(ToolConfig(...))`` with that tool's launch command/port and
mount its ``.router``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

import httpx
from fastapi import APIRouter, HTTPException, Request, Response

log = logging.getLogger(__name__)

# ---- binary resolution, independent of the inherited PATH ----
#
# The process hosting the plugin (`hermes serve` spawned over SSH by the desktop,
# or a `systemd --user` gateway) gets a minimal PATH that lacks the bun global
# bin dir, and reads no shell rc. A tool launched by bare name (`paragone`) is
# therefore resolved against the well-known user bin dirs first, and the child
# receives an explicit PATH that contains them.
_WELL_KNOWN_BIN_DIRS: tuple[str, ...] = (
    os.path.join(os.environ.get("BUN_INSTALL") or os.path.expanduser("~/.bun"), "bin"),
    os.path.expanduser("~/.local/bin"),
    "/usr/local/bin",
    "/usr/bin",
)

_LOG_MAX_BYTES = 2 * 1024 * 1024
_LOG_KEEP_BYTES = 512 * 1024


def _search_path(extra: Sequence[str] = ()) -> str:
    """@brief PATH used to resolve and to launch a managed tool: the caller's
    extra dirs, then the well-known user bin dirs, then whatever we inherited.
    Order is preserved and duplicates dropped."""
    seen: set[str] = set()
    parts: list[str] = []
    for directory in (*extra, *_WELL_KNOWN_BIN_DIRS, *os.environ.get("PATH", "").split(os.pathsep)):
        if directory and directory not in seen:
            seen.add(directory)
            parts.append(directory)
    return os.pathsep.join(parts)


def _resolve_binary(name: str, extra: Sequence[str] = ()) -> Optional[str]:
    """@brief Absolute path of ``name``, or None. An argv[0] that is already a
    path is checked for existence rather than looked up."""
    if os.path.sep in name:
        return name if os.access(name, os.X_OK) else None
    return shutil.which(name, path=_search_path(extra))


@dataclass
class ToolConfig:
    """Everything that differs from one wrapped tool to the next."""

    id: str
    command: list[str]
    cwd: Optional[str] = None
    host: str = "127.0.0.1"
    port: int = 7331
    health_path: str = "/"
    start_timeout_s: float = 10.0
    health_interval_s: float = 0.2
    stop_timeout_s: float = 5.0
    env: Optional[dict] = None
    # Extra dirs prepended to the PATH used to resolve AND to launch the tool,
    # for a binary living somewhere the well-known list above doesn't cover.
    extra_path_dirs: tuple[str, ...] = field(default_factory=tuple)
    # Where the child's stdout+stderr go. Default:
    # $HERMES_HOME/logs/plugin-<id>.log.
    log_path: Optional[str] = None


class ManagedTool:
    """Lifecycle + reverse proxy for one local tool server.

    >>> paragone = ManagedTool(ToolConfig(
    ...     id="paragone",
    ...     command=["paragone", "--serve", "--public", "/path/to/paragone-front/public"],
    ...     cwd="/path/to/target-project",
    ...     port=7331,
    ... ))
    >>> router = paragone.router  # top-level `router` your plugin_api.py exports
    """

    def __init__(self, config: ToolConfig):
        self.config = config
        self._proc: Optional[subprocess.Popen] = None
        self._client = httpx.AsyncClient(
            base_url=f"http://{config.host}:{config.port}", timeout=30.0
        )
        self._log_fh = None
        self._last_error: Optional[dict] = None
        self.router = APIRouter()
        self._wire_routes()

    @property
    def base_url(self) -> str:
        return f"http://{self.config.host}:{self.config.port}"

    # ---- lifecycle -----------------------------------------------------

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    async def _is_healthy(self) -> bool:
        try:
            resp = await self._client.get(self.config.health_path)
            return resp.status_code < 500
        except httpx.HTTPError:
            return False

    # ---- diagnostics --------------------------------------------------

    def log_file(self) -> Path:
        """@brief Where this tool's stdout+stderr are captured."""
        if self.config.log_path:
            path = Path(self.config.log_path).expanduser()
        else:
            home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
            path = Path(home) / "logs" / f"plugin-{self.config.id}.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def log_tail(self, limit: int = 4000) -> str:
        """@brief Last ``limit`` bytes the tool wrote, decoded leniently."""
        try:
            with open(self.log_file(), "rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - limit))
                return handle.read().decode("utf-8", "replace")
        except OSError:
            return ""

    def _open_log(self):
        """@brief Append-mode handle for the child, trimmed when it grows past
        ``_LOG_MAX_BYTES`` -- a tool restarted all day must not fill the disk."""
        path = self.log_file()
        try:
            if path.exists() and path.stat().st_size > _LOG_MAX_BYTES:
                with open(path, "rb") as handle:
                    handle.seek(-_LOG_KEEP_BYTES, os.SEEK_END)
                    kept = handle.read()
                path.write_bytes(b"[... debut tronque ...]\n" + kept)
        except OSError:
            pass
        handle = open(path, "ab", buffering=0)
        handle.write(f"\n=== {self.config.id} demarrage {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n".encode())
        return handle

    def _fail(self, status: int, message: str, **fields) -> HTTPException:
        """@brief Build an HTTPException whose body says what a human needs to
        act, and record it for ``GET /_diag``.

        The desktop host surfaces the response BODY in the error it shows and
        logs (``httpStatusError(status, text)`` in electron-main), so anything
        put in ``detail`` reaches the UI -- whereas an uncaught exception only
        ever produced FastAPI's opaque "Internal Server Error".
        """
        detail = {"tool": self.config.id, "message": message, **fields}
        self._last_error = dict(detail, at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        log.error(
            "[%s] %s | %s",
            self.config.id,
            message,
            json.dumps(detail, default=str, ensure_ascii=False),
        )
        return HTTPException(status, detail)

    # ---- lifecycle (suite) ---------------------------------------------

    async def ensure_running(self) -> None:
        """Idempotent: start the tool's server if it isn't already answering.

        Every failure path raises an HTTPException carrying the argv, the
        resolved binary (or the dirs searched), the PATH actually used, the
        child's exit code and the tail of its output -- never a bare
        RuntimeError/TimeoutError, which the host could only render as a
        contentless 500.
        """
        if self.is_running() or await self._is_healthy():
            return

        argv = list(self.config.command)
        search_path = _search_path(self.config.extra_path_dirs)
        resolved = _resolve_binary(argv[0], self.config.extra_path_dirs)
        if resolved is None:
            raise self._fail(
                503,
                f"executable introuvable : « {argv[0]} ». Le process qui heberge le plugin "
                f"ne le voit dans aucun des repertoires cherches.",
                argv=argv,
                searchedIn=search_path.split(os.pathsep),
                inheritedPath=os.environ.get("PATH", ""),
                hint="installer le binaire dans l'un des repertoires cherches, "
                "ou passer extra_path_dirs=(...) a ToolConfig",
            )
        argv[0] = resolved

        env = dict(os.environ)
        env.update(self.config.env or {})
        env["PATH"] = search_path

        log.info("starting managed tool %s: %s", self.config.id, shlex.join(argv))
        self._log_fh = self._open_log()
        try:
            self._proc = subprocess.Popen(
                argv,
                cwd=self.config.cwd,
                env=env,
                stdout=self._log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            raise self._fail(
                500,
                f"le lancement de {self.config.id} a echoue : {exc}",
                argv=argv,
                cwd=self.config.cwd,
                errno=getattr(exc, "errno", None),
            ) from exc

        deadline = time.monotonic() + self.config.start_timeout_s
        while time.monotonic() < deadline:
            if await self._is_healthy():
                return
            if self._proc.poll() is not None:
                raise self._fail(
                    500,
                    f"{self.config.id} s'est arrete pendant son demarrage "
                    f"(code {self._proc.returncode}).",
                    argv=argv,
                    cwd=self.config.cwd,
                    exitCode=self._proc.returncode,
                    logPath=str(self.log_file()),
                    logTail=self.log_tail(),
                )
            await asyncio.sleep(self.config.health_interval_s)
        raise self._fail(
            504,
            f"{self.config.id} n'a pas repondu sur {self.base_url}{self.config.health_path} "
            f"en {self.config.start_timeout_s}s (le process tourne toujours).",
            argv=argv,
            cwd=self.config.cwd,
            logPath=str(self.log_file()),
            logTail=self.log_tail(),
        )

    async def stop(self) -> None:
        if self.is_running():
            proc = self._proc
            proc.terminate()
            loop = asyncio.get_event_loop()
            try:
                await loop.run_in_executor(None, lambda: proc.wait(self.config.stop_timeout_s))
            except subprocess.TimeoutExpired:
                proc.kill()
            self._proc = None
            self._close_log()
            return

        # Nothing we hold a handle to -- but something may still be listening on
        # our port (a plugin/backend reload drops `self._proc` while the real OS
        # process survives, or the user started it by hand before we ever did).
        # `ensure_running()` skips spawning when the port already answers, so a
        # later _stop would otherwise be a silent no-op. Adopt whoever owns the
        # port and terminate it directly instead of only trusting our own handle.
        if not await self._is_healthy():
            return
        pid = self._pid_listening_on_port()
        if pid is None:
            log.warning(
                "%s: port %d is healthy but no owning pid was found; cannot stop it",
                self.config.id,
                self.config.port,
            )
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + self.config.stop_timeout_s
        while time.monotonic() < deadline:
            if not await self._is_healthy():
                return
            await asyncio.sleep(self.config.health_interval_s)
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def _pid_listening_on_port(self) -> Optional[int]:
        """Find the pid bound to our configured port via `ss` (Linux-only)."""
        try:
            out = subprocess.run(
                ["ss", "-ltnp"], capture_output=True, text=True, timeout=3
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        needle = f":{self.config.port} "
        for line in out.splitlines():
            if needle not in line:
                continue
            m = re.search(r"pid=(\d+)", line)
            if m:
                return int(m.group(1))
        return None

    async def status(self) -> dict:
        return {
            "id": self.config.id,
            "running": self.is_running(),
            "healthy": await self._is_healthy(),
            "base_url": self.base_url,
            "cwd": self.config.cwd,
        }

    async def set_cwd(self, path: str, create: bool = False) -> None:
        """Switch the working directory the wrapped tool launches in (its
        "project") and restart it there. The tool reads its data (paragone's
        ``findings.db``) from its cwd at startup, and its config API cannot
        change that. ``create=True`` makes the directory first; otherwise a
        missing directory is a 404."""
        if not os.path.isabs(path):
            raise HTTPException(400, "cwd must be an absolute path")
        if create:
            os.makedirs(path, exist_ok=True)
        elif not os.path.isdir(path):
            raise HTTPException(404, f"directory not found: {path}")
        await self.stop()
        self.config.cwd = path
        await self.ensure_running()

    # ---- reverse proxy ---------------------------------------------------

    _HOP_BY_HOP = {"host", "content-length", "content-encoding", "transfer-encoding", "connection"}

    def _close_log(self) -> None:
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except OSError:
                pass
            self._log_fh = None

    def _wire_routes(self) -> None:
        @self.router.get("/_status")
        async def _status():
            return await self.status()

        @self.router.get("/_diag")
        async def _diag():
            """Tout ce qu'il faut pour auditer une panne sans lire le code ni
            fouiller le journal : argv, binaire reellement resolu, PATH employe,
            pid qui tient le port, derniere erreur et fin du log du tool."""
            argv = list(self.config.command)
            search_path = _search_path(self.config.extra_path_dirs)
            return {
                **await self.status(),
                "argv": argv,
                "resolvedBinary": _resolve_binary(argv[0], self.config.extra_path_dirs),
                "searchPath": search_path.split(os.pathsep),
                "inheritedPath": os.environ.get("PATH", "").split(os.pathsep),
                "pidOnPort": self._pid_listening_on_port(),
                "logPath": str(self.log_file()),
                "logTail": self.log_tail(),
                "lastError": self._last_error,
            }

        @self.router.post("/_start")
        async def _start():
            await self.ensure_running()
            return await self.status()

        @self.router.post("/_stop")
        async def _stop():
            await self.stop()
            return await self.status()

        @self.router.post("/_cwd")
        async def _set_cwd(body: dict):
            path = body.get("path")
            if not isinstance(path, str) or not path:
                raise HTTPException(400, "body.path is required")
            await self.set_cwd(path, create=bool(body.get("create", False)))
            return await self.status()

        @self.router.get("/_fs/list")
        async def _fs_list(path: Optional[str] = None):
            """Browse local directories (and, optionally, files) so the
            desktop UI can navigate to a project or to an analyze target
            without an Electron-native folder dialog (none is exposed to
            plugins) and without anything host-specific -- plain fetch +
            JSON, so the same widget would work unmodified from a browser.
            ``isDir`` lets the front filter files out when only a directory
            makes sense (picking a project). ``hasProject`` flags a directory
            already holding ``.paragone/findings.db`` (open-able) vs one that
            doesn't yet (create-able); always False for files.
            """
            base = os.path.abspath(path or self.config.cwd or os.path.expanduser("~"))
            if not os.path.isdir(base):
                raise HTTPException(404, f"not a directory: {base}")
            try:
                names = sorted(os.listdir(base))
            except PermissionError:
                raise HTTPException(403, f"permission denied: {base}")
            entries = []
            for name in names:
                if name.startswith("."):
                    continue
                full = os.path.join(base, name)
                is_dir = os.path.isdir(full)
                entries.append(
                    {
                        "name": name,
                        "path": full,
                        "isDir": is_dir,
                        "hasProject": is_dir and os.path.isfile(os.path.join(full, ".paragone", "findings.db")),
                    }
                )
            entries.sort(key=lambda e: (not e["isDir"], e["name"].lower()))
            parent = os.path.dirname(base)
            return {
                "path": base,
                "parent": parent if parent != base else None,
                "hasProject": os.path.isfile(os.path.join(base, ".paragone", "findings.db")),
                "entries": entries,
            }

        @self.router.api_route(
            "/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"]
        )
        async def _proxy(path: str, request: Request):
            await self.ensure_running()
            body = await request.body()
            try:
                upstream = await self._client.request(
                    request.method,
                    "/" + path,
                    params=request.query_params,
                    content=body,
                    headers={
                        k: v
                        for k, v in request.headers.items()
                        if k.lower() not in self._HOP_BY_HOP
                    },
                )
            except httpx.HTTPError as exc:
                # The tool answered its health check and then died, or is
                # wedged: without this the host saw a contentless 500.
                raise self._fail(
                    502,
                    f"la requete vers {self.config.id} a echoue : "
                    f"{type(exc).__name__}: {exc}",
                    request=f"{request.method} /{path}",
                    baseUrl=self.base_url,
                    logPath=str(self.log_file()),
                    logTail=self.log_tail(1500),
                ) from exc
            return Response(
                content=upstream.content,
                status_code=upstream.status_code,
                headers={
                    k: v
                    for k, v in upstream.headers.items()
                    if k.lower() not in self._HOP_BY_HOP
                },
                media_type=upstream.headers.get("content-type"),
            )
