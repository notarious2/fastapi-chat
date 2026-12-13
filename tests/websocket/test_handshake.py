import pytest

from src.models import User
from tests.websocket.asgi_websocket import WebSocketRejected


async def test_handshake_succeeds_from_allowed_origin(connect_ws, bob_user: User):
    ws = await connect_ws(bob_user, origin="http://localhost:3000")
    await ws.send_json({"type": "unknown"})
    error = await ws.receive_until(lambda message: message.get("status") == "error")
    assert error["message"] == "Type: unknown was not found"


async def test_handshake_succeeds_without_origin_header(connect_ws, bob_user: User):
    await connect_ws(bob_user, origin=None)


async def test_handshake_is_rejected_from_foreign_origin(connect_ws, bob_user: User):
    with pytest.raises(WebSocketRejected) as excinfo:
        await connect_ws(bob_user, origin="https://evil.example")

    assert excinfo.value.args[0]["type"] == "websocket.close"
    assert excinfo.value.args[0]["code"] == 1008


async def test_handshake_is_rejected_without_access_token(connect_ws):
    with pytest.raises(WebSocketRejected):
        await connect_ws(None)
