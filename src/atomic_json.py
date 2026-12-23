"""Atomic writes for files shared between the web and cron containers."""

import json
import os
import stat
import uuid
from pathlib import Path
from typing import Any


def write_json_atomic(path: str | os.PathLike[str], data: Any, **dump_kwargs: Any) -> None:
    """Write ``data`` as JSON with :func:`write_text_atomic`."""
    write_text_atomic(path, json.dumps(data, **dump_kwargs))  # fails before touching the disk


def write_text_atomic(path: str | os.PathLike[str], text: str) -> None:
    """Write ``text`` to ``path`` so readers see the old file or the new one, never part of one.

    The temporary file sits beside the target (so the rename stays on one filesystem) and does
    not end in ``.json`` (``/scholars`` lists those). An existing file keeps its mode.
    """
    target = Path(path)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        # A plain create (unlike mkstemp's 0600) honours the umask.
        with open(tmp, "x", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, stat.S_IMODE(os.stat(target).st_mode))
        except FileNotFoundError:
            pass
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
