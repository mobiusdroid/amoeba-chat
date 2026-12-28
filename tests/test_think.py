"""Per-chat thinking controls, from /think and config through the HTTP request."""

import json

import httpx
import pytest
from test_unsaved_chat import repl

from amoeba import compaction, config
from amoeba.client import Client
from amoeba.context import Estimator
from amoeba.db import DB
from amoeba.repl import Repl


def test_help_and_draft_status(cfg, db, capsys):
    """Help lists all options and an unsent draft never writes a preference."""
    r = repl(cfg, db)
    r.dispatch("/help")
    help_text = capsys.readouterr().out
    for option in ("on", "off", "<tokens>", "default"):
        assert f"/think {option}" in help_text
    assert "thinking =" in help_text
    assert "Cache warming follows" in help_text
    r.dispatch("/think")
    assert "sampling and server" in capsys.readouterr().out
    r.dispatch("/think 256")
    assert "saved with your first message" in capsys.readouterr().out
    r.dispatch("/new")
    r.dispatch("/think")
    assert "global" in capsys.readouterr().out
    assert not db.list_chats()
    assert not db.con.execute("SELECT 1 FROM state WHERE key LIKE 'thinking:%'").fetchone()


def test_saved_setting_reopens_and_resets(tmp_path, cfg, capsys):
    """A saved override survives reopening, stays local and resets to a live default."""
    path = tmp_path / "chat.db"
    db = DB(path)
    r = repl(cfg, db, "first", "second")
    r.dispatch("/think OFF")
    r.send("one")
    first = r.chat_id
    assert r.client.calls[0]["chat_template_kwargs"] == {"enable_thinking": False}
    r.dispatch("/new")
    r.send("two")
    assert "chat_template_kwargs" not in r.client.calls[1]
    db.close()

    db = DB(path)
    cfg.thinking = 128
    r = repl(cfg, db, "third", "fourth")
    r.dispatch(f"/open {first}")
    r.dispatch("/think")
    assert "thinking: off · this chat" in capsys.readouterr().out
    r.dispatch("/think 512")
    r.dispatch("/retry")
    assert r.client.calls[-1]["reasoning_budget_tokens"] == 512
    r.dispatch("/think default")
    assert "budget 128 tokens" in capsys.readouterr().out
    assert db.chat_thinking(first) is None
    cfg.thinking = 64
    r.send("again")
    assert r.client.calls[-1]["reasoning_budget_tokens"] == 64
    db.close()


def test_delete_removes_override(db, cfg):
    """Chat deletion removes its preference even when a UUID is later reimported."""
    cid = db.create_chat()
    uuid = db.get_chat(cid)["uuid"]
    repl(cfg, db, chat_id=cid).dispatch("/think off")
    db.delete_chat(cid)
    assert db.chat_thinking(db.create_chat(uuid=uuid)) is None


@pytest.mark.parametrize("bad", ["-1", "0", "1.5", "yes", "on 256", "2147483648", "9" * 5000])
def test_bad_command_keeps_override(cfg, db, capsys, bad):
    """Invalid input shows usage without replacing the saved mode.

    Args:
        cfg: Temporary configuration.
        db: Temporary storage.
        capsys: Terminal output.
        bad: Invalid command argument.
    """
    r = repl(cfg, db, chat_id=db.create_chat())
    r.dispatch("/think 256")
    r.dispatch(f"/think {bad}")
    assert "usage: /think" in capsys.readouterr().out
    assert db.chat_thinking(r.chat_id) == "256"


@pytest.mark.parametrize("value", ["default", "on", "off", 256])
def test_global_setting(tmp_path, value):
    """Load every supported global setting from TOML.

    Args:
        tmp_path: Trusted temporary directory.
        value: Mode name or numeric budget.
    """
    path = tmp_path / "config.toml"
    path.write_text(f"thinking = {json.dumps(value)}\n")
    assert config.load(path).thinking == value


@pytest.mark.parametrize("bad", ["true", "0", "-4", "1.5", '"sometimes"'])
def test_invalid_config_exits(tmp_path, bad):
    """A bad global setting is explained at startup.

    Args:
        tmp_path: Trusted temporary directory.
        bad: Invalid TOML value for thinking.
    """
    path = tmp_path / "config.toml"
    path.write_text(f"thinking = {bad}\n")
    with pytest.raises(SystemExit, match="invalid thinking setting"):
        config.load(path)


