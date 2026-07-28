from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from PIL import Image


def require_plugin_args(**kwargs: Any) -> None:
    """
    Validate that all provided plugin arguments are not None.

    Should be called at the top of a plugin's __init__ to catch missing
    required arguments early with a clear error message.

    Args:
        **kwargs: Argument names and their values to validate.

    Raises:
        ValueError: If any of the provided arguments are None, lists all
            missing argument names in the error message.
    """
    missing = [name for name, value in kwargs.items() if value is None]
    if missing:
        raise ValueError(f"Missing required plugin arguments: {', '.join(missing)}")


# Plugin discovery via setuptools entry points
# Plugins register themselves in pyproject.toml under these groups
GROUP_SOURCES = "vesselframe.plugins.messagesource"
GROUP_PROCESSORS = "vesselframe.plugins.messageprocessors"
GROUP_CONTROLLERS = "vesselframe.plugins.controllers"
GROUP_RENDERER = "vesselframe.plugins.renderer"
GROUP_SCREENS = "vesselframe.plugins.screens"
GROUP_SCHEMAS = "vesselframe.config.schemas"

# Maps the plugin category used in config and admin panel
# to the entry point group for each plugin category
PLUGIN_GROUPS = {
    "sources": GROUP_SOURCES,
    "processors": GROUP_PROCESSORS,
    "renderer": GROUP_RENDERER,
    "screens": GROUP_SCREENS,
    "controllers": GROUP_CONTROLLERS,
}


@runtime_checkable
class Plugin(Protocol):
    async def start(self) -> None: ...
    async def stop(self) -> None: ...


@runtime_checkable
class RendererPlugin(Protocol):
    """
    Protocol for plugins that render visual output.

    Renderers provide a canvas, fonts, and color palette for screens to use,
    and handle the final output (saving to file, displaying on screen, etc).
    """

    MIN_RENDER_INTERVAL: int

    @property
    def canvas(self) -> "Image.Image":
        """PIL Image canvas for screens to draw on."""
        ...

    @property
    def palette(self) -> dict[str, str]:
        """Color palette with keys: background, foreground, line, text, accent."""
        ...

    def clear(self) -> None:
        """Clear the canvas to background color."""
        ...

    async def flush(self) -> None:
        """Output the current canvas (save to file, update display, etc)."""
        ...


@runtime_checkable
class ConfigurablePlugin(Protocol):
    """
    Protocol for plugins that can take new config without being rebuilt.

    If a plugin can react to config updates without a restart then it
    should implement this. The function is called with the new config
    any time it changes. The whole new config is passed in so not all
    of the values will be different.

    Plugins that can't react without a restart shouldn't implement it. The
    system will be destroyed and recreated as a fresh instance.
    """

    async def apply_config(self, config: dict[str, Any]) -> None:
        """Apply a new config section to this running plugin."""
        ...


@runtime_checkable
class ScreenPlugin(Protocol):
    async def activate(self) -> None:
        """Set this screen plugin as the currently active screen"""
        ...

    async def deactivate(self) -> None:
        """Set the screen to deactivated and no longer expect it to update"""
        ...


class ConfigFieldType(Enum):
    STRING = "string"
    INTEGER = "integer"
    FLOAT = "float"
    BOOLEAN = "boolean"
    SELECT = "select"
    COLOUR = "colour"
    FILE = "file"
    JSON = "json"
    ZONE = "zone"
    BBOX = "bbox"


@dataclass
class ConfigField:
    key: str
    label: str
    field_type: ConfigFieldType
    default: Any
    required: bool = True
    description: str = ""
    options: list[Any] | None = None  # For SELECT
    validation: dict[str, Any] | None = None
    restart_required: bool = True # Whether restart is essential for changes to be applied

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "label": self.label,
            "type": self.field_type.value,
            "default": self.default,
            "required": self.required,
            "description": self.description,
            "options": self.options,
            "validation": self.validation,
            "restart_required": self.restart_required,
        }


@dataclass
class ConfigSchema:
    plugin_name: str
    plugin_type: str
    fields: list[ConfigField]

    def to_dict(self) -> dict:
        return {
            "plugin_name": self.plugin_name,
            "plugin_type": self.plugin_type,
            "fields": [f.to_dict() for f in self.fields],
        }
