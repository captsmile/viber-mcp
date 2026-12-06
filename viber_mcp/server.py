"""viber-mcp: MCP server for reading/writing Viber chats via Viber Desktop on Windows.

Transports:
  stdio — the MCP client (e.g. Claude Code) starts the server itself
  sse   — for an agent on another machine: http://<this-host>:8765/sse
"""
import json
import os
import sys

from mcp.server.fastmcp import FastMCP, Image

from .desktop import ViberDesktop

CFG_PATH = os.environ.get("VIBER_MCP_CONFIG", "config.json")


def load_cfg() -> dict:
    path = CFG_PATH
    if not os.path.isfile(path):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for name in ("config.json", "config.example.json"):
            alt = os.path.join(root, name)
            if os.path.isfile(alt):
                path = alt
                break
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


cfg = load_cfg()
srv = cfg.get("server", {})
mcp = FastMCP("viber", host=srv.get("host", "0.0.0.0"), port=srv.get("port", 8765))

_viber = None


def viber() -> ViberDesktop:
    global _viber
    if _viber is None:
        _viber = ViberDesktop(cfg)
    return _viber


@mcp.tool()
def dump_ui() -> str:
    """Return the live Viber UI Automation tree. Use to recalibrate class prefixes in config.json."""
    return viber().dump_ui()


@mcp.tool()
def screenshot(area: str = "chat") -> Image:
    """Screenshot of the Viber window. area: 'chat' (open conversation), 'chat_header'
    (title of the open chat), 'chat_list' (left pane) or 'window'.
    Use it to read things the UI tree doesn't expose: chat titles, senders, times, images."""
    return Image(data=viber().screenshot(area), format="png")


@mcp.tool()
def list_chats() -> Image:
    """Recent chats as a screenshot of the chat list (titles are not exposed to UI
    Automation) — read the titles from the image."""
    return Image(data=viber().list_chats()["image"], format="png")


@mcp.tool()
def open_chat(query: str):
    """Open a chat by searching for its name/number and opening the first result.
    Returns 'opened=True|False' plus a screenshot of the chat header — CHECK the
    title in the image before sending anything."""
    ok = viber().open_chat(query)
    return [f"opened={ok}", Image(data=viber().screenshot("chat_header"), format="png")]


@mcp.tool()
def read_messages(limit: int = 20, older: int = 0, timeout_s: float = 0) -> list:
    """Read messages of the open chat, oldest->newest:
    [{direction: 'in'|'out', kind: 'text'|'media', text}].

    older: skip this many newest messages (pagination). Chain calls to walk back through
      history without duplicates: (100, 0), (100, 100), (100, 200)... Each call continues
      scrolling from where the previous one stopped (read history is cached ~10 min per
      chat; opening a chat or sending resets it), so it doesn't reload from the bottom.
    limit=0: everything that can be loaded within the time limit.
    timeout_s: time budget for this call (default desktop.read_timeout = 30 s, max 180).
      Viber loads roughly 10 messages per second of scrolling.
    If fewer messages than requested were available, a last item
    {kind: 'notice', loaded: N, reached_start: bool, text} says why (time limit -> call
    again with the same arguments to continue; reached_start -> beginning of the chat).
    Sender names and dates are not exposed by Viber's UI tree — use screenshot('chat')."""
    return viber().read_messages(limit, older, timeout_s or None)


@mcp.tool()
def send_message(text: str) -> bool:
    """Type and send a text message in the currently open chat."""
    return viber().send_message(text)


@mcp.tool()
def send_attachment(local_path: str, caption: str = "") -> bool:
    """Send a local file (path on the Viber PC) as an attachment in the open chat.
    Any type: images/videos go through Viber's preview (caption attached); documents
    (txt, docx, xlsx, pdf, ...) are sent directly and the caption follows as a separate message."""
    return viber().send_attachment(local_path, caption or None)


@mcp.tool()
def pull_latest_media(count: int = 5, dest_dir: str = "") -> list:
    """Copy the newest received files from Viber's downloads folder to dest_dir
    (default paths.pull_dest). Returns local paths with size and time."""
    return viber().pull_latest_media(count, dest_dir or None)


def main():
    transport = sys.argv[1] if len(sys.argv) > 1 else "sse"
    mcp.run(transport=transport)


if __name__ == "__main__":
    main()
