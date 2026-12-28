"""Monotonic measurements for one foreground reply and its terminal report."""

from __future__ import annotations

import re
from time import monotonic


class TurnTimer:
    """Measure a single turn from confirmed send through the last displayed text."""

    def __init__(self):
        """Start the turn before any wait for background compaction."""
        self.started = monotonic()
        self.metrics = {"compaction_wait_ms": 0.0}
        self._phase = None
        self._phase_start = None

    def _elapsed(self) -> float:
        """Return milliseconds since the turn started."""
        return (monotonic() - self.started) * 1000

    def request(self):
        """Mark when the client starts the streaming request."""
        self.metrics["request_start_ms"] = self._elapsed()

    def compaction_finished(self):
        """Record how long this turn was blocked on the previous background worker."""
        self.metrics["compaction_wait_ms"] = self._elapsed()

    def event(self, kind: str):
        """Time the first response and transitions between generated text channels.

        Args:
            kind: Stream event name. Progress counts as a response but never as a token.
        """
        if kind == self._phase:
            return
        now = self._elapsed()
        self.metrics.setdefault("server_wait_ms", now - self.metrics["request_start_ms"])
        if kind not in ("reasoning", "content"):
            return
        self.metrics.setdefault("first_token_ms", now)
        if kind == "content":
            self.metrics.setdefault("first_content_ms", now)
        self._close_phase(now)
        self._phase, self._phase_start = kind, now

    def _close_phase(self, now: float):
        """Accumulate the active channel's duration, including any earlier segments.

        Args:
            now: Elapsed milliseconds at the next channel or end of the stream.
        """
        if self._phase is not None:
            key = "thinking_ms" if self._phase == "reasoning" else "answer_ms"
            self.metrics[key] = self.metrics.get(key, 0.0) + now - self._phase_start
            self._phase = None

    def displayed(self, text: str):
        """Record the first visible answer after formatting, wrapping and flushing.

        Args:
            text: Output written to the terminal, which may contain only ANSI styling.
        """
        if ("first_content_ms" in self.metrics and "first_visible_ms" not in self.metrics
                and re.sub(r"\x1b\[[0-9;:]*m", "", text).strip()):
            self.metrics["first_visible_ms"] = self._elapsed()

    def stream_finished(self):
        """Stop charging generation time when the stream ends or fails."""
        now = self._elapsed()
        self._close_phase(now)
        if "request_start_ms" in self.metrics:
            self.metrics.setdefault("server_wait_ms", now - self.metrics["request_start_ms"])

    def finish(self) -> dict:
        """Return elapsed milliseconds through rendering, without absolute timestamps."""
        self.metrics["total_ms"] = self._elapsed()
        return {k: round(v, 3) for k, v in self.metrics.items()}


def _duration(ms: float) -> str:
    """Format a measured duration.

    Args:
        ms: Milliseconds.

    Returns:
        A short duration in milliseconds or seconds.
    """
    return f"{ms:.0f}ms" if ms < 1000 else f"{ms / 1000:.1f}s"


def format_stats(metrics: dict, info: dict) -> str:
    """Format client measurements alongside available server counters.

    Args:
        metrics: Client timings, context limit and estimated prompt tokens.
        info: Server timings and token usage, possibly absent after an interruption.

    Returns:
        A multiline report. Missing counters are omitted and estimates marked with ~.
    """
    t, usage = info.get("timings") or {}, info.get("usage") or {}
    limit, estimated = metrics["context_limit"], metrics["estimated_prompt_tokens"]
    prompt = usage.get("prompt_tokens")
    if "prompt_n" in t and "cache_n" in t:
        prompt = t["prompt_n"] + t["cache_n"]
    size = f"{prompt:,}" if prompt is not None else f"~{estimated:,}"
    context = [f"context {size} / {limit:,} tok"]
    for key, label in (("prompt_n", "new"), ("cache_n", "cached")):
        if key in t:
            context.append(f"{t[key]:,} {label}")
    if "prompt_ms" in t:
        context.append(f"prompt {_duration(t['prompt_ms'])}")

    waits = []
    if metrics.get("compaction_wait_ms"):
        waits.append(f"compaction wait {_duration(metrics['compaction_wait_ms'])}")
    for key, label in (("server_wait_ms", "server wait"), ("first_token_ms", "first token"),
                       ("first_visible_ms", "first visible")):
        if key in metrics:
            waits.append(f"{label} {_duration(metrics[key])}")

    phases = []
    for key, label in (("thinking_ms", "thinking"), ("answer_ms", "answer"), ("total_ms", "total")):
        if key in metrics:
            phases.append(f"{label} {_duration(metrics[key])}")

    generation = []
    count = t.get("predicted_n", usage.get("completion_tokens"))
    if count is not None:
        generation.append(f"generated {count:,} tok")
    if "reasoning_tokens" in usage:
        generation.append(f"{usage['reasoning_tokens']:,} reasoning tok")
    if "predicted_per_second" in t:
        generation.append(f"server {t['predicted_per_second']:.1f} tok/s")
    return "\n".join("[" + " · ".join(row) + "]" for row in (context, waits, phases, generation) if row)
