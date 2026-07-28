"""PluginManager creates and holds refs to active plugin instances.

Screens are the exception because they're ScreenManager, which handles
activation and navigation. PluginManager holds a ScreenManager instace
and delegates screen actions to it.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .asset_manager import AssetManager
from .config_manager import ConfigManager
from .message_bus import MessageBus
from .plugin_registry import PluginRegistry
from .plugin_types import (
    GROUP_SCHEMAS,
    PLUGIN_GROUPS,
    ConfigurablePlugin,
    Plugin,
    RendererPlugin,
    ScreenPlugin,
)
from .screen_manager import ScreenManager
from .vessel_manager import VesselManager

# Categories whose plugins are managed by plugin manager.
# Renderers are singletons with no start/stop, screens are managed
# by ScreenManager, everything else should be managed here.
SIMPLE_CATEGORIES = ("sources", "processors", "controllers")

# For now every change is an individual server call but with config now
# applied without restarting that's an issue. Temp debounce as quick solution.
CONFIG_APPLY_DEBOUNCE = 1.0


@dataclass
class LoadedPlugin:
    """A plugin instance that is currently running, with the metadata needed to rebuild it."""

    name: str
    category: str
    group: str
    instance: Plugin | ScreenPlugin


class PluginManager:
    def __init__(
        self,
        *,
        registry: PluginRegistry,
        config_manager: ConfigManager,
        bus: MessageBus,
        vessel_manager: VesselManager,
        asset_manager: AssetManager,
        data_dir: Path,
    ) -> None:
        self._logger = logging.getLogger(__name__)
        self._registry = registry
        self._cm = config_manager
        self._bus = bus
        self._vm = vessel_manager
        self._asset_manager = asset_manager
        self._data_dir = data_dir

        self._plugins: dict[str, LoadedPlugin] = {}
        self._renderer: RendererPlugin | None = None
        self._screen_manager: ScreenManager | None = None

        self._pending_config: set[str] = set()
        self._apply_deadline: float = 0.0
        self._apply_task: asyncio.Task | None = None

    @property
    def screen_manager(self) -> ScreenManager | None:
        """The active ScreenManager or None if no renderer was configured."""
        return self._screen_manager

    def get(self, name: str) -> LoadedPlugin | None:
        """
        Look up a running plugin by its entry point name.

        ScreenManager holds the screens so we pass through to there rather than
        having multiple external places to query from

        Args:
            name (str): Entry point name of the plugin.

        Returns:
            LoadedPlugin | None: The running plugin, or None if it is not running.
        """
        loaded = self._plugins.get(name)
        if loaded is not None:
            return loaded

        if self._screen_manager is not None:
            screen = self._screen_manager.get(name)
            if screen is not None:
                return self._screen_entry(name, screen)

        return None

    def running(self, category: str | None = None) -> list[LoadedPlugin]:
        """
        List running plugins, optionally filtered to a category.

        Args:
            category (str | None): Category to filter by, or None for all.

        Returns:
            list[LoadedPlugin]: The matching running plugins, in start order.
        """
        plugins = [
            loaded
            for loaded in self._plugins.values()
            if category is None or loaded.category == category
        ]

        if category in (None, "screens") and self._screen_manager is not None:
            plugins += [
                self._screen_entry(name, self._screen_manager.get(name))
                for name in self._screen_manager.names()
            ]

        return plugins

    def _screen_entry(self, name: str, screen: ScreenPlugin) -> LoadedPlugin:
        """Wrap a ScreenManager-owned screen so it looks like any other loaded plugin."""
        return LoadedPlugin(
            name=name,
            category="screens",
            group=PLUGIN_GROUPS["screens"],
            instance=screen,
        )

    async def start(self) -> None:
        """
        Build and start all plugins that are enabled in the config.

        Sources, processors and controllers are started in that order, followed
        by the renderer and its ScreenManager. Failures for an individual plugin
        are logged and skipped so they don't stop the rest from working.
        """
        for category in SIMPLE_CATEGORIES:
            await self._start_category(category)

        if not self.running("sources"):
            self._logger.warning("No sources started")

        await self._start_renderer()

    async def stop(self) -> None:
        """
        Stop all running plugins, then the ScreenManager.
        """
        # Prevent config updates going through while trying to stop
        self._pending_config.clear()

        if self._apply_task is not None and not self._apply_task.done():
            self._apply_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._apply_task
        self._apply_task = None

        for loaded in list(self._plugins.values()):
            try:
                await loaded.instance.stop()
            except Exception:
                self._logger.exception(
                    f"Error stopping plugin '{loaded.name}' ({loaded.category})"
                )

        if self._screen_manager is not None:
            try:
                await self._screen_manager.stop()
            except Exception:
                self._logger.exception("Error stopping screen manager")
            self._screen_manager = None

        self._plugins.clear()
        self._renderer = None

    def config_changed(self, plugin_name: str, field_key: str) -> bool:
        """
        Changes are buffered and applied after the debounce period in one shot.

        Args:
            plugin_name (str): Entry point name of the plugin that owns the field.
            field_key (str): The config field that changed.

        Returns:
            bool: True if the change will be applied to the running plugin,
                False if it needs a restart.
        """
        if not self._can_apply_live(plugin_name, field_key):
            return False

        self._pending_config.add(plugin_name)
        self._apply_deadline = asyncio.get_running_loop().time() + CONFIG_APPLY_DEBOUNCE

        if self._apply_task is None or self._apply_task.done():
            self._apply_task = asyncio.create_task(self._apply_when_quiet())

        return True

    def _can_apply_live(self, plugin_name: str, field_key: str) -> bool:
        """
        Whether a change can be applied without restarting.
        """
        if self.get(plugin_name) is None:
            # Not running, so it will pick the value up whenever it does start.
            return False

        try:
            schema = self._registry.load_factory(GROUP_SCHEMAS, plugin_name)()
        except KeyError:
            return False
        except Exception:
            self._logger.exception(f"Failed to load schema for '{plugin_name}'")
            return False

        field = next((f for f in schema.fields if f.key == field_key), None)

        return field is not None and not field.restart_required

    async def _apply_when_quiet(self) -> None:
        """Wait for the debounce time to pass then apply all the changes"""
        loop = asyncio.get_running_loop()

        while (remaining := self._apply_deadline - loop.time()) > 0:
            await asyncio.sleep(remaining)

        pending = sorted(self._pending_config)
        self._pending_config.clear()

        for plugin_name in pending:
            try:
                await self._apply_plugin_config(plugin_name)
            except Exception:
                self._logger.exception(f"Failed to apply new config to '{plugin_name}'")

    async def _apply_plugin_config(self, plugin_name: str) -> None:
        """
        Notify the plugin instance that it has new config data
        """
        loaded = self.get(plugin_name)
        if loaded is None:
            return

        if isinstance(loaded.instance, ConfigurablePlugin):
            await loaded.instance.apply_config(self._plugin_config(plugin_name))
            self._logger.info(f"Applied new config to '{plugin_name}'")
            return

        await self._rebuild(loaded)

    async def _rebuild(self, loaded: LoadedPlugin) -> None:
        """Stop a plugin and make a new instance with the new config"""
        if loaded.category == "screens":
            if self._screen_manager is not None:
                await self._screen_manager.reload_screen(loaded.name)
            return

        name = loaded.name

        try:
            await loaded.instance.stop()
        except Exception:
            self._logger.exception(f"Error stopping '{name}' before rebuild")

        try:
            plugin: Plugin = self._registry.create(
                loaded.group, name, **self._plugin_kwargs(name)
            )
            await plugin.start()
        except Exception:
            # The old instance is already stopped, so there is nothing running
            # to keep. Drop it so the state reflects that and a restart recovers.
            self._plugins.pop(name, None)
            self._logger.exception(f"Failed to rebuild '{name}', it is no longer running")
            return

        self._plugins[name] = LoadedPlugin(
            name=name,
            category=loaded.category,
            group=loaded.group,
            instance=plugin,
        )
        self._logger.info(f"Rebuilt plugin '{name}' with new config")

    async def _start_category(self, category: str) -> None:
        """
        Build and start all enabled plugins for a single category.

        Args:
            category (str): The config category.
        """
        group = PLUGIN_GROUPS[category]

        for plugin_name in self._cm.get(f"plugins.{category}", []):
            try:
                plugin: Plugin = self._registry.create(
                    group, plugin_name, **self._plugin_kwargs(plugin_name)
                )
                await plugin.start()

                self._plugins[plugin_name] = LoadedPlugin(
                    name=plugin_name,
                    category=category,
                    group=group,
                    instance=plugin,
                )
                self._logger.info(f"Started plugin '{plugin_name}' ({category})")
            except Exception:
                self._logger.exception(f"Failed to start plugin '{plugin_name}' ({category})")

    async def _start_renderer(self) -> None:
        """
        Build the configured renderer and pass it to a new ScreenManager.

        plugins.renderer is a list for consistency with the other categories,
        but only one renderer can be active. If multiple are active then only the
        first one is used
        """
        configured = self._cm.get("plugins.renderer", None)

        if not configured:
            self._logger.warning("No renderer created")
            return

        renderer_name = configured[0]
        renderer_config = self._cm.get(renderer_name)
        kwargs = dict(renderer_config) if isinstance(renderer_config, dict) else {}
        kwargs["data_dir"] = self._data_dir

        try:
            self._renderer = self._registry.create(
                PLUGIN_GROUPS["renderer"], renderer_name, **kwargs
            )
        except Exception:
            self._logger.exception(
                f"Failed to create renderer '{renderer_name}', continuing without a display"
            )
            self._renderer = None
            return

        try:
            self._screen_manager = ScreenManager(
                self._bus,
                self._registry,
                self._renderer,
                self._vm,
                cm=self._cm,
                asset_manager=self._asset_manager,
                data_dir=self._data_dir,
            )
            await self._screen_manager.start()
        except Exception:
            self._logger.exception(
                "Failed to start screen manager, continuing without a display"
            )
            self._screen_manager = None

    def _plugin_kwargs(self, plugin_name: str) -> dict[str, Any]:
        """
        Build the constructor kwargs for a plugin from its config section.

        Args:
            plugin_name (str): Entry point name of the plugin.

        Returns:
            dict[str, Any]: The plugin's config plus the shared core services.
        """
        kwargs = self._plugin_config(plugin_name)
        kwargs["bus"] = self._bus
        kwargs["data_dir"] = self._data_dir

        return kwargs

    def _plugin_config(self, plugin_name: str) -> dict[str, Any]:
        """
        A plugin's config section, with values coerced to its schema types.

        Args:
            plugin_name (str): Entry point name of the plugin.

        Returns:
            dict[str, Any]: The plugin's config, or an empty dict if it has none.
        """
        plugin_config = self._cm.get(plugin_name)
        config = dict(plugin_config) if isinstance(plugin_config, dict) else {}

        return self._registry.coerce(plugin_name, config)
