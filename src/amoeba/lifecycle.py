"""Active chat selection, draft settings, and stored user exchanges."""

from __future__ import annotations

from dataclasses import dataclass
from sqlite3 import Row

from amoeba.attachments import Attachment
from amoeba.db import DB
from amoeba.wrap import safe


def one_line(text: str, width: int = 70) -> str:
    """Shorten text to one line for titles and lists.

    Args:
        text: The text to clean and shorten.
        width: The most characters to keep.

    Returns:
        Text with whitespace collapsed and an ellipsis if truncated.
    """
    text = " ".join(safe(text).split())
    return text if len(text) <= width else text[:width - 1] + "…"


@dataclass
class Exchange:
    """The user input and available files recovered by undo.

    Attributes:
        text: The user's message, or None for an assistant-only exchange.
        attachments: Files to restore to the prompt.
    """

    text: str | None
    attachments: list[Attachment]


class ChatLifecycle:
    """Manage the active chat without requiring a terminal or model client."""

    def __init__(self, db: DB, chat_id: int | None = None, title: str = "",
                 system_prompt: str | None = None):
        """Select a saved chat or prepare an unsaved draft.

        Args:
            db: Storage for this session.
            chat_id: Saved chat number, or None to start a draft.
            title: Initial draft title.
            system_prompt: Initial draft prompt, or None for the config default.
        """
        self.db = db
        self.switch(chat_id, title)
        self.draft["system_prompt"] = system_prompt

    def switch(self, chat_id: int | None, title: str = ""):
        """Discard any unsent draft and select another chat.

        Args:
            chat_id: Chat to select, or None for a fresh draft.
            title: New draft title.
        """
        self.chat_id = chat_id
        self.draft = {"title": title, "system_prompt": None}
        self._draft_thinking: str | int | None = None

    def thinking(self) -> str | int | None:
        """Return the active chat's override, or None to inherit the global setting."""
        if self.chat_id is None:
            return self._draft_thinking
        return self.db.chat_thinking(self.chat_id)

    def set_thinking(self, value: str | int):
        """Change the selected chat's thinking setting without saving an empty draft.

        Args:
            value: Validated mode or positive budget. Default removes the override.
        """
        override = None if value == "default" else value
        if self.chat_id is None:
            self._draft_thinking = override
        else:
            self.db.set_chat_thinking(self.chat_id, override)

    def matches(self, query: str) -> list[Row]:
        """Look up a chat number or part of a title.

        Args:
            query: Number with optional leading #, or title fragment.

        Returns:
            Matching chats, empty if none match.
        """
        key = query.strip().lstrip("#")
        if key.isdigit():
            row = self.db.get_chat(int(key))
            return [row] if row else []
        return self.db.find_chats_by_title(key)

    def rename(self, title: str):
        """Rename the selected chat or draft.

        Args:
            title: New chat title.
        """
        if self.chat_id is None:
            self.draft["title"] = title
        else:
            self.db.update_chat(self.chat_id, title=title)

    def set_system_prompt(self, prompt: str | None):
        """Change the prompt used by the selected chat or draft.

        Args:
            prompt: New prompt, empty to disable it, or None for the config default.
        """
        if self.chat_id is None:
            self.draft["system_prompt"] = prompt
        else:
            self.db.update_chat(self.chat_id, system_prompt=prompt)

    def delete(self, chat_id: int) -> bool:
        """Delete a confirmed chat and switch to a draft if necessary.

        Args:
            chat_id: Saved chat to remove.

        Returns:
            Whether the active chat changed.
        """
        self.db.delete_chat(chat_id)
        if chat_id != self.chat_id:
            return False
        self.switch(None)
        return True

    def append(self, text: str, attachments: list[Attachment]) -> int:
        """Save a user message, creating the chat on its first send.

        Args:
            text: Message after resolving inline attachments.
            attachments: Pending and inline files in display order.

        Returns:
            The message id to link to input history.
        """
        chat_id = self.chat_id
        with self.db.transaction():
            if chat_id is None:
                chat_id = self.db.create_chat(**self.draft)
                if self._draft_thinking is not None:
                    self.db.set_chat_thinking(chat_id, self._draft_thinking)
            mid = self.db.add_message(chat_id, "user", text)
            for a in attachments:
                self.db.add_attachment(mid, a.kind, a.name, a.mime, data=a.data, text=a.text)
            if not self.db.get_chat(chat_id)["title"]:
                first = next((ln for ln in text.splitlines() if ln.strip()), "")
                title = one_line(first, 60) or (attachments[0].name if attachments else "")
                self.db.update_chat(chat_id, title=title)
        self.chat_id = chat_id
        return mid

    def retry_target(self) -> Row | None:
        """Find the last reply or the unanswered question to retry.

        Returns:
            The last row if the exchange starts with a user message, otherwise None.
        """
        msgs = self.db.messages(self.chat_id)
        if not msgs:
            return None
        last = msgs[-1]
        if last["role"] == "assistant":
            msgs.pop()
        return last if msgs and msgs[-1]["role"] == "user" else None

    def undo(self) -> Exchange | None:
        """Remove the last exchange and recover its user input.

        Returns:
            The removed input, or None when there are no messages.
        """
        msgs = self.db.messages(self.chat_id)
        if not msgs:
            return None
        reply = msgs.pop() if msgs[-1]["role"] == "assistant" else None
        question = msgs[-1] if msgs and msgs[-1]["role"] == "user" else None
        files = []
        if question is not None:
            atts = self.db.attachments_for_chat(self.chat_id)
            files = [Attachment(a["kind"], a["name"], a["mime"], a["data"], a["text"])
                     for a in atts.get(question["id"], []) if a["data"] or a["text"]]
        with self.db.transaction():
            if reply is not None:
                self.db.delete_last_reply(self.chat_id, reply["uuid"])
            if question is not None:
                self.db.delete_message(question["id"])
        return Exchange(question["content"] if question is not None else None, files)
