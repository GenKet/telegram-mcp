"""One Telegram connection at a time, across processes.

Every Claude Code window runs its own telegram_mcp.server, and they all read the same
SESSION_STRING. Telegram destroys an auth key it sees connected from two IP addresses
simultaneously — which a VPN moving between exit nodes supplies on its own — so the
account died every few days. An exclusive flock makes the second connection impossible
rather than unlikely.

The listener daemon does not take this lock: it holds a different session and must stay
connected to hear replies.
"""

import asyncio
import fcntl
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional

DEFAULT_STATE_DIR = Path.home() / ".telegram-mcp"
LOCK_NAME = "connection.lock"
DEFAULT_TIMEOUT = 30.0
POLL_SECONDS = 0.1


class TelegramBusy(Exception):
    """Another process held the connection for longer than we were willing to wait."""


def lock_path() -> Path:
    """The lock file, with its directory created. TELEGRAM_MCP_STATE_DIR overrides it."""
    root = Path(os.getenv("TELEGRAM_MCP_STATE_DIR") or DEFAULT_STATE_DIR)
    root.mkdir(parents=True, exist_ok=True)
    return root / LOCK_NAME


@asynccontextmanager
async def hold(timeout: Optional[float] = None) -> AsyncIterator[None]:
    """Hold the Telegram connection exclusively, or raise TelegramBusy.

    Polls instead of blocking in flock so the event loop keeps serving the rest of the
    MCP server while another window is mid-call.
    """
    # Read the module value now, not at import: callers and tests override it.
    timeout = DEFAULT_TIMEOUT if timeout is None else timeout
    handle = open(lock_path(), "a+")
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TelegramBusy(
                        f"Telegram is in use by another Claude Code session "
                        f"(waited {timeout:g}s). Try again in a moment."
                    )
                await asyncio.sleep(POLL_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()
