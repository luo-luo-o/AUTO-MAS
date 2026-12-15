"""Retry orphaned startup recovery for the lifetime of the Windows backend."""

import asyncio
import sys
import time
from contextlib import asynccontextmanager
from threading import Event, Thread

from . import startup_guard

_POLL_SECONDS = 1
_WARNING_SECONDS = 60
_STOP_SECONDS = 2.5


def _journal_present() -> bool:
    """Check only key metadata to avoid competing with Host on an empty journal."""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, startup_guard._JOURNAL) as key:
            _, value_count, _ = winreg.QueryInfoKey(key)
    except FileNotFoundError:
        return False
    return value_count > 0


class _RecoveryLog:
    def __init__(self, logger):
        self.logger = logger
        self.next_warning = {}

    def warning(self, template, reason):
        now = time.monotonic()
        if now >= self.next_warning.get(reason, 0):
            self.next_warning[reason] = now + _WARNING_SECONDS
            self.logger.warning(template, reason)


@asynccontextmanager
async def watch_startup_recovery(logger):
    if sys.platform != "win32":
        yield
        return

    stop = Event()
    log = _RecoveryLog(logger)

    def run():
        while not stop.is_set():
            # Recovery itself takes the same SID mutex as Host before any registry read.
            # A live Host therefore cannot be rolled back by the backend.
            try:
                if _journal_present():
                    startup_guard.recover_startup(log)
            except Exception:
                log.warning("自启恢复：{}", "watcher_recovery_failed")
            stop.wait(_POLL_SECONDS)

    worker = Thread(target=run, name="desktop-startup-recovery", daemon=True)
    try:
        worker.start()
    except RuntimeError:
        logger.warning("自启恢复：{}", "watcher_start_failed")
        yield
        return
    try:
        yield
    finally:
        stop.set()
        await asyncio.to_thread(worker.join, _STOP_SECONDS)
        if worker.is_alive():
            logger.warning("自启恢复：{}", "watcher_pending_at_exit")
