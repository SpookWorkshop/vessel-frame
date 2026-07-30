"""Vessel Frame Admin server.

Exposes REST endpoints for configuration and plugin management and serves the
single-page admin UI.

Run via:
    uvicorn web_admin.main:app --host 127.0.0.1 --port 8000
"""

import asyncio
from contextlib import suppress
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from vf_core.app_control import AppControl
from vf_core.config_manager import ConfigManager
from vf_core.network_manager import NetworkManager
from vf_core.plugin_manager import PluginManager
from vf_core.plugin_registry import PluginRegistry
from vf_core.web_admin.api import auth, system
from vf_core.web_admin.auth import get_or_create_secret_key

from .api import config, network, plugins

app = FastAPI(title="Vessel Frame Admin Panel")

# Mount API routes
app.include_router(auth.router, prefix="/api/auth", tags=["auth"])
app.include_router(config.router, prefix="/api/config", tags=["config"])
app.include_router(plugins.router, prefix="/api/plugins", tags=["plugins"])
app.include_router(system.router, prefix="/api/system", tags=["system"])
app.include_router(network.router, prefix="/api/network", tags=["network"])

# Serve static files (includes dist/ subdirectory for built assets)
static_dir = Path(__file__).parent / "static"
dist_dir = static_dir / "dist"
app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.get("/{path:path}")
async def spa(path: str):
    """Serve the Preact SPA for all non-API routes (client-side routing)."""
    return FileResponse(dist_dir / "index.html")


async def start_admin_server(
    config_manager: ConfigManager,
    plugin_registry: PluginRegistry,
    plugin_manager: PluginManager,
    network_manager: NetworkManager,
    app_control: AppControl,
    host: str = "127.0.0.1",
    port: int = 8000,
) -> None:
    """
    Start the admin server.

    Attaches the shared services from core to app.state for use by API routes.

    Args:
        config_manager (ConfigManager): Shared configuration manager instance.
        plugin_registry (PluginRegistry): Shared plugin registry instance.
        plugin_manager (PluginManager): Shared plugin manager instance.
        network_manager (NetworkManager): Shared network manager instance.
        app_control (AppControl): Shared stop/restart control.
        host (str, optional): Host address to bind. Defaults to "127.0.0.1".
        port (int, optional): TCP port to listen on. Defaults to 8000.
    """
    secret_key = get_or_create_secret_key()

    app.state.config_manager = config_manager
    app.state.plugin_registry = plugin_registry
    app.state.plugin_manager = plugin_manager
    app.state.network_manager = network_manager
    app.state.app_control = app_control
    app.state.secret_key = secret_key

    config = uvicorn.Config(app, host=host, port=port, log_level="info")
    server = uvicorn.Server(config)
    server.install_signal_handlers = False

    serve_task = asyncio.create_task(server.serve())
    stop_task = asyncio.create_task(app_control.wait())

    await asyncio.wait({serve_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)

    stop_task.cancel()
    with suppress(asyncio.CancelledError):
        await stop_task

    server.should_exit = True
    await serve_task
