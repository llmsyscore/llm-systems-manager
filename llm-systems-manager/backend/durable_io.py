"""Crash-safe file writes: the data reaches the disk before the rename does."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional, Union


def fsync_dir(path: Union[str, Path]) -> None:
    """Flushes a directory's entries to disk; a no-op where the OS can't."""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            os.fsync(fd)
    finally:
        os.close(fd)


def write_durable(path: Union[str, Path], data: Union[str, bytes],
                  mode: int = 0o600,
                  before_replace: Optional[Callable[[], None]] = None) -> None:
    """Writes `data` to a per-thread temp, flushes it, renames it over `path`.
    `before_replace` runs after the flush, right before the rename."""
    p = Path(path)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = data.encode("utf-8") if isinstance(data, str) else data
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), mode)
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        if before_replace is not None:
            before_replace()
        os.replace(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)
    fsync_dir(p.parent)


def set_aside(path: Union[str, Path]) -> Path:
    """Renames a damaged file to `<name>.corrupt-<stamp>` and returns the new path."""
    p = Path(path)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    aside = p.with_name(f"{p.name}.corrupt-{stamp}")
    n = 1
    while aside.exists():
        n += 1
        aside = p.with_name(f"{p.name}.corrupt-{stamp}-{n}")
    os.replace(p, aside)
    return aside


def _parse_object(raw: bytes) -> dict:
    """The JSON object in `raw`; ValueError for anything else."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


_warned: dict = {}


def read_object(path: Union[str, Path], log: logging.Logger) -> dict:
    """The JSON object stored at `path`; {} when it is missing or damaged.
    A damaged file is logged once until it changes."""
    p = Path(path)
    try:
        with open(p, "rb") as f:
            st = os.fstat(f.fileno())
            return _parse_object(f.read())
    except FileNotFoundError:
        return {}
    except ValueError as e:
        key = (st.st_mtime_ns, st.st_size, st.st_ino)
        if _warned.get(str(p)) != key:
            _warned[str(p)] = key
            log.error("%s unreadable: %s", p.name, e)
        return {}


def keep_damaged(path: Union[str, Path], log: logging.Logger) -> None:
    """Sets the file at `path` aside when it is not a JSON object; call before a save.
    Raises OSError when the file can't be read or moved, so the save stops."""
    p = Path(path)
    try:
        _parse_object(p.read_bytes())
    except FileNotFoundError:
        return
    except ValueError as e:
        aside = set_aside(p)
        log.error("%s unreadable (%s): starting empty; damaged file kept at %s", p.name, e, aside)


def copy_private(src: Union[str, Path], dst: Union[str, Path]) -> None:
    """Copies `src` to a new 0600 file at `dst`, keeping its timestamps.
    A copy that fails part-way is removed."""
    d = Path(dst)
    with open(src, "rb") as fin:
        st = os.fstat(fin.fileno())
        d.unlink(missing_ok=True)
        fd = os.open(d, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as fout:
                shutil.copyfileobj(fin, fout)
                fout.flush()
                os.fsync(fout.fileno())
        except OSError:
            d.unlink(missing_ok=True)
            raise
    os.utime(d, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.chmod(d, 0o600)
    fsync_dir(d.parent)
