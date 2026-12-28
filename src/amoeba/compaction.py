"""Compaction: fold older messages into a model-written summary of the conversation.

After compaction the chat is sent as [system prompt + memories + summary] + the most
recent messages verbatim. The summary covers every message up to chats.summary_upto_id.

The normal request is the current prompt plus one instruction. Thinking is disabled,
so cache reuse depends on how the server renders the chat template. If some
older messages were never summarized (a "gap", e.g. history trimmed before this feature
existed), those are summarized first in chunks that fit the context.

The same request also asks for lasting facts about the user; they are queued as memory
suggestions for the user to approve with /review.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic

import httpx

from amoeba.client import Client, ServerError, thinking_options
from amoeba.config import Config
from amoeba.context import (Estimator, build, chat_items, limits, merge_same_role,
                                start_index, system_text, tail_start)
from amoeba.db import DB
from amoeba.performance import CacheWarmup, prompt_tokens

PROMPT = """\
[Compaction request: pause the conversation and do the following.]
Write an updated summary of our ENTIRE conversation so far, merging in the earlier summary \
if there is one. Older messages will be removed and this summary will be their only record, \
so keep every important detail: people (names, ages, locations, how they are connected), \
events and decisions with dates, facts I shared, concerns, open questions and plans. Use \
compact bullet points grouped by topic, chronological within each topic, at most about \
{words} words.

Then list lasting facts about me that would help in ALL future conversations (not only \
this one) and are not already in your memory list, one per line starting with "- ". \
Write NONE if there are none.

