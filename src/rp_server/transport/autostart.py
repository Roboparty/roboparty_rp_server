# SPDX-License-Identifier: GPL-3.0
"""Claim "we already auto-started inference on this boot" exactly once."""

from __future__ import annotations

import os
from pathlib import Path


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii").strip()
    except OSError:
        return ""


def claim_boot(paths, boot_id: str) -> bool:
    """Return True when this process should run the boot-time start.

    The marker holds the kernel ``boot_id``; a marker from an older boot is
    stale and must be replaced, not treated as a claim. ``O_EXCL`` keeps two
    racing starts from both winning.
    """
    if not boot_id:
        return False
    for path in paths:
        path = Path(path)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            content = _read(path)
            if content == boot_id:
                return False
            if not content:
                # 空文件说明另一个进程刚创建、还没写完：按"已被认领"处理，
                # 删掉它会让两个进程都自启一次。
                return False
            try:
                path.unlink()
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except OSError:
                continue
        except OSError:
            continue
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(boot_id + "\n")
        return True
    return False
