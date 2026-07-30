"""
Vessel Frame

Starts core services, loads plugins, and runs the web admin.
Usage:
    vf --config config.toml --db db.sqlite --log-level INFO
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from functools import partial
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .app_control import AppControl
from .asset_manager import AssetManager
from .config_manager import ConfigManager
from .message_bus import MessageBus
from .network_manager import NetworkManager
from .plugin_manager import PluginManager
from .plugin_registry import PluginRegistry
from .vessel_manager import VesselManager
from .vessel_repository import VesselRepository
from .web_admin import auth
from .web_admin.main import start_admin_server

# How long to wait for clean shutdown before forcing it
ADMIN_SHUTDOWN_TIMEOUT = 5.0


def _default_data_dir() -> Path:
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "vessel-frame"
        return Path.home() / "AppData" / "Local" / "vessel-frame"
    return Path("/var/lib/vessel-frame")


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse command-line arguments.

    Args:
        argv (list[str] | None): Optional list of arguments. If None, uses sys.argv.

    Returns:
        argparse.Namespace: Parsed arguments.
    """
    parser = argparse.ArgumentParser(prog="vessel-frame")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--db", type=Path, default=Path("db.sqlite"))
    parser.add_argument("--data-dir", type=Path, default=_default_data_dir())
    parser.add_argument("--log-level", default="INFO", help="DEBUG, INFO, WARNING, ERROR")
    parser.add_argument("--log-path", type=Path, default=Path("vessel_frame.log"))
    return parser.parse_args(argv)


def _log_admin_status(
    task: asyncio.Task, logger: logging.Logger, control: AppControl
) -> None:
    """
    Log the outcome if the admin server exits unexpectedly.

    Logs a warning when the task stops cleanly but unexpectedly and logs an
    exception on crash.
    """
    if task.cancelled() or control.stopping:
        # Requested shutdown or restart - nothing to report
        return

    try:
        task.result()
        logger.warning("Admin server stopped unexpectedly but cleanly")
    except Exception:
        logger.exception(
            "Admin server crashed - admin panel unavailable but data processing continues"
        )


def _init_logger(level: str, log_path: Path):
    """
    Configure root logging with console and optional rotating file output.

    Sets a formatter, clears existing handlers, and attaches a stream handler.
    If a log path is provided, also attaches a rotating file handler.

    Args:
        level (str): Log level name (e.g., "DEBUG", "INFO", "WARNING", "ERROR").
        log_path (Path): Path to the log file. If falsy, file logging is skipped.
    """
    logger: logging.Logger = logging.getLogger()

    logger.handlers.clear()
    logger.setLevel(level.upper())

    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    logger.addHandler(stream)

    if log_path:
        try:
            file_handler = RotatingFileHandler(
                log_path, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
            )
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
        except Exception:
            logging.getLogger(__name__).exception("Failed to set up file logging")


async def run(argv: list[str] | None = None) -> int:
    """Application entry coroutine: start services, load plugins and run until stopped.

    Args:
        argv (list[str] | None): Optional CLI arguments.

    Returns:
        int: Process exit code (0 on success, non-zero on startup failure).
    """
    args = _parse_args(argv)

    _init_logger(args.log_level, args.log_path)
    logger = logging.getLogger(__name__)

    # Handles requests to stop or restart, from signals or the admin panel
    control = AppControl()
    config_manager = ConfigManager(args.config)
    bus = MessageBus()
    plugin_registry = PluginRegistry()
    vessel_repo = VesselRepository(args.db)
    vessel_manager = VesselManager(bus, vessel_repo)
    network_manager = NetworkManager()
    asset_manager = AssetManager(Path(__file__).parent / "assets")

    auth.init(args.data_dir)

    try:
        config_manager.load()
    except Exception:
        logger.exception(f"Failed to load config from {args.config}")
        return 1

    plugin_manager = PluginManager(
        registry=plugin_registry,
        config_manager=config_manager,
        bus=bus,
        vessel_manager=vessel_manager,
        asset_manager=asset_manager,
        data_dir=args.data_dir,
    )

    admin_task: asyncio.Task | None = None

    try:
        admin_task = asyncio.create_task(start_admin_server(config_manager, plugin_registry, plugin_manager, network_manager, control, host="0.0.0.0"))
        admin_task.add_done_callback(
            partial(_log_admin_status, logger=logger, control=control)
        )

        await vessel_repo.start()
        await vessel_manager.start()

        await plugin_manager.start()

        logger.info("System running. Press Ctrl+C to stop.")

        if sys.platform != "win32":
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, control.request_shutdown)

        await control.wait()
    except KeyboardInterrupt:
        logger.info("Received shutdown signal")
    finally:
        if control.restart_requested:
            logger.info("Restarting - the service manager will start a new process...")
        logger.info("Shutting down...")

        # If we got here via an exception rather than a request, the admin server
        # is still waiting on the control, so tell it to wind down too.
        if not control.stopping:
            control.request_shutdown()

        await vessel_repo.stop()
        await vessel_manager.stop()

        # Stop the admin server. It closes itself once the control is set, so
        # give it a moment to drain connections before forcing the issue.
        logger.info("Stopping admin server...")
        if admin_task is not None and not admin_task.done():
            try:
                await asyncio.wait_for(admin_task, timeout=ADMIN_SHUTDOWN_TIMEOUT)
            except TimeoutError:
                logger.warning("Admin server did not stop in time, cancelled it")
            except asyncio.CancelledError:
                pass

        # Cleanup all plugins
        logger.info("Stopping plugins...")
        await plugin_manager.stop()
        await bus.shutdown()

        logger.info("Shutdown complete.")
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return asyncio.run(run(argv))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
