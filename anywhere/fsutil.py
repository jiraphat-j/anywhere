"""Cross-platform filesystem helpers for atomic writes and private permissions."""

from __future__ import annotations

import os
import time
from pathlib import Path


def chmod_private(path: Path) -> None:
    """Restrict file permissions to owner-only on POSIX; no-op on Windows."""
    if os.name == "posix":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def atomic_replace(
    src: Path,
    dst: Path,
    *,
    retries: int = 6,
    base_delay: float = 0.02,
) -> None:
    """Atomically replace `dst` with `src`, retrying transient Windows locks."""
    if os.name != "nt":
        os.replace(src, dst)
        return

    attempts = max(1, int(retries))
    delay = max(0.001, float(base_delay))
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= attempts - 1:
                raise
            time.sleep(delay * (2**attempt))
