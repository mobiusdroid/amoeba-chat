"""Chat lifecycle operations without a prompt session or server."""

from unittest.mock import Mock

import pytest

from amoeba.attachments import Attachment
from amoeba.lifecycle import ChatLifecycle


def test_draft_switch_and_delete(db):
    """Only deleting the selected chat discards the active selection."""
    chats = ChatLifecycle(db)
    chats.rename("draft")
    chats.set_system_prompt("brief")
    assert db.list_chats(10) == []
    chats.append("hello", [])
    saved = chats.chat_id
    assert chats.matches(f"#{saved}")[0]["system_prompt"] == "brief"
    assert chats.matches("raf")[0]["id"] == saved
    chats.switch(None, "other")
    assert not chats.delete(saved)
    assert chats.draft == {"title": "other", "system_prompt": None}
    chats.append("next", [])
    assert chats.delete(chats.chat_id)
    assert chats.chat_id is None and db.list_chats(10) == []


def test_failed_first_send_keeps_draft(db, monkeypatch):
    """A failed attachment write rolls back chat creation and the user message."""
    chats = ChatLifecycle(db, title="draft")
    file = Attachment("text", "notes", "text/plain", text="example")
    with monkeypatch.context() as patch:
        patch.setattr(db, "add_attachment", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            chats.append("hello", [file])
    assert chats.chat_id is None and db.list_chats(10) == []
    mid = chats.append("hello", [file])
    assert chats.retry_target()["id"] == mid
    assert db.get_chat(chats.chat_id)["title"] == "draft"
    exchange = chats.undo()
    assert exchange.text == "hello" and exchange.attachments == [file]
    assert chats.retry_target() is None


def test_undo_rolls_back_both_deletions(db, monkeypatch):
    """A failed undo restores the original reply and the summary it invalidated."""
    chats = ChatLifecycle(db)
    chats.append("hello", [])
    reply = db.add_message(chats.chat_id, "assistant", "answer")
    db.set_summary(chats.chat_id, "old summary", reply)
    before = db.messages(chats.chat_id)
    monkeypatch.setattr(db, "delete_message", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        chats.undo()
    assert db.messages(chats.chat_id) == before
    assert db.get_chat(chats.chat_id)["summary"] == "old summary"
