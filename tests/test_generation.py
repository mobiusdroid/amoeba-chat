"""Generation and prompt decisions without a terminal."""

from unittest.mock import Mock

import pytest

from amoeba.client import ServerError
from amoeba.db import load_meta
from amoeba.generation import GenerationService, collect_stream


def test_generate_stores_metadata_and_recommends_compaction(db, cfg, capsys):
    """Server counts calibrate subsequent prompts and drive the compaction decision."""
    cid = db.create_chat()
    db.add_message(cid, "user", "q" * 3000)
    client = Mock()
    client.n_ctx.return_value = 1600
    client.model_name.return_value = "model"
    timings = {"prompt_n": 700, "cache_n": 300, "predicted_n": 100}
    client.stream_chat.return_value = [
        ("reasoning", "thought"), ("content", "answer"),
        ("done", {"finish_reason": "stop", "timings": timings}),
    ]
    service = GenerationService(cfg, db, client)
    prompts = []
    outcome = service.generate(cid, on_context=prompts.append)
    assert outcome.compact_reason == "context 92% full"
    assert service.est.chars_per_token == prompts[0].chars / 1000
    reply = db.messages(cid)[-1]
    assert (reply["content"], reply["reasoning"], reply["model"]) == ("answer", "thought", "model")
    assert load_meta(reply) == {"finish_reason": "stop", "timings": timings,
                                "client_timings": outcome.reply.client_timings}
    assert "first_visible_ms" not in outcome.reply.client_timings
    assert capsys.readouterr().out == ""


def test_side_question_leaves_messages_alone(db, cfg):
    """A temporary instruction merges with an unanswered user message."""
    cid = db.create_chat()
    db.add_message(cid, "user", "question")
    client = Mock()
    client.n_ctx.return_value = 8192
    client.stream_chat.return_value = [("content", "short title")]
    service = GenerationService(cfg, db, client)
    result = service.ask_side_question(cid, "title please", max_tokens=32)
    assert result.text == "short title"
    call = client.stream_chat.call_args
    assert call.args[0][-1] == {"role": "user", "content": "question\n\ntitle please"}
    assert call.kwargs == {"max_tokens": 32, "chat_template_kwargs": {"enable_thinking": False}}
    assert [m["content"] for m in db.messages(cid)] == ["question"]


@pytest.mark.parametrize("failure", [KeyboardInterrupt(), ServerError("offline")])
def test_stream_preserves_partial_text(failure):
    """Retain partial text and distinguish cancellation from a server error.

    Args:
        failure: Exception raised after part of the response.
    """
    def events():
        """Yield one event and then simulate an incomplete stream.

        Yields:
            The text before the failure.
        """
        yield "content", "partial"
        raise failure

    client = Mock()
    client.stream_chat.return_value = events()
    display = Mock()
    result = collect_stream(client, [], display)
    display.assert_called_once_with("content", "partial")
    assert result.text == "partial"
    assert result.interrupted == isinstance(failure, KeyboardInterrupt)
    assert result.error == (None if result.interrupted else "offline")
