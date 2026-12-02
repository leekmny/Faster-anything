"""Duplex, newline-delimited App Server transport with a private process environment."""

import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import shutil
import signal
import subprocess
import sys
from threading import Event, Thread
from typing import Any, Protocol

from fasteranything.contracts import load_strict_json

from .models import ProviderError

type Message = dict[str, Any]
MAX_FRAME = 1 << 20


class Transport(Protocol):
    def send(self, message: Message) -> None: ...
    def receive(self, timeout: float) -> Message | None: ...
    def close(self) -> None: ...


def _environment(home: Path, runtime: Path) -> dict[str, str]:
    infrastructure = {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC",
        "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "LANG", "LC_ALL",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in infrastructure}
    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME",
                 "XDG_DATA_HOME", "XDG_CACHE_HOME", "TMPDIR", "TMP", "TEMP"):
        env[name] = str(runtime)
    env["CODEX_HOME"] = str(home)
    return env


class StdioTransport:
    """Read and write concurrently so a stalled child cannot block a caller's deadline."""

    def __init__(self, home: Path, runtime: Path, *, executable: tuple[str, ...] = ("codex",)):
        program = shutil.which(executable[0])
        if not program:
            raise ProviderError("server_unavailable")
        args = [program, *executable[1:], "app-server", "--listen", "stdio://",
                "-c", 'cli_auth_credentials_store="file"', "-c", 'mcp_oauth_credentials_store="file"',
                "-c", 'model_provider="openai"', "-c", "mcp_servers={}", "-c", 'web_search="disabled"',
                "-c", "project_doc_max_bytes=0"]
        for feature in ("apps", "plugins", "hooks", "shell_tool", "unified_exec", "multi_agent",
                        "multi_agent_v2", "browser_use", "computer_use", "code_mode_host",
                        "image_generation", "view_image"):
            args.extend(["--disable", feature])
        self._closed = Event()
        self._incoming: Queue[Message | ProviderError] = Queue(maxsize=64)
        self._outgoing: Queue[bytes | None] = Queue(maxsize=16)
        self._job = None
        try:
            self._process = subprocess.Popen(
                args, env=_environment(home, runtime), cwd=runtime, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=os.name != "nt",
            )
            if sys.platform == "win32":
                from fasteranything.execution._windows import Job

                self._job = Job()
                self._job.attach(self._process.pid)
        except OSError:
            if self._job is not None:
                self._job.close()
            if hasattr(self, "_process"):
                self._process.kill()
                self._process.wait()
                for pipe in (self._process.stdin, self._process.stdout):
                    if pipe:
                        pipe.close()
            raise ProviderError("server_unavailable") from None
        self._reader = Thread(target=self._read, daemon=True)
        self._writer = Thread(target=self._write, daemon=True)
        self._reader.start()
        self._writer.start()

    def _publish(self, message: Message | ProviderError) -> None:
        while not self._closed.is_set():
            try:
                self._incoming.put(message, timeout=0.1)
                return
            except Full:
                continue

    def _read(self) -> None:
        pipe = self._process.stdout
        assert pipe is not None
        try:
            with pipe:
                while line := pipe.readline(MAX_FRAME + 1):
                    if len(line) > MAX_FRAME:
                        raise ValueError("oversize frame")
                    message = load_strict_json(line)
                    if not isinstance(message, dict):
                        raise ValueError("invalid frame")
                    self._publish(message)
        except (ValueError, RecursionError):
            self._publish(ProviderError("protocol_error"))
        except OSError:
            pass
        self._publish(ProviderError("server_closed"))

    def _write(self) -> None:
        pipe = self._process.stdin
        assert pipe is not None
        try:
            with pipe:
                while not self._closed.is_set():
                    try:
                        line = self._outgoing.get(timeout=0.1)
                    except Empty:
                        continue
                    if line is None:
                        break
                    pipe.write(line)
                    pipe.flush()
        except OSError:
            self._publish(ProviderError("server_closed"))

    def send(self, message: Message) -> None:
        if self._closed.is_set() or self._process.poll() is not None:
            raise ProviderError("server_closed")
        line = json.dumps(message, ensure_ascii=False, allow_nan=False).encode() + b"\n"
        if len(line) > MAX_FRAME:
            raise ProviderError("request_too_large")
        try:
            self._outgoing.put_nowait(line)
        except Full:
            raise ProviderError("server_unavailable") from None

    def receive(self, timeout: float) -> Message | None:
        try:
            value = self._incoming.get(timeout=timeout)
        except Empty:
            return None
        if isinstance(value, ProviderError):
            raise value
        return value

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        try:
            self._outgoing.put_nowait(None)
            self._process.wait(timeout=1)
        except (subprocess.TimeoutExpired, Full):
            pass
        finally:
            if self._job is not None:
                self._job.close()
            if sys.platform != "win32":
                try:
                    os.killpg(self._process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if self._process.poll() is None:
                self._process.kill()
            self._process.wait()
            self._writer.join()
            self._reader.join()
