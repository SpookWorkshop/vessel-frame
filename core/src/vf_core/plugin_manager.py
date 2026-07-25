"""PluginManager creates and holds refs to active plugin instances.

Screens are the exception because they're ScreenManager, which handles
activation and navigation. PluginManager holds a ScreenManager instace
and delegates screen actions to it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .asset_manager import AssetManager
from .config_manager import ConfigManager
from .message_bus import MessageBus
from .plugin_registry import PluginRegistry
from .plugin_types import PLUGIN_GROUPS, Plugin, RendererPlugin, ScreenPlugin
from .screen_manager import ScreenManager
from .vessel_manager import VesselManager

# Categories whose plugins are managed by plugin manager.
# Renderers are singletons with no start/stop, screens are managed
# by ScreenManager, everything else should be managed here.
SIMPLE_CATEGORIES = ("sources", "processors", "controllers")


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

        # Insertion-ordered, shutdown works through the categories in start order.
        self._plugins: dict[str, LoadedPlugin] = {}
        self._renderer: RendererPlugin | None = None
        self._screen_manager: ScreenManager | None = None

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
        plugin_config = self._cm.get(plugin_name)
        kwargs = dict(plugin_config) if isinstance(plugin_config, dict) else {}
        kwargs["bus"] = self._bus
        kwargs["data_dir"] = self._data_dir

        return kwargs
