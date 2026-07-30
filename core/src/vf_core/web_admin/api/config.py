import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from vf_core.config_manager import ConfigManager
from vf_core.plugin_manager import PluginManager
from vf_core.plugin_registry import PluginRegistry
from vf_core.plugin_types import GROUP_SCHEMAS, ConfigField, ConfigFieldType
from vf_core.web_admin.dependencies import (
    get_config_manager,
    get_plugin_manager,
    get_plugin_registry,
    verify_token,
)

logger = logging.getLogger(__name__)
router = APIRouter()


class ConfigUpdate(BaseModel):
    path: str
    value: Any


class ConfigValueResponse(BaseModel):
    path: str
    value: Any


class ConfigUpdateResponse(BaseModel):
    success: bool
    path: str
    value: Any
    applied: bool = False
    restart_required: bool = True


@router.get("/", dependencies=[Depends(verify_token)])
async def get_full_config(cm: ConfigManager = Depends(get_config_manager)):
    """
    Return the entire config as a dictionary.

    Args:
        cm (ConfigManager): Injected config manager dependency.

    Returns:
        dict[str, Any]: Deep copy of the full config.
    """
    return cm.get_all()


@router.get("/{path:path}", response_model=ConfigValueResponse, dependencies=[Depends(verify_token)])
async def get_config_value(path: str, cm: ConfigManager = Depends(get_config_manager)):
    """
    Retrieve a specific config value by its path.

    Args:
        path (str): Dot-separated config key path (e.g., "plugin.option").
        cm (ConfigManager): Injected configuration manager dependency.

    Returns:
        ConfigValueResponse: The requested config path and its value.

    Raises:
        HTTPException: If the specified path does not exist (404).
    """
    if not cm.has(path):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Config path '{path}' not found")

    value = cm.get(path)
    return {"path": path, "value": value}


@router.put("/", response_model=ConfigUpdateResponse, dependencies=[Depends(verify_token)])
async def update_config(
    update: ConfigUpdate,
    cm: ConfigManager = Depends(get_config_manager),
    registry: PluginRegistry = Depends(get_plugin_registry),
    pm: PluginManager = Depends(get_plugin_manager),
):
    """
    Update a config value and save the changes.

    Validates the config path against known plugin schemas, applies the new
    value, and saves the updated config file. If the plugin supports updates
    without restarts, the data is also passed to the instance so it can be processed.

    Args:
        update (ConfigUpdate): The config path and value to update.
        cm (ConfigManager): Injected config manager dependency.
        registry (PluginRegistry): Injected plugin registry dependency.
        pm (PluginManager): Injected plugin manager dependency.

    Returns:
        ConfigUpdateResponse: Confirmation of the updated value.

    Raises:
        HTTPException: If the path is invalid or an error occurs during update.
    """

    # Validate path
    if not update.path or not update.path.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Config path cannot be empty")

    if len(update.path) > 200:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Config path too long")

    if not _is_valid_config_path(update.path, registry):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid config path '{update.path}'. Path must match a field in the plugin's schema.",
        )

    try:
        value = _coerce_config_value(update.path, update.value, registry)
        cm.set(update.path, value)
        cm.save()
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e

    # Always save (even if plugin instance couldn't be updated) to changes persist after restart
    plugin_name, field_key = update.path.split(".", 1)
    try:
        applied = pm.config_changed(plugin_name, field_key)
    except Exception:
        logger.exception(f"Failed to notify plugin manager about '{update.path}'")
        applied = False

    return {
        "success": True,
        "path": update.path,
        "value": value,
        "applied": applied,
        "restart_required": not applied,
    }


def _require_dict_keys(value: Any, keys: tuple[str, ...], label: str) -> None:
    """Raise ValueError if value is not a dict or is missing any of the required keys."""
    if not isinstance(value, dict):
        raise ValueError(f"{label} value must be a dict with keys: {', '.join(keys)}")
    missing = [k for k in keys if k not in value]
    if missing:
        raise ValueError(f"{label} value missing required keys: {', '.join(missing)}")


def _coerce_config_value(path: str, value: Any, registry: PluginRegistry) -> Any:
    """
    Coerce a config value to the type declared in the plugin's schema.

    Falls back to returning the value unchanged if the schema or field cannot
    be found, or if coercion fails.
    """
    parts = path.split(".", 1)
    if len(parts) != 2:
        return value

    plugin_name, field_key = parts

    try:
        schema_func = registry.load_factory(GROUP_SCHEMAS, plugin_name)
        schema = schema_func()
        field: ConfigField | None = next(
            (f for f in schema.fields if f.key == field_key), None
        )
        if field is None:
            return value

        ft = field.field_type
        if ft == ConfigFieldType.INTEGER:
            return int(value)
        elif ft == ConfigFieldType.FLOAT:
            return float(value)
        elif ft == ConfigFieldType.BOOLEAN:
            if isinstance(value, bool):
                return value
            return str(value).lower() in ("true", "1", "yes")
        elif ft in (ConfigFieldType.STRING, ConfigFieldType.COLOUR,
                    ConfigFieldType.FILE, ConfigFieldType.SELECT):
            return str(value)
        elif ft == ConfigFieldType.ZONE:
            _require_dict_keys(value, ("lat", "lon", "rad"), "Zone")
            return {
                "lat": float(value["lat"]),
                "lon": float(value["lon"]),
                "rad": float(value["rad"]),
            }
        elif ft == ConfigFieldType.BBOX:
            _require_dict_keys(value, ("min_lon", "min_lat", "max_lon", "max_lat"), "Bbox")
            return {
                "min_lon": float(value["min_lon"]),
                "min_lat": float(value["min_lat"]),
                "max_lon": float(value["max_lon"]),
                "max_lat": float(value["max_lat"]),
            }
        # JSON and unknown types: return as-is
        return value
    except ValueError:
        raise
    except Exception:
        logger.warning(f"Failed to coerce config value for '{path}', using raw value")
        return value


def _is_valid_config_path(path: str, registry: PluginRegistry) -> bool:
    """
    Check whether a config path corresponds to a valid plugin schema field.

    Splits the path into plugin name and field key, then verifies that the
    field exists in the plugin's configuration schema if available.

    Args:
        path (str): Dot-separated config path.
        registry (PluginRegistry): Plugin registry used to load plugin schemas.

    Returns:
        bool: True if the path is valid, False otherwise.
    """
    parts = path.split(".", 1)

    if len(parts) != 2:
        return False

    plugin_name, field_key = parts

    # Try to load the plugin's schema
    try:
        schema_func = registry.load_factory(GROUP_SCHEMAS, plugin_name)
        schema = schema_func()

        # Check if field_key exists in schema
        valid_keys = {field.key for field in schema.fields}
        return field_key in valid_keys

    except KeyError:
        # No schema found for this plugin
        logger.warning(f"No schema found for plugin '{plugin_name}'")
        return False
    except Exception:
        logger.exception(f"Error loading schema for plugin '{plugin_name}'")
        return False
