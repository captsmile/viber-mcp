# viber-mcp

MCP server that lets an agent read and write Viber chats (text **and files**)
by driving **Viber Desktop on Windows**. No reverse-engineering, no custom
protocol client — the real Viber app keeps your auth and E2E crypto.

It works in the background: the Viber window is never activated, so you can
keep working in other apps while the agent reads and sends messages.

## Requirements
- Windows, Python 3.10+
- Viber Desktop installed and signed in (secondary device of your phone)
- The Viber window open and **not minimized** — it may sit behind other windows
  or on another monitor (if minimized, it's restored without activation)

## Setup

    python -m venv .venv
    .venv\Scripts\pip install -r requirements.txt

`config.json` is optional — without it `config.example.json` is used.

## Connect to Claude
**Claude Code on the Viber PC (stdio — Claude starts the server itself):**

    claude mcp add viber --scope user -e PYTHONPATH=C:\path\to\viber-mcp -- C:\path\to\viber-mcp\.venv\Scripts\python.exe -m viber_mcp.server stdio

Claude Desktop: the same command/args/env in `claude_desktop_config.json` under `mcpServers`.

**Agent on another machine (SSE):** run `powershell -ExecutionPolicy Bypass -File run.ps1`
on the Viber PC and point the client at `http://<viber-pc>:8765/sse`.
Paths in `send_attachment` / `pull_latest_media` are paths on the Viber PC.

## Tools
| tool | what it does |
|---|---|
| `list_chats()` | screenshot of the chat list (titles aren't in the UI tree — read them from the image) |
| `open_chat(query)` | search by name/number, open the first result; returns `opened=` + header screenshot |
| `read_messages(limit, older, timeout_s)` | messages of the open chat, oldest→newest: `{direction: in/out, kind: text/media, text}`. `older` skips the N newest, so chained calls `(100,0)`, `(100,100)`, `(100,200)`… walk back through history without duplicates; each call continues from where the previous one stopped (cached ~10 min per chat). History is loaded by scrolling in the background, ≈10 messages/s, bounded by `timeout_s` (default `desktop.read_timeout` = 30 s, max 180). A trailing `kind: notice` item (`loaded`, `reached_start`) appears when fewer messages were available. No sender names or dates — use `screenshot('chat')` |
| `send_message(text)` | send text (Unicode, emoji, multi-line) to the open chat |
| `send_attachment(local_path, caption)` | send any file; images/videos via Viber's preview with caption, documents directly (caption follows as a separate message) |
| `pull_latest_media(count, dest_dir)` | copy newest files from `Documents\ViberDownloads` |
| `screenshot(area)` | `chat`, `chat_header`, `chat_list` or `window` |
| `dump_ui()` | live UI Automation tree, for recalibration |

**The agent should check the chat title in `open_chat`'s image before sending.**
Opening a chat marks it read.

## How it works
- **Reading** — Windows UI Automation (read-only calls don't activate the window).
  The Qt/QML tree exposes message texts, the search field, the composer and the
  send button; chat titles, sender names and timestamps are NOT exposed, hence
  the screenshots.
- **Input** — clicks and text are posted as window messages straight to Viber's
  window (`viber_mcp/winbg.py`). UIA writes (SetValue/Invoke) are avoided because
  Qt activates the window on them. Key combos (Ctrl+V, Ctrl+A, Shift+Enter) briefly
  fake the modifier state of Viber's input thread only.
- **Screenshots** — `PrintWindow`, so they're correct even when Viber is covered.
- **Clipboard** — emoji and files go through it; its text content is restored
  right after (non-text content, e.g. a copied image, is not preserved).
- **Received files** — Viber auto-saves media to `Documents\ViberDownloads`.
- The local `viber.db` is encrypted; this project does not touch it.

## Recalibration
Elements are found by class-name *prefixes* in `desktop.classes` (numeric QML
suffixes like `_QMLTYPE_943` change between Viber builds). Checked on Viber
Desktop 29.7. If something stops matching after an update, call `dump_ui` and
update the prefix in `config.json`.

## Caveat
Automating a personal Viber account is against Viber's ToS and there is no
official personal API (the Bot API is for public bots only).

## Contributing & license
Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).
Licensed under the [MIT License](LICENSE).
