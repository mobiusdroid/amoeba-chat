"""Exports and backups made with their default names are ignored by git, so private chats
can't be committed by accident when amoeba runs inside the repository."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import headless_repl

from amoeba import cli
from amoeba.db import DB

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def ignored(name: str) -> bool:
    """Check whether git ignores a path in this repository.

    Args:
        name: The path, relative to the repository.

    Returns:
        True if it is ignored.
    """
    return subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", name]
                          ).returncode == 0


def test_every_default_export_and_backup_name_is_gitignored(tmp_path, monkeypatch):
    """Every export and backup written under its default name is ignored by git."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'data_dir = "{tmp_path / "data"}"\n')
    db = DB(tmp_path / "data" / "chat.db")
    chat = db.create_chat("my private chat")
    mid = db.add_message(chat, "user", "secret")
    db.add_attachment(mid, "image", "p.png", "image/png", data=b"\x89PNG\r\n\x1a\n")
    db.add_memory("a memory")

    for args in (["export", "chats"],
                 ["export", "chats", "--format", "markdown"], ["export", "memories"],
                 ["backup"]):
        assert cli.main(["--config", str(cfg), *args]) == 0

    r = headless_repl(db, chat)
    for fmt in ("markdown", "jsonl"):
        r.cmd_export(fmt)

    made = sorted(p.relative_to(work).as_posix() + ("/" if p.is_dir() else "")
                  for p in work.rglob("*"))
    assert len([m for m in made if "/" not in m.rstrip("/")]) == 6   # all six were written
    for pattern in ("amoeba-chat-chats-*.jsonl", "amoeba-chat-markdown-*",
                    "amoeba-chat-memories-*.json", "amoeba-chat-backup-*.db"):
        assert len(list(work.glob(pattern))) == 1
    not_ignored = [m for m in made if not ignored(m)]
    assert not_ignored == [], f"would be committable: {not_ignored}"


def test_legacy_exports_remain_private():
    """Default exports from older releases must still be ignored."""
    for name in ("amoeba-chats-20261210-1530.jsonl", "amoeba-markdown-20261210-1530/chat.md",
                 "amoeba-memories-20261210-1530.json", "amoeba-backup-20261210-1530.db"):
        assert ignored(name), name


def test_markdown_export_in_a_chat_goes_into_its_own_folder(tmp_path, monkeypatch):
    """/export markdown writes into its own folder, not loose files."""
    monkeypatch.chdir(tmp_path)
    db = DB(tmp_path / "chat.db")
    chat = db.create_chat("t")
    db.add_message(chat, "user", "hi")
    r = headless_repl(db, chat)
    r.cmd_export("")
    assert [p.name for p in (tmp_path / f"chat-{chat}-markdown").iterdir()] == [f"{chat:04d}-t.md"]
    assert not list(tmp_path.glob("*.md"))


def test_source_files_are_not_ignored():
    """The project's own files aren't ignored by mistake."""
    for name in ("README.md", "pyproject.toml", "uv.lock", "src/amoeba/repl.py",
                 "tests/test_db.py", ".github/workflows/ci.yaml"):
        assert not ignored(name), name
