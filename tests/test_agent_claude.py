"""The agent on Claude, against a stand-in for the SDK's client: no CLI and no model."""

import asyncio
import base64

from claude_agent_sdk import ResultMessage

from optopus_studio.agent import TurnResult
from optopus_studio.agent_claude import ClaudeBackend


class Client:
    """What ``ClaudeBackend.turn`` uses of the SDK's client; it keeps what it was sent."""

    def __init__(self):
        self.sent = []

    async def query(self, prompt):
        self.sent += [prompt] if isinstance(prompt, str) else [m async for m in prompt]

    async def receive_response(self):
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="s",
        )


def turn(tmp_path, *args) -> list:
    async def main():
        backend = ClaudeBackend([], tmp_path, None)
        backend.client = Client()
        assert [e async for e in backend.turn(*args)] == [TurnResult(session_id="s")]
        return backend.client.sent

    return asyncio.run(main())


def test_claude_is_shown_the_images_of_a_message(tmp_path):
    image = tmp_path / "plan.jpg"
    image.write_bytes(b"\xff\xd8\xff")
    (message,) = turn(tmp_path, "read this", [image])
    assert message["type"] == "user"
    source = {
        "type": "base64",
        "media_type": "image/jpeg",
        "data": base64.b64encode(b"\xff\xd8\xff").decode(),
    }
    assert message["message"] == {
        "role": "user",
        "content": [{"type": "image", "source": source}, {"type": "text", "text": "read this"}],
    }


def test_a_message_without_images_is_sent_as_text(tmp_path):
    assert turn(tmp_path, "hi") == ["hi"]
