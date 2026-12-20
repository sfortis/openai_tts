"""Tests for splitting a reply that arrived complete (#83).

This module imports nothing from Home Assistant. It needs the
``sentence-stream`` package, which the integration lists as a
requirement and the test job installs.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "openai_tts"))

from streaming import pipelined_audio_stream

REPLY = (
    "She is at home. She has been home since nine o'clock. "
    "The kitchen light is on. The front door is locked. "
    "The heating is set to twenty degrees."
)


def _run(text: str, **kwargs) -> tuple[list[str], dict]:
    """Feed ``text`` as one chunk and return the text of each request."""
    requests: list[str] = []
    stats: dict = {}

    async def message_gen():
        yield text

    async def synthesize(part: str):
        requests.append(part)
        yield b"\x00\x00"

    def create_task(coro, name):
        return asyncio.get_running_loop().create_task(coro, name=name)

    async def run():
        async for _ in pipelined_audio_stream(
            message_gen(), synthesize, "pcm", create_task, stats, **kwargs
        ):
            pass

    asyncio.run(run())
    return requests, stats


def test_complete_reply_goes_out_as_one_request_by_default():
    """``openai_tts.say`` depends on this: one request, one measurable clip."""
    requests, stats = _run(REPLY)
    assert len(requests) == 1
    assert stats["single_request"] is True


def test_split_sends_the_first_sentence_alone():
    requests, stats = _run(REPLY, split_when_complete=True)
    assert requests[0] == "She is at home."
    assert len(requests) > 1
    assert stats["single_request"] is False
    # Nothing is lost or repeated between the requests.
    assert " ".join(requests).split() == REPLY.split()


def test_split_leaves_a_single_sentence_alone():
    requests, stats = _run("The front door is locked.", split_when_complete=True)
    assert requests == ["The front door is locked."]
    assert stats["single_request"] is True
