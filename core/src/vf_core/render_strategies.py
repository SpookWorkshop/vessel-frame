import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any


class PeriodicRenderStrategy:
    """
    Enforce minimum interval between renders.
    Multiple calls to request_render during the interval period result in one render after the period ends.
    """

    def __init__(
        self,
        render_func: Callable[[], Awaitable[None]],
        min_interval: float,
    ):
        self._logger = logging.getLogger(__name__)

        self._render_func = render_func
        self._min_interval = min_interval

        self._dirty_event = asyncio.Event()
        self._interval_event = asyncio.Event()

        self._task: asyncio.Task | None = None
        self._last_render_time = 0.0

    def request_render(self, immediate: bool = False) -> None:
        """
        Request a render.

        Marks the strategy as needing a render. Actual rendering is deferred and
        scheduled according to the minimum interval.

        Args:
            immediate (bool): Skip the interval for this render. For renders the
                user directly asked for, such as a config change they want to
                see, rather than incoming data.
        """
        if immediate:
            self._last_render_time = 0.0
            self._interval_event.set()

        self._dirty_event.set()

    def set_interval(self, min_interval: float) -> None:
        """
        Change the minimum interval between renders.

        Takes effect immediately, including for a wait already in progress.

        Args:
            min_interval (float): New minimum seconds between renders.
        """
        self._min_interval = min_interval
        self._interval_event.set()

    async def start(self) -> None:
        """
        Start the background loop that processes render requests.

        Safe to call multiple times, subsequent calls are no-ops while the loop
        task is already running.
        """
        if self._task and not self._task.done():
            return

        self._task = asyncio.create_task(self._state_loop())

    async def stop(self) -> None:
        """
        Stop the background loop and cancel any pending work.

        Safe to call multiple times. The method waits for the loop task to
        cancel cleanly.
        """
        if self._task and not self._task.done():
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task

    async def _state_loop(self) -> None:
        """Internal loop that waits for requests, enforces interval and renders."""
        while True:
            try:
                # Wait for dirty flag
                await self._dirty_event.wait()

                # Enforce minimum interval before rendering
                await self._wait_for_interval()

                # We're about to render so any more events from this point
                # should trigger another render pass later
                self._dirty_event.clear()

                # Perform the render
                await self._initiate_render()
            except asyncio.CancelledError:
                raise
            except Exception:
                self._logger.exception("Render failed")

    async def _wait_for_interval(self) -> None:
        """
        Sleep until the minimum interval since the last render has passed.

        Re-checks whenever the interval changes, so shortening it takes effect immediately
        """
        while True:
            self._interval_event.clear()

            remaining = self._min_interval - (time.monotonic() - self._last_render_time)
            if remaining <= 0:
                return

            with suppress(TimeoutError):
                await asyncio.wait_for(self._interval_event.wait(), timeout=remaining)

    async def _initiate_render(self) -> None:
        """Invoke the render function and update the last render timestamp."""
        await self._render_func()
        self._last_render_time = time.monotonic()


class QueuedRenderStrategy:
    """
    Enforce minimum interval between renders.
    Multiple calls to request_render during the interval period will queue requests and each will
    trigger a render after waiting for the interval to end.
    """

    def __init__(
        self,
        render_func: Callable[[Any | None], Awaitable[None]],
        min_interval: float,
    ):
        self._logger = logging.getLogger(__name__)
        self._render_func = render_func
        self._min_interval = min_interval

        self._event_queue: asyncio.Queue = asyncio.Queue(maxsize=20)

        self._task: asyncio.Task | None = None
        self._last_render_time = 0.0

    def request_render(self, data: Any = None) -> None:
        """
        Queue a render request with optional event data.

        If the queue is full, the oldest pending request is dropped to make room.
        Ensures that render requests are processed sequentially at the configured
        interval.

        Args:
            data (Any, optional): Optional data passed to the render function.
        """
        if self._event_queue.full():
            # Drop oldest
            try:
                self._event_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass

        try:
            self._event_queue.put_nowait(data)
        except asyncio.QueueFull:
            pass

    async def start(self) -> None:
        """
        Start the background event-processing loop.

        Safe to call multiple times, subsequent calls are no-ops while the loop
        task is already running.
        """
        if self._task and not self._task.done():
            return

        self._task = asyncio.create_task(self._event_loop())

    async def stop(self) -> None:
        """
        Stop the background event-processing loop.

        Cancels the active task and waits for it to shut down cleanly.
        Safe to call multiple times.
        """
        if self._task and not self._task.done():
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task

    async def _event_loop(self) -> None:
        """Internal loop that processes queued render requests sequentially."""
        while True:
            try:
                # Get next event
                data = await self._event_queue.get()

                # Wait for blocking period if needed
                await self._wait_for_interval()

                # Render
                await self._initiate_render(data)
            except asyncio.CancelledError:
                raise
            except Exception:
                self._logger.exception("Render failed")

    async def _wait_for_interval(self) -> None:
        """Sleep until the minimum interval since the last render has passed."""
        current_time = time.monotonic()
        time_since_last = current_time - self._last_render_time

        if time_since_last < self._min_interval:
            remaining = self._min_interval - time_since_last
            await asyncio.sleep(remaining)

    async def _initiate_render(self, data: Any = None) -> None:
        """Invoke the render function with optional data and update timestamp."""
        await self._render_func(data)
        self._last_render_time = time.monotonic()