def test_request_overrides_are_isolated(cfg, db):
    """Check final HTTP bodies, including restoration of conflicting sampling fields."""
    cfg.sampling = {
        "temperature": 0.6,
        "reasoning_effort": "none",
        "reasoning_budget_tokens": 11,
        "thinking_budget_tokens": 12,
        "chat_template_kwargs": {"enable_thinking": False, "custom": "keep"},
    }
    bodies = []

    def reply(request):
        """Record one generation request and send a complete reply.

        Args:
            request: Outgoing chat request.

        Returns:
            A streamed response containing one answer.
        """
        bodies.append(json.loads(request.content))
        event = {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
        return httpx.Response(200, text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n")

    client = Client(cfg)
    client.http.close()
    client._props = {"n_ctx": 8192}
    with httpx.Client(transport=httpx.MockTransport(reply), base_url="http://test") as http:
        client.http = http
        r = Repl(cfg, db, client, None)
        for mode in ("on", "256", "off", "default"):
            r.dispatch(f"/think {mode}")
            r.send("hello")
        cfg.sampling["reasoning_effort"] = "high"
        cfg.sampling["chat_template_kwargs"].update(enable_thinking=True, reasoning_effort="high")
        r.dispatch("/think 128")
        r.dispatch("/title")
        cfg.sampling.update(n_predict=20, max_completion_tokens=30, max_tokens=40, n_cmpl=2, n=3)
        compaction.warm_cache(cfg, db, client, r.chat_id, Estimator(), 8192)
        r.dispatch("/retry")

    on, limited, off, default, title, warm, retry = bodies
    assert warm["max_tokens"] == warm["n"] == 1
    assert not {"n_predict", "max_completion_tokens", "n_cmpl"} & warm.keys()
    for key in ("chat_template_kwargs", "reasoning_effort", "reasoning_budget_tokens"):
        assert warm[key] == retry[key]
    assert retry["n_predict"] == 20 and retry["max_completion_tokens"] == 30
    assert retry["n_cmpl"] == 2 and retry["n"] == 3 and retry["max_tokens"] == 40
    assert title["chat_template_kwargs"] == {"enable_thinking": False, "custom": "keep"}
    assert not {"reasoning_effort", "reasoning_budget_tokens", "thinking_budget_tokens"} & title.keys()
    assert retry["chat_template_kwargs"]["enable_thinking"] is True
    assert retry["reasoning_effort"] == "high" and retry["reasoning_budget_tokens"] == 128
    for body in bodies:
        assert body["temperature"] == 0.6 and body["cache_prompt"] and body["stream"]
        assert body["chat_template_kwargs"]["custom"] == "keep"
        assert "thinking" not in body
    for body in (on, limited, off):
        assert "reasoning_effort" not in body and "thinking_budget_tokens" not in body
    assert on["chat_template_kwargs"]["enable_thinking"] is True
    assert limited["chat_template_kwargs"]["enable_thinking"] is True
    assert limited["reasoning_budget_tokens"] == 256
    assert off["chat_template_kwargs"]["enable_thinking"] is False
    assert "reasoning_budget_tokens" not in on and "reasoning_budget_tokens" not in off
    assert default["chat_template_kwargs"]["enable_thinking"] is False
    assert default["reasoning_effort"] == "none"
    assert default["reasoning_budget_tokens"] == 11 and default["thinking_budget_tokens"] == 12


@pytest.mark.parametrize("global_mode,chat_mode", [("default", "default"), ("on", "default"),
                                                    (256, "on"), ("off", "128"),
                                                    (256, "default"), ("on", "off")])
def test_side_questions_compaction_and_warmup(cfg, db, global_mode, chat_mode):
    """Only warming follows the chat's thinking settings among internal operations.

    Args:
        cfg: Temporary settings.
        db: Temporary database.
        global_mode: Configured thinking default.
        chat_mode: Per-chat override or default.
    """
    cid = db.create_chat()
    db.add_message(cid, "user", "question")
    db.add_message(cid, "assistant", "answer")
    cfg.thinking = global_mode
    r = repl(cfg, db, "title", "no suggestions", "summary", "warm", chat_id=cid)
    r.dispatch(f"/think {chat_mode}")
    r.dispatch("/title")
    r.dispatch("/distill")
    assert compaction.run(cfg, db, r.client, cid, Estimator(), 8192).ok
    compaction.warm_cache(cfg, db, r.client, cid, Estimator(), 8192)
    assert [call.get("max_tokens") for call in r.client.calls] == [
        32, None, int(cfg.summary_words * 2.2) + 400, 1]
    for call in r.client.calls[:-1]:
        assert call["chat_template_kwargs"] == {"enable_thinking": False}
        assert "reasoning_budget_tokens" not in call
    warm = r.client.calls[-1]
    r.send("follow up")
    reply = r.client.calls[-1]
    for key in ("chat_template_kwargs", "reasoning_budget_tokens"):
        assert warm.get(key) == reply.get(key)
