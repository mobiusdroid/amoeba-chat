"""Deterministic timing for interactive and interrupted replies."""

from unittest.mock import Mock

import pytest
from conftest import headless_repl

from amoeba import performance, repl
from amoeba.client import ServerError
from amoeba.db import load_meta


@pytest.fixture
def clock(monkeypatch):
    """Replace the monotonic clock with a value the fake server can advance.

    Args:
        monkeypatch: Restores the production clock after each test.

    Returns:
        A callable whose return_value is measured in seconds.
    """
    now = Mock(return_value=100.0)
    monkeypatch.setattr(performance, "monotonic", now)
    return now


@pytest.mark.parametrize("retry", [False, True])
def test_turn_timing_includes_only_the_remaining_background_wait(
        cfg, db, clock, monkeypatch, capsys, retry):
    """A wait, prompt read, hidden thinking and buffered word have separate boundaries.

    Args:
        cfg: Chat settings.
        db: Temporary storage.
        clock: Controllable monotonic time.
        monkeypatch: Enables terminal wrapping.
        capsys: Terminal output.
        retry: Whether to exercise command dispatch or a normal send.
    """
    monkeypatch.setattr(repl, "TTY", True)
    cid = db.create_chat()
    client = Mock()
    client.n_ctx.return_value = 8192
    client.model_name.return_value = "test"
    r = headless_repl(db, cid, cfg, client)
    r.commands = {"retry": r.cmd_retry}
    worker = Mock()
    worker.is_alive.side_effect = [True, True, False, False]
    worker.join.side_effect = lambda timeout: setattr(clock, "return_value", 102.0)
    r.bg = {"thread": worker, "status": "working", "result": None, "chat_id": cid}
    timings = {"prompt_n": 20, "cache_n": 80, "prompt_ms": 900, "predicted_n": 50,
               "predicted_per_second": 5.5}

    def stream(messages):
        """Emit one word held by the wrapper until the stream closes.

        Args:
            messages: Prepared chat prompt.

        Yields:
            Progress, hidden reasoning, answer and server totals.
        """
        clock.return_value = 102.25
        yield "progress", {"processed": 1, "total": 20}
        clock.return_value = 103
        yield "reasoning", "private thought"
        clock.return_value = 107
        yield "content", "hello"
        clock.return_value = 109
        yield "done", {"timings": timings, "finish_reason": "stop"}

    client.stream_chat.side_effect = stream
    if retry:
        db.add_message(cid, "user", "hello")
        db.add_message(cid, "assistant", "previous")
        r.dispatch("/retry")
    else:
        r.send("hello")
    meta = load_meta(db.messages(cid)[-1])
    assert meta["timings"] == timings
    m = meta["client_timings"]
    assert m["compaction_wait_ms"] == m["request_start_ms"] == 2000
    assert m["server_wait_ms"] == 250 and m["first_token_ms"] == 3000
    assert m["first_content_ms"] == 7000 and m["first_visible_ms"] == 9000
    assert m["thinking_ms"] == 4000 and m["answer_ms"] == 2000 and m["total_ms"] == 9000
    out = capsys.readouterr().out
    assert "private thought" not in out
    for text in ("compaction wait 2.0s", "server wait 250ms", "first token 3.0s",
                 "first visible 9.0s", "thinking 4.0s", "answer 2.0s", "total 9.0s",
                 "100 / 8,192 tok", "20 new", "80 cached", "prompt 900ms",
                 "generated 50 tok", "server 5.5 tok/s"):
        assert text in out


def test_first_visible_ignores_styles_and_thinking(clock):
    """Only nonblank flushed answer text sets the visible milestone.

    Args:
        clock: Controllable monotonic time.
    """
    timer = performance.TurnTimer()
    timer.request()
    timer.event("reasoning")
    timer.displayed("visible reasoning")
    clock.return_value = 101
    timer.event("content")
    timer.displayed("\x1b[1m   \n\x1b[0m")
    clock.return_value = 102
    timer.displayed("visible")
    clock.return_value = 103
    timer.displayed("more")
    timer.event("reasoning")
    clock.return_value = 104
    timer.event("content")
    clock.return_value = 105
    timer.stream_finished()
    result = timer.finish()
    assert result["first_visible_ms"] == 2000
    assert result["thinking_ms"] == 2000 and result["answer_ms"] == 3000


@pytest.mark.parametrize("failure", [KeyboardInterrupt(), ServerError("offline")])
def test_partial_response_without_server_stats(cfg, db, clock, capsys, failure):
    """Interrupted thinking has no fabricated visible answer or server speed.

    Args:
        cfg: Chat settings.
        db: Temporary storage.
        clock: Controllable monotonic time.
        capsys: Terminal output.
        failure: How the stream ends.
    """
    def stream(messages):
        """Simulate interrupted reasoning.

        Args:
            messages: Prepared prompt.

        Yields:
            The only generated chunk.
        """
        clock.return_value = 101
        yield "reasoning", "partial"
        clock.return_value = 104
        raise failure

    client = Mock()
    client.n_ctx.return_value = 8192
    client.model_name.return_value = "model"
    client.stream_chat.side_effect = stream
    r = headless_repl(db, db.create_chat(), cfg, client)
    r.send("hello")
    out = capsys.readouterr().out
    assert "context ~" in out and "thinking 3.0s" in out and "total 4.0s" in out
    assert "first visible" not in out and "tok/s" not in out
    metrics = load_meta(db.messages(r.chat_id)[-1])["client_timings"]
    assert "answer_ms" not in metrics and "first_visible_ms" not in metrics


def test_stats_off_keeps_metrics(cfg, db, capsys):
    """Hiding statistics leaves reply measurements available for later analysis."""
    cfg.show_stats = False
    client = Mock()
    client.n_ctx.return_value = 8192
    client.model_name.return_value = "model"
    client.stream_chat.return_value = [("content", "hello")]
    r = headless_repl(db, db.create_chat(), cfg, client)
    r.send("hello")
    assert capsys.readouterr().out.strip() == "hello"
    m = load_meta(db.messages(r.chat_id)[-1])["client_timings"]
    assert "thinking_ms" not in m and m["total_ms"] >= m["first_visible_ms"] >= m["first_token_ms"]
