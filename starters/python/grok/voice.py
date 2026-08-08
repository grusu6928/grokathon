"""Realtime speech-to-speech over WebSocket. This is protocol-level — it
wires session config, event send/receive, and tool-call handling correctly
per the Grok Voice Agent spec. Mic capture / speaker playback are left to
the caller (platform-specific), so this is testable with text input before
any audio hardware is wired up.

This module is async (the `websockets` library requires it) — every call
into a VoiceSession happens inside `async def` functions, driven by
`asyncio.run(...)` at the entry point. If that's unfamiliar: think of
`await` as "pause here until this finishes, but let other async tasks run
meanwhile" — you don't need more than that to use this file as-is.
"""
import json
from typing import Any, AsyncIterator, Optional

import websockets

from . import config


class VoiceSession:
    def __init__(self, ws: websockets.ClientConnection):
        self._ws = ws

    @classmethod
    async def connect(
        cls,
        instructions: str,
        voice: str = "eve",
        tools: Optional[list[dict]] = None,
    ) -> "VoiceSession":
        host = config.BASE_URL.split("://", 1)[-1].rstrip("/")
        url = f"wss://{host}/realtime?model=grok-voice-latest"
        ws = await websockets.connect(
            url, additional_headers={"Authorization": f"Bearer {config.API_KEY}"}
        )
        session = cls(ws)
        await session._send(
            {
                "type": "session.update",
                "session": {
                    "voice": voice,
                    "instructions": instructions,
                    "turn_detection": {"type": "server_vad"},
                    "audio": {
                        "input": {"format": {"type": "audio/pcm", "rate": 24000}},
                        "output": {"format": {"type": "audio/pcm", "rate": 24000}},
                    },
                    "tools": tools or [],
                },
            }
        )
        return session

    async def _send(self, event: dict[str, Any]) -> None:
        await self._ws.send(json.dumps(event))

    async def send_text(self, text: str) -> None:
        """Sends a text turn — useful for testing without a mic."""
        await self._send(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            }
        )
        await self._send({"type": "response.create"})

    async def submit_tool_result(self, call_id: str, result: str) -> None:
        """Answers a response.function_call_arguments.done event and
        resumes the response."""
        await self._send(
            {
                "type": "conversation.item.create",
                "item": {"type": "function_call_output", "call_id": call_id, "output": result},
            }
        )
        await self._send({"type": "response.create"})

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        """Yields every server event until the connection closes."""
        async for raw in self._ws:
            try:
                yield json.loads(raw)
            except json.JSONDecodeError:
                continue

    async def close(self) -> None:
        await self._ws.close()


def function_tool(name: str, description: str, parameters: dict) -> dict:
    """Shape a tool definition for the `tools=` list passed to connect()."""
    return {"type": "function", "name": name, "description": description, "parameters": parameters}
