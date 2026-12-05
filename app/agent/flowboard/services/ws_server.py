"""Standalone WebSocket server for the Chrome extension bridge.

Kept separate from the FastAPI app to match flowkit's pattern — the
extension's `background.js` opens a WebSocket to the agent and POSTs
responses back over HTTP, and the two ports are independent.

The port is ``EXTENSION_WS_PORT`` (default 8355; the HTTP side defaults to
8434 via the Makefile). The extension hardcodes both, so moving either one
means editing ``extension/background.js`` and ``extension/manifest.json``
to match.
"""
from __future__ import annotations

import asyncio
import json
import logging

import websockets

from flowboard.config import EXTENSION_WS_PORT, WS_HOST
from flowboard.services.flow_client import flow_client

logger = logging.getLogger(__name__)


async def _handler(websocket) -> None:
    flow_client.add_extension(websocket)
    logger.info("extension connected from %s (total=%d)", getattr(websocket, "remote_address", "?"), len(flow_client._extensions))

    # Hand the extension the secret it needs to authenticate HTTP callbacks.
    try:
        await websocket.send(
            json.dumps({"type": "callback_secret", "secret": flow_client.callback_secret})
        )
        await websocket.send(json.dumps({"type": "please_report_projects"}))
    except Exception:  # noqa: BLE001
        logger.exception("failed to send callback_secret")

    try:
        async for raw in websocket:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning("invalid JSON from extension")
                continue
            try:
                await flow_client.handle_message(data, ws=websocket)
            except Exception:  # noqa: BLE001
                logger.exception("error handling extension message")
    except websockets.ConnectionClosed:
        pass
    finally:
        flow_client.remove_extension(websocket)
        logger.info("extension disconnected (remaining=%d)", len(flow_client._extensions))


async def run_ws_server() -> None:
    if WS_HOST in ("127.0.0.1", "localhost"):
        hosts: list[str] | str = ["127.0.0.1", "::1"]
        try:
            async with websockets.serve(_handler, hosts, EXTENSION_WS_PORT):
                logger.info(
                    "WebSocket server listening on ws://%s:%d (dual-stack %s)",
                    WS_HOST,
                    EXTENSION_WS_PORT,
                    ", ".join(hosts),
                )
                await asyncio.Future()  # run forever
        except OSError as exc:
            logger.warning(
                "Dual-stack WS bind (%s) failed (%s); falling back to %s:%d",
                hosts,
                exc,
                WS_HOST,
                EXTENSION_WS_PORT,
            )

    async with websockets.serve(_handler, WS_HOST, EXTENSION_WS_PORT):
        logger.info("WebSocket server listening on ws://%s:%d", WS_HOST, EXTENSION_WS_PORT)
        await asyncio.Future()  # run forever
