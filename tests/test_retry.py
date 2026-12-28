"""A retry replaces the last reply only after a successful generation."""

import pytest

from amoeba.context import Estimator, build
from amoeba.repl import ChatHistory, Repl, StreamResult


@pytest.fixture
def chat(cfg, db, monkeypatch, fake_client):
    """Create a chat with a saved exchange and a scripted replacement.

    Args:
        cfg: Temporary settings.
        db: Temporary database.
        monkeypatch: Installs server details on the fake client.
        fake_client: Client class that records the prompt.

    Returns:
        A REPL without an interactive terminal.
    """
    r = Repl.__new__(Repl)
    r.cfg, r.db, r.chat_id = cfg, db, db.create_chat()
    r.client = fake_client("replacement")
    monkeypatch.setattr(r.client, "n_ctx", lambda: 8192, raising=False)
    monkeypatch.setattr(r.client, "model_name", lambda: "test", raising=False)
    r.est, r.bg, r.markdown = Estimator(), None, False
    db.add_message(r.chat_id, "user", "question")
    db.add_message(r.chat_id, "assistant", "original", reasoning="thought", meta={"x": 1})
    return r


@pytest.mark.parametrize("result", [
    StreamResult(error="offline"),
    StreamResult(text="partial", error="disconnected"),
    StreamResult(text="partial", interrupted=True),
    StreamResult(text="partial", info={"finish_reason": "length"}),
    StreamResult(text="unexpected EOF"),
    StreamResult(reasoning="thinking", info={"finish_reason": "stop"}),
    StreamResult(text="  ", info={"finish_reason": "stop"}),
])
def test_incomplete_retry(chat, result, capsys):
    """Keep the entire original row during and after an incomplete retry.

    Args:
        chat: Saved exchange.
        result: Simulated reply.
        capsys: Captured terminal output.
    """
    before = chat.db.messages(chat.chat_id)

    def stream(messages):
        """Check the prompt and saved state while generation is in progress.

        Args:
            messages: The retry prompt.

        Returns:
            The incomplete reply.
        """
        assert messages[-1] == {"role": "user", "content": "question"}
        assert chat.db.messages(chat.chat_id) == before
        return result

    chat.stream = stream
    chat.cmd_retry("")
    assert chat.db.messages(chat.chat_id) == before
    assert "kept the previous reply" in capsys.readouterr().out


@pytest.mark.parametrize("answered", [True, False])
def test_successful_retry(chat, answered):
    """Retry both an answered question and a failed first request.

    Args:
        chat: Saved exchange.
        answered: Whether an original answer exists.
    """
    question, old = chat.db.messages(chat.chat_id)
    if not answered:
        chat.db.delete_message(old["id"])
    chat.cmd_retry("")
    assert chat.client.calls[0]["messages"][-1] == {"role": "user", "content": "question"}
    first, new = chat.db.messages(chat.chat_id)
    assert first == question
    assert new["content"] == "replacement" and new["uuid"] != old["uuid"]


def test_retry_write_failure(chat):
    """Roll back the deletion if storing the replacement fails.

    Args:
        chat: Saved exchange.
    """
    before = chat.db.messages(chat.chat_id)
    chat.db.set_summary(chat.chat_id, "original summary", before[-1]["id"])
    saved = chat.db.get_chat(chat.chat_id)

    def fail(*args, **kwargs):
        """Reject any message insert.

        Args:
            *args: Message fields.
            **kwargs: Optional metadata.

        Raises:
            OSError: Simulated write failure.
        """
        raise OSError("disk full")

    chat.db.add_message = fail
    with pytest.raises(OSError, match="disk full"):
        chat.cmd_retry("")
    assert chat.db.messages(chat.chat_id) == before
    assert chat.db.get_chat(chat.chat_id) == saved


def test_retry_after_concurrent_change(chat):
    """Keep a newer reply even if SQLite reused the original numeric id.

    Args:
        chat: Saved exchange.
    """
    old = chat.db.messages(chat.chat_id)[-1]
    chat.db.delete_message(old["id"])
    chat.db.add_message(chat.chat_id, "assistant", "newer")
    with pytest.raises(RuntimeError, match="chat changed"):
        chat.generate(replace=old)
    assert chat.db.messages(chat.chat_id)[-1]["content"] == "newer"


@pytest.fixture
def compacted(chat):
    """Add a second exchange and a summary covering both exchanges.

    Args:
        chat: REPL with the first exchange saved.

    Returns:
        The REPL with only the second exchange visible verbatim.
    """
    db, cid = chat.db, chat.chat_id
    question = db.add_message(cid, "user", "follow-up")
    reply = db.add_message(cid, "assistant", "obsolete answer")
    db.set_summary(cid, "obsolete summary", reply)
    db.update_chat(cid, context_start_id=question)
    chat.history, chat.pending = ChatHistory(db, cid), []
    chat.cfg.auto_compact = False
    return chat


@pytest.mark.parametrize("command", ["undo", "retry"])
def test_remove_covered_exchange(compacted, command):
    """Omit the stale summary from the retry itself and all subsequent prompts.

    Args:
        compacted: Chat with a summary covering the last reply.
        command: Operation removing that reply.
    """
    r = compacted
    if command == "undo":
        r.cmd_undo("")
        assert r.next_default == "follow-up"
    else:
        r.cmd_retry("")
        prompt = r.client.calls[0]["messages"]
        assert "obsolete" not in str(prompt)
        assert [m["content"] for m in prompt if m["role"] != "system"] == [
            "question", "original", "follow-up"]
    row = r.db.get_chat(r.chat_id)
    assert row["summary"] is None and row["summary_updated_at"] is None
    assert row["summary_upto_id"] == row["context_start_id"] == 0
    built = build(r.cfg, r.db, r.chat_id, 8192, r.est)
    assert "obsolete" not in str(built.messages) and built.start == 0


@pytest.mark.parametrize("command", ["undo", "retry"])
def test_keep_unaffected_summary(compacted, command):
    """Keep summaries that end before the exchange being changed.

    Args:
        compacted: Chat with two exchanges.
        command: Operation changing the last exchange.
    """
    r = compacted
    rows = r.db.messages(r.chat_id)
    r.db.set_summary(r.chat_id, "earlier only", rows[1]["id"])
    if command == "undo":
        r.cmd_undo("")
    else:
        r.cmd_retry("")
        assert "earlier only" in str(r.client.calls[0]["messages"])
    row = r.db.get_chat(r.chat_id)
    assert row["summary"] == "earlier only" and row["summary_upto_id"] == rows[1]["id"]


def test_failed_retry_with_overflow(compacted):
    """Exclude the summary even when trimming, without persisting speculative changes.

    Args:
        compacted: Chat with a summary covering the original reply.
    """
    r = compacted
    r.cfg.context_limit = 30
    before = r.db.get_chat(r.chat_id)
    r.client.replies = [""]
    r.cmd_retry("")
    prompt = r.client.calls[0]["messages"]
    assert "obsolete" not in str(prompt) and prompt[-1]["content"] == "follow-up"
    assert r.db.get_chat(r.chat_id) == before
