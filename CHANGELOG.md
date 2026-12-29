# Changelog

All notable changes to amoeba-chat are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and amoeba-chat uses
[Semantic Versioning](https://semver.org/). Releases that migrate the database say so,
because an older version can't open the database afterwards.

## [Unreleased]

## [0.3.0] - 2026-12-28

### Added

- Per-reply timing for compaction waits, server response, first token, first
  visible answer, thinking, answer streaming and total elapsed time. The measurements
  are saved with replies and included in JSONL exports.
- Configurable cache warming after compaction (`auto`, `always`, `never`).
  Warmups follow the chat's thinking settings with a one-token limit. By default,
  warming runs when prompt caching is enabled.
  Timing reports now show warming duration and the next request's cached token count.

### Changed

- Renamed the command to `amoeba-chat` and the environment variables to
  `AMOEBA_CHAT_URL`, `AMOEBA_CHAT_API_KEY` and `AMOEBA_CHAT_CONFIG`. The new variables
  take precedence over the old ones. Config and database paths are unchanged.
- Default command-line export and backup names now start with `amoeba-chat-`.
  The JSONL format and in-chat `/export` names are unchanged.

### Deprecated

- The `amoeba` command and the `AMOEBA_URL`, `AMOEBA_API_KEY` and `AMOEBA_CONFIG`
  environment variables still work with warnings until their removal in v1.0.0.

## [0.2.0] - 2026-12-27

### Added

- `/think` controls thinking and its token budget per chat. Set the global default in
  `config.toml`. See `/help` for the options.
- `/copy` copies the last reply to the clipboard as Markdown, without terminal margins
  or line wrapping.

### Changed

- Compaction, cache warming, `/title` and `/distill` now run with thinking disabled
  regardless of the chat or global setting.
- Saving a message with its attachments and undoing an exchange each use a single
  database transaction.
- Separate services now handle chat lifecycle and reply generation outside the
  interactive chat loop.
- The intro banner now shows `amoeba-chat` instead of `amoeba`.

### Fixed

- `/retry` keeps the previous reply if generation fails or stops early.
- `/undo` and `/retry` clear summaries that cover removed messages.
- Compaction rejects truncated summaries.
- Cancelled or failed compaction no longer hides earlier messages from subsequent prompts.

## [0.1.1] - 2026-12-13

### Added

- Releases are published to PyPI as `amoeba-chat` (`uv tool install amoeba-chat`); the
  command is still `amoeba`.

### Changed

- The package is now named `amoeba-chat`, and the repository moved to
  `github.com/mobiusdroid/amoeba-chat`. If you installed 0.1.0, run
  `uv tool uninstall amoeba` before installing this release. Your chats and config are
  kept.

## [0.1.0] - 2026-12-11

First release.

### Added

- Terminal chat client for llama.cpp's `llama-server`, with replies streamed as they arrive
  and a stats line showing prompt, cache and generation timing after each reply.
- Prompts built so llama-server's KV cache is reused between turns.
- Automatic and manual (`/compact`) compaction of long chats into a summary, run in the
  background, with `/summary` to view or edit it.
- Memories for all chats or a single chat, and memory suggestions from compaction to review
  with `/review`.
- Text files, PDFs and images as attachments, including images pasted from the clipboard.
- Markdown rendering of replies, with syntax-highlighted code blocks (`code_theme`).
- Chat list, search, and per-chat input history.
- `amoeba export chats` to amoeba's JSONL format (`amoeba-chat/1`, built on OpenAI's chat
  format) or Markdown, `amoeba export memories`, and `amoeba backup`.
- `amoeba import chats` for amoeba JSONL and OpenAI-format chats, and
  `amoeba import memories`.

[Unreleased]: https://github.com/mobiusdroid/amoeba-chat/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/mobiusdroid/amoeba-chat/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/mobiusdroid/amoeba-chat/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/mobiusdroid/amoeba-chat/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/mobiusdroid/amoeba-chat/releases/tag/v0.1.0
