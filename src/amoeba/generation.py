"""Build model requests, collect streams and commit replies independently of the UI."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from sqlite3 import Row

import httpx

from amoeba.client import Client, ServerError, thinking_options
from amoeba.config import Config
from amoeba.context import Built, Estimator, build, merge_same_role
from amoeba.db import DB


@dataclass
class StreamResult:
    """A model response, including partial output after an error or interruption.

    Attributes:
        text: Reply text.
        reasoning: Reasoning text.
        info: Final timings, usage and finish reason.
        interrupted: Whether the user stopped the reply.
        error: Failure description, if any.
    """

    text: str = ""
    reasoning: str = ""
    info: dict = field(default_factory=dict)
    interrupted: bool = False
    error: str | None = None


def collect_stream(client: Client, messages: list[dict],
                   on_event: Callable[[str, object], None] | None = None, **extra) -> StreamResult:
    """Collect a response while optionally forwarding events for live display.

    Args:
        client: Model server connection.
        messages: Prepared request.
        on_event: Receives each event kind and value.
        **extra: Additional request fields.

    Returns:
        Text, reasoning and final status, including partial output on failure.
    """
    result = StreamResult()
    text, reasoning = [], []
    try:
        for kind, value in client.stream_chat(messages, **extra):
            if kind == "content":
                text.append(value)
            elif kind == "reasoning":
                reasoning.append(value)
            elif kind == "done":
                result.info = value
            if on_event:
                on_event(kind, value)
    except KeyboardInterrupt:
        result.interrupted = True
    except (httpx.HTTPError, ServerError) as exc:
        result.error = str(exc) or exc.__class__.__name__
    result.text, result.reasoning = "".join(text), "".join(reasoning)
    return result


@dataclass
class Generation:
    """Outcome of one attempt to answer a user message.

    Attributes:
        reply: Streamed response.
        kept_previous: Whether a retry left the previous reply in place.
        compact_reason: Why to start compaction, or None to skip it.
    """

    reply: StreamResult
    kept_previous: bool = False
    compact_reason: str | None = None


@dataclass
class GenerationService:
    """Generate replies and side questions using one session's token estimates.

    Attributes:
        cfg: Chat and generation settings.
        db: Conversation storage.
        client: Server connection.
        est: Token estimator shared with compaction.
    """

    cfg: Config
    db: DB
    client: Client
    est: Estimator = field(default_factory=Estimator)

    def context(self, chat_id: int, *, omit_id: int | None = None) -> Built:
        """Build a prompt for a saved conversation.

        Args:
            chat_id: Saved chat number.
            omit_id: Reply being replaced, if any.

        Returns:
            Prompt and budget information.
        """
        return build(self.cfg, self.db, chat_id, self.client.n_ctx(), self.est, omit_id=omit_id)

    def generate(self, chat_id: int, *, replace: Row | None = None,
                 stream: Callable | None = None, on_context: Callable[[Built], None] | None = None
                 ) -> Generation:
        """Request an answer and save it, replacing a previous reply only on success.

        Args:
            chat_id: Chat with a pending user question.
            replace: Original assistant row when retrying.
            stream: Optional streaming adapter returning a StreamResult.
            on_context: Optional callback for budget warnings before the request.

        Returns:
            Response, retry disposition, and any recommendation to compact.
        """
        built = self.context(chat_id, omit_id=replace["id"] if replace is not None else None)
        if on_context:
            on_context(built)
        options = thinking_options(self.cfg, self.db.chat_thinking(chat_id))
        res = (stream(built.messages, **options) if stream
               else collect_stream(self.client, built.messages, **options))
        if replace is not None and (res.error or res.interrupted or not res.text.strip()
                                    or res.info.get("finish_reason") != "stop"):
            return Generation(res, kept_previous=True)
        if res.text or res.reasoning:
            meta = {"timings": res.info.get("timings"), "usage": res.info.get("usage"),
                    "finish_reason": res.info.get("finish_reason"), "interrupted": res.interrupted}
            model = self.client.model_name() or None
            with self.db.transaction():
                if replace is not None:
                    self.db.delete_last_reply(chat_id, replace["uuid"])
                self.db.add_message(chat_id, "assistant", res.text, reasoning=res.reasoning or None,
                                    model=model, meta={k: v for k, v in meta.items() if v})
        timings = res.info.get("timings") or {}
        if timings:
            actual = (timings.get("prompt_n") or 0) + (timings.get("cache_n") or 0)
            self.est.calibrate(built.chars, built.images, actual)
            used = actual + (timings.get("predicted_n") or 0)
        else:
            used = built.est_tokens + self.est.tokens(res.text)
        result = Generation(res)
        if res.text and not res.error and self.cfg.auto_compact:
            if built.gap:
                result.compact_reason = f"{built.gap} older messages aren't in the summary yet"
            elif used >= built.budget * self.cfg.compact_at:
                result.compact_reason = f"context {round(100 * used / built.budget)}% full"
        return result

    def ask_side_question(self, chat_id: int, instruction: str, *, stream: Callable | None = None,
                          on_context: Callable[[Built], None] | None = None, **extra) -> StreamResult:
        """Ask about a conversation without adding messages to it.

        Args:
            chat_id: Saved chat number.
            instruction: Temporary final user message.
            stream: Optional streaming adapter supporting hidden output.
            on_context: Optional callback for budget warnings.
            **extra: Additional request fields.

        Returns:
            The unsaved response.
        """
        built = self.context(chat_id)
        if on_context:
            on_context(built)
        messages = merge_same_role(built.messages + [{"role": "user", "content": instruction}])
        extra = {**thinking_options(self.cfg, self.db.chat_thinking(chat_id)), **extra}
        if stream:
            return stream(messages, show=False, **extra)
        return collect_stream(self.client, messages, **extra)
