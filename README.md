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
Nothing else: no admin rights, no Windows language packs, no external programs.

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
| `open_chat(query)` | search by name/number and open the result whose title matches (OCR); the header is checked afterwards. Returns `{result: opened/already_open/not_found/wrong_chat/ambiguous/not_typed/unverified, title}` (`ambiguous`: several chats match a partial name — nothing is opened) + header screenshot |
| `current_chat()` | title of the open chat (OCR) + header screenshot |
| `read_messages(limit, older, timeout_s)` | messages of the open chat, oldest→newest: `{direction: in/out, kind: text/media/call, text}` (`media` = photo/video/file bubble, `call` = call notice). `older` skips the N newest, so chained calls `(100,0)`, `(100,100)`, `(100,200)`… walk back through history without duplicates; each call continues from where the previous one stopped (cached ~10 min per chat). History is loaded by scrolling in the background, ≈10 messages/s, bounded by `timeout_s` (default `desktop.read_timeout` = 30 s, max 180). A trailing `kind: notice` item (`loaded`, `reached_start`) appears when fewer messages were available. No sender names or dates — use `screenshot('chat')` |
| `send_message(chat, text)` | send text (Unicode, emoji, multi-line) to `chat`. The open chat's title is checked by OCR first (and `chat` opened if needed); **nothing is sent unless it matches** |
| `send_attachment(chat, local_path, caption)` | send any file to `chat` (checked like `send_message`); images/videos via Viber's preview with caption, documents directly (caption follows as a separate message) |
| `download_attachment(index, timeout_s)` | download a **file** attachment of the open chat (`index` 0 = newest, same order as `media` items); scrolls to it, clicks Viber's download arrow in the background and returns the saved path (documents land in `~\Downloads`) plus an image of the bubble. Already-downloaded files aren't clicked (that would open them); files expired on Viber's servers return `not_available` |
| `pull_latest_media(count, dest_dir, include_documents)` | copy newest files from `Documents\ViberDownloads`; `include_documents` also looks in `~\Downloads` |
| `screenshot(area)` | `chat`, `chat_header`, `chat_list` or `window` |
| `dump_ui()` | live UI Automation tree, for recalibration |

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
- **Chat identity** — titles and search results aren't in the UI tree, so they're read
  with a bundled offline OCR (`viber_mcp/ocr.py`: line finding in numpy + PaddleOCR's
  PP-OCRv5 "eslav" recognizer — Ukrainian/Russian/Belarusian + Latin, 8 MB, Apache-2.0 —
  run by onnxruntime, ~5 ms per line). `open_chat` clicks the
  result row whose text matches the query and then checks the header; sending
  re-checks the header right before typing.
- **Clipboard** — emoji and files go through it; its text content is restored
  right after (non-text content, e.g. a copied image, is not preserved).
- **Received files** — Viber auto-saves viewed media to `Documents\ViberDownloads`;
  documents are downloaded on demand (`download_attachment`) into `~\Downloads`.
  Attachment bubbles aren't in the UI tree: they're found via their forward button
  and probed in the window bitmap (bubble edge, download-arrow vs file-type icon).
  Viber keeps files on its servers only for a limited time.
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
