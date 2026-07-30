"""Lets the admin panel ask the running process to stop or restart itself.

Restart relies on systemd config as a counterpart. If that isn't set up then restart
is the same as shutdown.
"""

from __future__ import annotations

import asyncio
import logging


class AppControl:
    def __init__(self) -> None:
        self._logger = logging.getLogger(__name__)
        self._stop = asyncio.Event()
        self._restart_requested = False
        # Keep ref so gc doesn't clear
        self._pending: asyncio.Task | None = None

    @property
    def restart_requested(self) -> bool:
        """True if the process was asked to restart rather than shut down."""
        return self._restart_requested

    @property
    def stopping(self) -> bool:
        """True once a stop or restart has been requested."""
        return self._stop.is_set()

    def request_shutdown(self) -> None:
        """Ask the process to stop and stay stopped."""
        self._logger.info("Shutdown requested")
        self._stop.set()

    def request_restart(self, delay: float = 0.0) -> None:
        """
        Ask the process to exit so the service manager restarts it.

        Args:
            delay (float): Seconds to wait before signalling. Lets an HTTP
                handler return its response before the server is torn down.
        """
        if delay <= 0:
            self._signal_restart()
            return

        self._pending = asyncio.create_task(self._restart_after(delay))

    async def _restart_after(self, delay: float) -> None:
        await asyncio.sleep(delay)
        self._signal_restart()

    def _signal_restart(self) -> None:
        self._logger.info("Restart requested")
        self._restart_requested = True
        self._stop.set()

    async def wait(self) -> None:
        """Block until a stop or restart is requested."""
        await self._stop.wait()
