"""Private content-addressed receipts, safe workspace paths and execution leases."""

import errno
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, BinaryIO

from fasteranything.contracts.canonical import IntegrityError, check_relative, load_strict_json


_TOKEN = re.compile(
    r"(?i)(?:\b(?:gh[pousr]_|github_pat_|sk-(?:proj-|svcacct-)?)[A-Za-z0-9_-]{8,}"
    r"|\bbearer\s+\S+|://[^\s/@]+:[^\s/@]+@|-----BEGIN .*?PRIVATE KEY-----"
    r"|(?:--?|\b)(?:password|passwd|api[-_]?key|access[-_]?token|secret)['\"]?\s*[=:]\s*\S+)"
)
_CREDENTIAL = re.compile(
    r"(?i)(?:^|[-_])(?:password|passwd|auth|authorization|credentials?|secret|pat|token|api[-_]?key)"
    r"(?:$|[-_](?:value|key|secret)$)"
)
_PRIVATE = re.compile(r"(?i)(?:[a-z]:[\\/]|\\\\[^\\]+\\|(?:^|[\s=(])/(?!/)\S+)")
_LOG_KEYS = {"stderr", "stdout", "raw_log", "raw_logs", "prompt"}


def identifier(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}", value) or _TOKEN.search(value):
        raise ValueError("invalid storage identifier")
    check_relative(value)
    return value


def clean(value: Any, *, spec: bool = False, keep_paths: bool = False) -> Any:
    """Reject credential-bearing operational input, scrub diagnostic data before persistence."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            normalized = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", key).lstrip("-")
            if _CREDENTIAL.search(normalized) or _TOKEN.search(key):
                if spec:
                    raise ValueError("job input contains credentials")
                continue
            if key.casefold() in _LOG_KEYS and not spec:
                result[key] = clean(item, keep_paths=False)
            else:
                result[key] = clean(item, spec=spec, keep_paths=keep_paths)
        return result
    if isinstance(value, list):
        return [clean(item, spec=spec, keep_paths=keep_paths) for item in value]
    if isinstance(value, str):
        if _TOKEN.search(value) or (
            value.startswith("--") and _CREDENTIAL.search(value.lstrip("-"))
        ):
            if spec:
                raise ValueError("job input contains credentials")
            return "[redacted]"
        if not (spec or keep_paths) and _PRIVATE.search(value):
            return "[private path]"
    return value


def encode(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
    ).encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def local_file(root: Path, relative: str) -> Path:
    """Disallow indirection even when a link currently points back inside the tree."""
    path = root
    for part in check_relative(relative).split("/"):
        path /= part
        if path.is_symlink() or path.is_junction():
            raise IntegrityError("linked path in managed file tree")
    if not path.resolve().is_relative_to(root.resolve()):
        raise IntegrityError("path leaves managed file tree")
    return path


def write_atomic(path: Path, data: bytes, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        name = Path(out.name)
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            name.unlink(missing_ok=True)
            raise
    try:
        if mode is not None:
            name.chmod(mode)
        os.replace(name, path)
    finally:
        name.unlink(missing_ok=True)


def save_object(root: Path, value: Any) -> str:
    raw = encode(value)
    key = digest(raw)
    path = local_file(root, "objects/" + key)
    if not path.exists():
        write_atomic(path, raw)
    elif digest(path.read_bytes()) != key:
        raise IntegrityError("stored receipt changed")
    return key


def read_object(root: Path, key: str) -> Any:
    if not re.fullmatch(r"[a-f0-9]{64}", key):
        raise IntegrityError("invalid receipt reference")
    raw = local_file(root, "objects/" + key).read_bytes()
    if digest(raw) != key:
        raise IntegrityError("stored receipt changed")
    return load_strict_json(raw)


def try_lease(path: Path) -> BinaryIO | None:
    """A kernel lock follows the process lifetime, independent of wall clocks or PID reuse."""
    handle = path.open("a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError as exc:
        handle.close()
        if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
            return None
        raise
