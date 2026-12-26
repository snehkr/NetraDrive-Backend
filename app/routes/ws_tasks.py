import asyncio
import json

from pymongo.errors import PyMongoError
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect

from app.auth.auth import user_from_access_token
from app.services.transfer_manager import transfer_manager
from app.services.ws_manager import ws_manager

router = APIRouter(prefix="/ws")

AUTH_TIMEOUT = 10
PING_INTERVAL = 30
UNAUTHORIZED = 4401


async def authenticate(ws: WebSocket) -> tuple[str, str] | None:
    """
    Browsers can't set headers on a WebSocket, and a token in the URL would end
    up in access logs, so the client sends it as its first message.
    """
    try:
        message = await asyncio.wait_for(ws.receive_json(), AUTH_TIMEOUT)
        token = message["token"]
        return (await user_from_access_token(token)).username, token
    except (
        HTTPException,
        asyncio.TimeoutError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return None


async def keep_alive(ws: WebSocket, username: str, token: str):
    while True:
        await asyncio.sleep(PING_INTERVAL)
        try:
            await user_from_access_token(token)
            await ws.send_text(json.dumps({"event": "ping"}))
        except HTTPException:
            ws_manager.disconnect(username, ws)
            await ws.close(code=UNAUTHORIZED)
            return
        except PyMongoError:
            ws_manager.disconnect(username, ws)
            await ws.close(code=1011)
            return
        except (WebSocketDisconnect, RuntimeError, OSError):
            return


@router.websocket("/tasks")
async def websocket_tasks(ws: WebSocket):
    """
    Live transfer updates. Send {"token": "<access token>"} first; the server
    answers with a "snapshot" event, then one event per change.
    """
    await ws.accept()
    try:
        auth = await authenticate(ws)
    except WebSocketDisconnect:
        return
    if auth is None:
        await ws.close(code=UNAUTHORIZED)
        return

    username, token = auth
    ws_manager.connect(username, ws)
    ping = asyncio.create_task(keep_alive(ws, username, token))
    try:
        tasks = transfer_manager.get_tasks_for_ui(username)
        await ws.send_text(json.dumps({"event": "snapshot", "tasks": tasks}))
        while True:  # Nothing else is expected, but this notices a disconnect
            await ws.receive_text()
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        ping.cancel()
        ws_manager.disconnect(username, ws)