Reply in exactly this format:
SUMMARY:
<the summary>
NEW MEMORIES:
<the list, or NONE>"""

# The reply's headings ("SUMMARY:", "## New memories", "**NEW MEMORIES:**") are found by
# plain string scanning: the model's reply can be anything, and the regexes used before
# took quadratic time on some inputs (thousands of blank lines, a heading followed by
# many spaces). Lines made only of decoration (#, *, _, blanks) next to a heading count
# as part of it, as they did with the regexes.

def _deco(text: str, chars: str = "#*_") -> bool:
    """Check whether text is only decoration around a heading.

    Args:
        text: The text, usually one line.
        chars: The characters that count as decoration, besides whitespace.

    Returns:
        True if text has nothing but whitespace and those characters.
    """
    return all(c.isspace() or c in chars for c in text)


def _is_heading(line: str, word: str) -> bool:
    """Check whether a line is a heading like "NEW MEMORIES:", "## Summary" or "**SUMMARY:**".

    Args:
        line: The line.
        word: The heading's text in capitals, e.g. "NEW MEMORIES".

    Returns:
        True if the line is that word, in any case, with only decoration and a colon around it.
    """
    i, j = 0, len(line)
    while i < j and (line[i].isspace() or line[i] in "#*_"):
        i += 1
    while j > i and (line[j - 1].isspace() or line[j - 1] in "*_"):
        j -= 1
    if j > i and line[j - 1] == ":":
        j -= 1
        while j > i and (line[j - 1].isspace() or line[j - 1] in "*_"):
            j -= 1
    return line[i:j].upper() == word


def _drop_summary_heading(text: str) -> str:
    """Remove a leading SUMMARY heading, with the decoration lines around it.

    Args:
        text: The summary part of the reply.

    Returns:
        The text after the heading, or text unchanged if it doesn't start with one.
    """
    p, n = 0, len(text)
    while p < n and (text[p].isspace() or text[p] in "#*_"):
        p += 1
    if text[p:p + 7].upper() != "SUMMARY":
        return text
    # After the word: blanks, * and _ (across lines) with at most one colon. The heading
    # ends at the last newline in that stretch; without one it isn't a heading.
    colon, last_newline = False, -1
    for q in range(p + 7, n):
        c = text[q]
        if c == ":" and not colon:
            colon = True
        elif c == "\n":
            last_newline = q
        elif not (c.isspace() or c in "*_"):
            break
    return text[last_newline + 1:] if last_newline >= 0 else text


@dataclass
class Result:
    """The outcome of a compaction.

    Attributes:
        ok: Whether the compaction finished.
        message: Why it didn't finish, shown to the user; empty when it did.
        summarized: How many messages are now sent only as the summary.
        suggestions: New memory suggestions found in the reply.
    """

    ok: bool
    message: str = ""
    summarized: int = 0
    suggestions: list[str] = field(default_factory=list)


class Cancelled(Exception):
    """The user cancelled the compaction."""


def parse(text: str) -> tuple[str, list[str]]:
    """Split the model's compaction reply into the summary and memory suggestions.

    Args:
        text: The reply.

    Returns:
        The summary (without its heading) and the suggested memories (without NONE). The
        summary is the whole reply if it has no NEW MEMORIES heading.
    """
    lines = text.split("\n")
    at = next((i for i, ln in enumerate(lines) if _is_heading(ln, "NEW MEMORIES")), None)
    if at is None:
        summary_part, mem_part = text, ""
    else:
        start = at
        while start > 0 and _deco(lines[start - 1]):
            start -= 1
        summary_part, mem_part = "\n".join(lines[:start]), "\n".join(lines[at + 1:])
    summary = _drop_summary_heading(summary_part.strip()).strip()
    memories = [ln.strip()[2:].strip() for ln in mem_part.splitlines()
                if ln.strip().startswith(("- ", "* "))]
    return summary, [x for x in memories if x and x.upper() != "NONE"]


def _ask(client: Client, messages: list[dict], max_tokens: int, cancel: threading.Event | None,
         progress: Callable[[str], None], label: str, options: dict) -> str:
    """Send a compaction request and collect the reply, reporting progress as it goes.

    Args:
        client: The server connection.
        messages: The request's messages.
        max_tokens: The most tokens the reply may have.
        cancel: An event that stops the request when set, or None.
        progress: Called with a status line as the prompt is read and the reply written.
        label: What the status lines start with, e.g. "compacting".
        options: Thinking settings shared by all chunks in this compaction.

    Returns:
        The reply's text.

    Raises:
        Cancelled: cancel was set.
        RuntimeError: The request failed or the server did not confirm a normal stop.
    """
    text = []
    finish_reason = None
    if cancel is not None and cancel.is_set():
        raise Cancelled
    try:
        for kind, val in client.stream_chat(messages, max_tokens=max_tokens, **options):
            if cancel is not None and cancel.is_set():
                raise Cancelled
            if kind == "progress":
                progress(f"{label}: reading {val.get('processed', 0):,}/{val.get('total', 0):,} tokens")
            elif kind == "content":
                text.append(val)
                progress(f"{label}: writing summary ({len(''.join(text).split()):,} words)")
            elif kind == "done":
                finish_reason = val.get("finish_reason")
    except (httpx.HTTPError, ServerError) as e:
        raise RuntimeError(str(e) or e.__class__.__name__) from e
    if cancel is not None and cancel.is_set():
        raise Cancelled
    if finish_reason == "length":
        raise RuntimeError("incomplete summary discarded because the model reached its token limit")
    if finish_reason != "stop":
        raise RuntimeError("incomplete summary discarded because the server did not confirm a normal stop")
    return "".join(text)


def run(cfg: Config, db: DB, client: Client, chat_id: int, est: Estimator, n_ctx: int, *,
        progress: Callable[[str], None] = lambda s: None,
        cancel: threading.Event | None = None) -> Result:
    """Compact a chat: summarize older messages and move the start of what is sent forward.

    Any gap (older messages neither summarized nor sent) is summarized first. Then the whole
    conversation is summarized, and only the most recent messages
    (compact_keep of the budget) stay word for word. Memory suggestions not already known
    are queued.

    Args:
        cfg: The settings: summary_words and compact_keep are used.
        db: The database.
        client: The server connection.
        chat_id: The chat to compact.
        est: The token estimator.
        n_ctx: The server's context size; 0 if unknown.
        progress: Called with status lines while it works.
        cancel: An event that stops the compaction when set, or None.

    Returns:
        The outcome. Failures and cancelling are reported there, not raised; summary parts
        already saved by then are kept.
    """
    instruction = PROMPT.format(words=cfg.summary_words)
    options = thinking_options(cfg, "off")
    max_out = int(cfg.summary_words * 2.2) + 400
    limit, _, budget = limits(cfg, n_ctx)
    request_budget = limit - max_out   # a compaction request may use the reply reserve
    suggestions: list[str] = []
    saved_parts = 0
    try:
        # Summarize any gap (older messages neither summarized nor sent). If the gap and
        # the recent messages fit in one request, do it all in a single pass (reading is
        # much cheaper than writing a second summary); otherwise go chunk by chunk.
        for _ in range(50):
            chat = db.get_chat(chat_id)
            items = chat_items(db, chat_id, est, cfg.images_kept)
            if not items:
                return Result(False, "nothing to compact yet")
            start = start_index(chat, items)
            upto = chat["summary_upto_id"] or 0
            gap = [it for it in items[:start] if it.msg["id"] > upto]
            if not gap:
                # The summary instruction and output reserve can create a temporary gap
                # even when the ordinary chat prompt fits.
                built = build(cfg, db, chat_id, n_ctx, est, extra_user=instruction,
                              budget=request_budget, persist_start=False)
                start = built.start
                if built.gap == 0:
                    final_messages = built.messages
                    break
                gap = [it for it in items[:start] if it.msg["id"] > upto]
            sys_text = system_text(cfg, chat, db.memories(chat_id))
            first = items.index(gap[0])
            sys_msgs = [{"role": "system", "content": sys_text}] if sys_text else []
            whole = est.tokens(sys_text) + est.tokens(instruction) + sum(it.cost for it in items[first:])
            if whole <= request_budget:
                final_messages = sys_msgs + merge_same_role(
                    [it.payload for it in items[first:]] + [{"role": "user", "content": instruction}]
                )
                break
            room = request_budget - est.tokens(sys_text) - est.tokens(instruction)
            chunk, used = [], 0
            for it in gap:
                if chunk and used + it.cost > room:
                    break
                chunk.append(it)
                used += it.cost
            msgs = [{"role": "system", "content": sys_text}] if sys_text else []
            msgs += merge_same_role([it.payload for it in chunk]
                                    + [{"role": "user", "content": instruction}])
            left = len(gap) - len(chunk)
            text = _ask(client, msgs, max_out, cancel, progress,
                        f"summarizing older messages ({left:,} more after this part)", options)
            summary, mems = parse(text)
            if cancel is not None and cancel.is_set():
                raise Cancelled
            if not summary:
                return Result(False, "the model returned an empty summary; nothing more changed")
            db.set_summary(chat_id, summary, chunk[-1].msg["id"], upto_uuid=chunk[-1].msg["uuid"])
            saved_parts += 1
            suggestions += mems
        else:
            return Result(False, "compaction did not converge; nothing more changed")

        text = _ask(client, final_messages, max_out, cancel, progress, "compacting", options)
        summary, mems = parse(text)
        if cancel is not None and cancel.is_set():
            raise Cancelled
        if not summary:
            return Result(False, "the model returned an empty summary; nothing more changed")
        new_start = tail_start(items, int(budget * cfg.compact_keep), start)
        with db.transaction():
            db.set_summary(chat_id, summary, items[-1].msg["id"], upto_uuid=items[-1].msg["uuid"])
            db.update_chat(chat_id, context_start_id=items[new_start].msg["id"])
        suggestions += mems

        known = {m["content"].strip().lower() for m in db.memories(all_chats=True)}
        known |= {s["content"].strip().lower() for s in db.suggestions()}
        fresh = []
        for s in suggestions:
            if s.strip().lower() not in known:
                known.add(s.strip().lower())
                fresh.append(s)
                db.add_suggestion(chat_id, s)
        return Result(True, "", new_start, fresh)
    except Cancelled:
        if saved_parts:
            return Result(False, f"compaction cancelled; {saved_parts} part(s) already added to the"
                                 " summary are kept, /compact finishes the rest")
        return Result(False, "compaction cancelled; the chat is unchanged")
    except RuntimeError as e:
        return Result(False, f"compaction failed: {e}")


def should_warm_cache(cfg: Config, override: str | None, template: str | None = None) -> bool:
    """Decide whether a non-thinking warmup is likely to match the next prompt.

    Args:
        cfg: Warming policy, default thinking mode and sampling settings.
        override: Current chat's thinking override, or None to inherit.
        template: Server's cached chat template, if advertised.

    Returns:
        Whether to attempt warming. Auto skips unknown server defaults when thinking
        could change the rendered prefix.
    """
    if cfg.cache_warming != "auto":
        return cfg.cache_warming == "always"
    if not cfg.sampling.get("cache_prompt", True):
        return False
    options = thinking_options(cfg, override)
    if options:
        return not options["chat_template_kwargs"]["enable_thinking"]
    if cfg.sampling.get("reasoning_effort") in ("none", "off"):
        return True
    enabled = cfg.sampling.get("chat_template_kwargs", {}).get("enable_thinking")
    if enabled is not None:
        return enabled is False
    return (isinstance(template, str) and bool(template.strip())
            and "enable_thinking" not in template and "reasoning_effort" not in template)


def warm_cache(cfg: Config, db: DB, client: Client, chat_id: int, est: Estimator, n_ctx: int, *,
               template: str | None = None, progress: Callable[[str], None] = lambda s: None,
               cancel: threading.Event | None = None) -> CacheWarmup | None:
    """Optionally prepare the compacted prompt with a one-token, non-thinking request.

    Args:
        cfg: The settings.
        db: The database.
        client: The server connection.
        chat_id: The chat.
        est: The token estimator.
        n_ctx: The server's context size, or 0 if unknown.
        template: Chat template from the session's cached server properties.
        progress: Called with status lines while the prompt is read.
        cancel: An event that stops the request when set, or None.

    Returns:
        The timed attempt, or None when skipped before starting.
    """
    if cancel is not None and cancel.is_set():
        return None
    if not should_warm_cache(cfg, db.chat_thinking(chat_id), template):
        return None
    start = monotonic()
    status, tokens = "failed", None
    try:
        progress("preparing next turn…")
        built = build(cfg, db, chat_id, n_ctx, est, persist_start=False)
        options = thinking_options(cfg, "off")
        if cancel is not None and cancel.is_set():
            raise Cancelled
        for kind, val in client.stream_chat(built.messages, max_tokens=1, cache_prompt=True, **options):
            if cancel is not None and cancel.is_set():
                raise Cancelled
            if kind == "progress":
                progress(f"preparing next turn: {val.get('processed', 0):,}/{val.get('total', 0):,} tokens")
            elif kind == "done" and val.get("finish_reason") in ("stop", "length"):
                status, tokens = "completed", prompt_tokens(val)
    except Cancelled:
        status = "cancelled"
    except (httpx.HTTPError, ServerError):
        status = "failed"
    return CacheWarmup(chat_id, round((monotonic() - start) * 1000, 3), status, tokens)
