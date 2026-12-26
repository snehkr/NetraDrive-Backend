# app/services/ws_manager.py
from typing import Dict, List

from fastapi import WebSocket


class WebSocketManager:
    def __init__(self):
        self.active_connections: Dict[str, List[WebSocket]] = {}

    def connect(self, user_id: str, ws: WebSocket):
        """Register a socket that was already accepted and authenticated."""
        self.active_connections.setdefault(user_id, []).append(ws)

    def disconnect(self, user_id: str, ws: WebSocket):
        connections = self.active_connections.get(user_id, [])
        if ws in connections:
            connections.remove(ws)
        if not connections:
            self.active_connections.pop(user_id, None)

    async def revoke(self, user_id: str):
        for ws in self.active_connections.pop(user_id, []):
            try:
                await ws.close(code=4401)
            except (RuntimeError, OSError):
                pass

    async def send_to_user(self, user_id: str, message: str):
        """Send message to all WS clients of a user"""
        # Copy: sockets can come and go while we await each send
        for ws in list(self.active_connections.get(user_id, [])):
            if ws not in self.active_connections.get(user_id, []):
                continue
            try:
                await ws.send_text(message)
            except Exception:
                self.disconnect(user_id, ws)


ws_manager = WebSocketManager()
