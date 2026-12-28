"""Post-compaction warming decisions and next-request measurements."""

from threading import Event
from unittest.mock import Mock

import pytest
from conftest import headless_repl

from amoeba import compaction, config, repl
from amoeba.client import ServerError
from amoeba.context import Estimator
from amoeba.db import load_meta
from amoeba.performance import CacheWarmup, format_warming


def test_config_modes(tmp_path):
    """Validate the default, explicit modes and invalid configuration.

    Args:
        tmp_path: Temporary configuration directory.
    """
    path = tmp_path / "config.toml"
    path.write_text("")
    assert config.load(path).cache_warming == "auto"
    for mode in ("auto", "always", "never"):
        path.write_text(f'cache_warming = "{mode}"')
        assert config.load(path).cache_warming == mode
    path.write_text("cache_warming = true")
    with pytest.raises(SystemExit, match="cache_warming"):
        config.load(path)


@pytest.mark.parametrize("thinking, override, template, expected", [
    ("on", "off", "enable_thinking", True),
    ("off", "on", None, False),
    ("off", "512", None, False),
    (512, None, None, False),
    ("off", None, None, True),
    ("default", None, None, False),
    ("default", None, "{{ enable_thinking }}", False),
    ("default", None, "{{ reasoning_effort }}", False),
    ("default", None, "{{ messages }}", True),
])
def test_auto(cfg, thinking, override, template, expected):
    """Auto follows the effective thinking setting and skips uncertain prefixes.

    Args:
        cfg: Temporary settings.
        thinking: Global thinking default.
        override: Per-chat mode.
        template: Server template if available.
        expected: Whether warming should run.
    """
    cfg.thinking = thinking
    assert compaction.should_warm_cache(cfg, override, template) is expected


def test_sampling_and_forced_modes(cfg):
    """Explicit policies take precedence over sampling options.

    Args:
        cfg: Temporary settings.
    """
    cfg.sampling = {"chat_template_kwargs": {"enable_thinking": False}}
    assert compaction.should_warm_cache(cfg, None)
    cfg.sampling["cache_prompt"] = False
    assert not compaction.should_warm_cache(cfg, "off")
    cfg.cache_warming = "always"
    assert compaction.should_warm_cache(cfg, "on")
    cfg.cache_warming = "never"
    assert not compaction.should_warm_cache(cfg, "off")


@pytest.mark.parametrize("show_stats", [True, False])
def test_background_handoff(cfg, db, monkeypatch, capsys, show_stats):
    """Only the first reply after a real worker finishes stores both measurements.

    Args:
        cfg: Temporary settings.
        db: Chat database shared with the worker.
        monkeypatch: Supplies a scripted server and deterministic warmup clock.
        capsys: Terminal output.
        show_stats: Whether to print timing lines.
    """
    cfg.auto_compact = False
    cfg.show_stats = show_stats
    cid = db.create_chat()
    db.add_message(cid, "user", "hello")
    db.add_message(cid, "assistant", "hi")
    worker = Mock()
    worker.stream_chat.side_effect = [
        [("content", "summary"), ("done", {"finish_reason": "stop"})],
        [("done", {"finish_reason": "length", "timings": {"prompt_n": 300, "cache_n": 200}})],
    ]
    monkeypatch.setattr(repl, "Client", lambda cfg: worker)
    monkeypatch.setattr(compaction, "monotonic", Mock(side_effect=[1, 2.5]))
    client = Mock()
    client.n_ctx.return_value = 8192
    client.props.return_value = {"chat_template": "{{ messages }}"}
    client.model_name.return_value = "test"
    client.stream_chat.return_value = [
        ("content", "answer"), ("done", {"finish_reason": "stop", "timings": {"cache_n": 480}})]
    r = headless_repl(db, cid, cfg, client)
    r.start_background(cid, "test")
    r.bg["thread"].join(5)
    assert r.bg["warmup"] == CacheWarmup(cid, 1500, "completed", 500)
    assert worker.stream_chat.call_args.kwargs["cache_prompt"] is True
    r.send("next")
    metrics = load_meta(db.messages(cid)[-1])["client_timings"]
    assert metrics["cache_warming_ms"] == 1500
    assert metrics["cache_warming_prompt_tokens"] == 500
    assert metrics["cache_reused_tokens"] == 480
    assert ("next request reused 480 tok" in capsys.readouterr().out) is show_stats
    r.send("again")
    assert "cache_warming_ms" not in load_meta(db.messages(cid)[-1])["client_timings"]


def test_missing_and_zero_reuse():
    """Missing counts stay unknown and explicit zero takes precedence over usage."""
    warmup = CacheWarmup(1, 23, "completed")
    assert "reuse unknown" in format_warming(warmup.measurements({}))
    info = {"usage": {"cached_tokens": 10}}
    assert warmup.measurements(info)["cache_reused_tokens"] == 10
    info["timings"] = {"cache_n": 0}
    assert "reused 0 tok" in format_warming(warmup.measurements(info))


def test_failed_side_request_consumes_warmup(cfg, db):
    """A failed request cannot transfer its warming data to another turn.

    Args:
        cfg: Temporary settings.
        db: Temporary storage.
    """
    cid = db.create_chat()
    client = Mock()
    client.n_ctx.return_value = 8192
    client.stream_chat.side_effect = ServerError("down")
    service = headless_repl(db, cid, cfg, client).generation
    service.pending_warmup = CacheWarmup(cid, 99, "completed")
    service.ask_side_question(cid, "title")
    assert service.pending_warmup is None


def test_skipped_and_cancelled_warming(cfg, db):
    """Skip incompatible chats and discard any measurements for interrupted work.

    Args:
        cfg: Temporary settings.
        db: Chat database.
    """
    cid = db.create_chat()
    cfg.thinking = "off"
    db.set_chat_thinking(cid, "on")
    client = Mock()
    args = (cfg, db, client, cid, Estimator(), 8192)
    assert compaction.warm_cache(*args) is None
    cfg.cache_warming = "never"
    db.set_chat_thinking(cid, "off")
    assert compaction.warm_cache(*args) is None
    client.stream_chat.assert_not_called()

    cfg.cache_warming = "auto"
    cancel = Event()
    client.stream_chat.return_value = [
        ("progress", {"processed": 4}), ("done", {"finish_reason": "length"})]
    result = compaction.warm_cache(*args, cancel=cancel,
                                   progress=lambda text: cancel.set() if "tokens" in text else None)
    assert result.status == "cancelled"
    assert result.measurements({"timings": {"cache_n": 20}}) == {}
    assert compaction.warm_cache(*args, cancel=cancel) is None
    client.stream_chat.assert_called_once()
