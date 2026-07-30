import asyncio
import logging
from contextlib import suppress
from pathlib import Path

from vf_core.config_manager import ConfigManager

from .asset_manager import AssetManager
from .error_screen import ErrorScreen
from .message_bus import MessageBus
from .plugin_registry import PluginRegistry
from .plugin_types import GROUP_SCREENS, RendererPlugin, ScreenPlugin
from .vessel_manager import VesselManager


class ScreenManager:
    def __init__(
        self,
        bus: MessageBus,
        registry: PluginRegistry,
        renderer: RendererPlugin,
        vm: VesselManager,
        cm: ConfigManager,
        asset_manager: AssetManager,
        data_dir: Path,
    ) -> None:
        self._logger = logging.getLogger(__name__)
        self._bus = bus
        self._registry = registry
        self._screens: dict[str, ScreenPlugin] = {}
        self._renderer = renderer
        self._vm = vm
        self._cm = cm
        self._asset_manager = asset_manager
        self._data_dir = data_dir
        self._active_screen: ScreenPlugin | None = None
        self._error_screen = ErrorScreen(renderer, asset_manager)
        self._in_error = False
        self._error_recoverable = False
        self._previous_screen: ScreenPlugin | None = None
        self._command_task: asyncio.Task | None = None
        self._error_task: asyncio.Task | None = None
        self._cleared_task: asyncio.Task | None = None

    async def start(self) -> None:
        """
        Load and activate available screen plugins.

        Discovers all screen entry points from the plugin manager, creates
        instances, and activates the first one as the active screen. Logs a
        warning if no screens are found.
        """
        configured_screens = self._cm.get("plugins.screens", [])

        if not configured_screens:
            self._logger.warning("No screens configured in plugins.screens")
            return

        for screen_name in configured_screens:
            screen = self._create_screen(screen_name)
            if screen is not None:
                self._screens[screen_name] = screen

        self._command_task = asyncio.create_task(self._command_loop())
        self._error_task = asyncio.create_task(self._error_loop())
        self._cleared_task = asyncio.create_task(self._cleared_loop())

        if not self._screens:
            self._logger.warning("No screens loaded")
            return

        self._active_screen = self._ordered()[0]
        try:
            await self._active_screen.activate()
        except Exception:
            self._logger.exception("Failed to activate initial screen")

    async def stop(self) -> None:
        """Stop both loop tasks and deactivate the active screen."""
        for task in (self._command_task, self._error_task, self._cleared_task):
            if task and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        if self._active_screen:
            try:
                await self._active_screen.deactivate()
            except Exception:
                self._logger.exception("Error deactivating screen")

    def _create_screen(self, screen_name: str) -> ScreenPlugin | None:
        """
        Build a screen from its config. Returns None if it could not be built.

        Args:
            screen_name (str): Entry point name of the screen.
        """
        try:
            plugin_config = self._cm.get(screen_name)
            kwargs = dict(plugin_config) if isinstance(plugin_config, dict) else {}

            # Inject system-level values that screens might need
            system_config = self._cm.get("SYSTEM") or {}
            if "mapbox_api_key" not in kwargs:
                kwargs["mapbox_api_key"] = system_config.get("mapbox_api_key", "")

            screen: ScreenPlugin = self._registry.create(
                GROUP_SCREENS,
                screen_name,
                renderer=self._renderer,
                vm=self._vm,
                bus=self._bus,
                asset_manager=self._asset_manager,
                data_dir=self._data_dir,
                **kwargs
            )
            self._logger.info(f"Loaded screen: {screen_name}")
            return screen
        except Exception:
            self._logger.exception(f"Failed to load screen '{screen_name}'")
            return None

    async def reload_screen(self, name: str) -> bool:
        """
        Rebuild a loaded screen from its current config.

        Used for screens that can't apply config to a running instance. The
        replacement keeps the original position in the navigation order, and is
        re-activated if the screen being replaced was the active one.

        Args:
            name (str): Entry point name of the screen to rebuild.

        Returns:
            bool: True if the screen was replaced.
        """
        old = self._screens.get(name)
        if old is None:
            return False

        was_active = old is self._active_screen

        if was_active:
            try:
                await old.deactivate()
            except Exception:
                self._logger.exception(f"Error deactivating '{name}' before rebuild")

        screen = self._create_screen(name)
        if screen is None:
            # Keep the old instance rather than leaving a gap in the screen list.
            # It is deactivated if it was active, so navigation still recovers it.
            self._logger.error(f"Could not rebuild '{name}', keeping the previous instance")
            return False

        # Assigning to an existing key keeps its position, so navigation order holds.
        self._screens[name] = screen

        if was_active:
            self._active_screen = screen
            try:
                await screen.activate()
            except Exception:
                self._logger.exception(f"Failed to activate rebuilt screen '{name}'")

        self._logger.info(f"Rebuilt screen '{name}' with new config")
        return True

    def get(self, name: str) -> ScreenPlugin | None:
        """Look up a loaded screen by its entry point name."""
        return self._screens.get(name)

    def names(self) -> list[str]:
        """Entry point names of the loaded screens, in navigation order."""
        return list(self._screens)

    def _ordered(self) -> list[ScreenPlugin]:
        """Loaded screens in navigation order."""
        return list(self._screens.values())

    async def _command_loop(self) -> None:
        """Listen for screen navigation commands."""
        try:
            async for message in self._bus.subscribe("screen.command"):
                try:
                    if self._in_error:
                        continue

                    action = message.get("action")

                    if action == "next":
                        await self._show_next_screen()
                    elif action == "previous":
                        await self._show_previous_screen()
                except Exception:
                    self._logger.exception("Error handling screen command")
        except asyncio.CancelledError:
            raise
        except Exception:
            self._logger.exception("Command loop crashed")
            raise

    async def _error_loop(self) -> None:
        """Listen for system error events and switch to the error screen."""
        try:
            async for message in self._bus.subscribe(MessageBus.TOPIC_SYSTEM_ERROR):
                try:
                    await self._handle_error(message)
                except Exception:
                    self._logger.exception("Error handling system error event")
        except asyncio.CancelledError:
            raise
        except Exception:
            self._logger.exception("Error loop crashed")
            raise

    async def _cleared_loop(self) -> None:
        """Listen for error-cleared events and restore the previous screen."""
        try:
            async for _ in self._bus.subscribe(MessageBus.TOPIC_SYSTEM_ERROR_CLEARED):
                try:
                    await self._handle_cleared()
                except Exception:
                    self._logger.exception("Error handling error-cleared event")
        except asyncio.CancelledError:
            raise
        except Exception:
            self._logger.exception("Cleared loop crashed")
            raise

    async def _handle_error(self, message: dict) -> None:
        """Deactivate the current screen and show the error screen."""
        error_msg = message.get("message", "An unknown error occurred.")
        recovery = message.get("recovery", "")
        recoverable = bool(message.get("recoverable", False))

        self._logger.error(f"System error: {error_msg}")

        if self._active_screen and self._active_screen is not self._error_screen:
            self._previous_screen = self._active_screen
            try:
                await self._active_screen.deactivate()
            except Exception:
                self._logger.exception("Error deactivating screen before showing error")

        self._error_screen.set_error(error_msg, recovery)
        self._in_error = True
        self._error_recoverable = recoverable
        self._active_screen = self._error_screen

        try:
            await self._error_screen.activate()
        except Exception:
            self._logger.exception("Failed to render error screen")

    async def _handle_cleared(self) -> None:
        """Restore the previous screen after a recoverable error is resolved."""
        if not self._in_error:
            return

        if not self._error_recoverable:
            self._logger.warning("Received error_cleared for a non-recoverable error")
            return

        self._in_error = False
        self._error_recoverable = False

        screen = self._previous_screen or (self._ordered()[0] if self._screens else None)
        self._previous_screen = None

        if screen is None:
            self._logger.warning("No screen to restore after error cleared")
            return

        self._active_screen = screen
        try:
            await screen.activate()
        except Exception:
            self._logger.exception("Failed to restore screen after error cleared")

    async def _show_next_screen(self) -> None:
        """Switch to next screen."""
        await self._step_screen(1)

    async def _show_previous_screen(self) -> None:
        """Switch to previous screen."""
        await self._step_screen(-1)

    async def _step_screen(self, offset: int) -> None:
        """Switch to a screen 'offset' places from the active one (wrapping)."""
        screens = self._ordered()

        if len(screens) <= 1 or self._active_screen is None:
            return

        try:
            current_index = screens.index(self._active_screen)
        except ValueError:
            # Active screen is not in the list (system screen like the error display)
            return

        await self._switch_to_screen((current_index + offset) % len(screens))

    async def _switch_to_screen(self, target_index: int) -> None:
        """Switch to a specific screen."""
        target = self._ordered()[target_index]

        self._logger.info(
            f"Switching from '{type(self._active_screen).__name__ if self._active_screen else 'None'}' to '{type(target).__name__}'"
        )

        if self._active_screen:
            try:
                await self._active_screen.deactivate()
            except Exception:
                self._logger.exception("Error deactivating screen during switch")
        self._active_screen = target
        await self._active_screen.activate()
