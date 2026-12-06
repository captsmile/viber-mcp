"""Viber Desktop (Windows) backend — works in the background, without taking focus.

Reading uses Windows UI Automation (read-only UIA calls don't activate the window).
Input is delivered as window messages (see winbg.py): UIA *write* calls (SetValue/Invoke)
make Qt activate the Viber window, so we never use them. Screenshots use PrintWindow, so
Viber may sit behind other windows or on another monitor — it only must not be minimized
(it is restored without activation if it is).

Viber Desktop is Qt/QML: the UIA tree exposes message texts, the search field, the
composer and the send button, but NOT chat titles or sender names. Where text isn't
exposed we return a PNG of the relevant window area so the agent can read it visually.

Element lookup uses class-name *prefixes* from config (numeric QML suffixes like
`_QMLTYPE_943` change between Viber builds). Recalibrate with dump_ui().
"""
import os
import shutil
import subprocess
import threading
import time
from typing import Dict, List, Optional

import uiautomation as auto

from .winbg import (VK_CONTROL, BackgroundWindow, clipboard_get_text, clipboard_set_files,
                    clipboard_set_text)

DEFAULT_CLASSES = {
    "search_input": "TextFieldItem_",
    "split_view": "SplitView_",
    "chat_stack": "StackView_",
    "message_text": "TextEditItem_",
    "feed_item": "FeedDelegate_",
    "composer": "QQuickTextEdit",
    "send_button": "SendToolbarButton",
    "section_header": "PrimaryButton_",  # collapse chevron next to "Conversations" in search results
    "first_row_offset": 52,              # px from that chevron's center to the first result row
    "popup": "QQuickPopupItem",          # overlay used for the attachment preview
    "preview_caption": "TextArea_",      # caption field in the attachment preview
    "preview_send": "RoundIconButton_",  # send button in the attachment preview
}


class ViberDesktop:
    def __init__(self, cfg: dict):
        d = cfg.get("desktop", {})
        self.title = d.get("window_title", "Rakuten Viber")
        self.exe = os.path.expandvars(d.get("exe", r"%LOCALAPPDATA%\Viber\Viber.exe"))
        self.downloads = os.path.expanduser(os.path.expandvars(
            d.get("downloads_dir", r"~\Documents\ViberDownloads")))
        pull = cfg.get("paths", {}).get("pull_dest", "./pulled")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.pull_dest = os.path.normpath(pull if os.path.isabs(pull) else os.path.join(root, pull))
        self.cls = {**DEFAULT_CLASSES, **d.get("classes", {})}
        self.delay = float(d.get("ui_delay", 1.0))
        self.restore_focus = bool(d.get("restore_focus", True))
        self.read_timeout = float(d.get("read_timeout", 15))
        self._lock = threading.RLock()

    # ---- plumbing ---------------------------------------------------------
    def _call(self, fn, *a, **kw):
        # MCP may call tools from any thread; UIA needs COM init per thread.
        with self._lock, auto.UIAutomationInitializerInThread():
            prev = auto.GetForegroundWindow()
            try:
                return fn(*a, **kw)
            finally:
                # Safety net only — nothing here should activate Viber.
                if self.restore_focus and prev and auto.GetForegroundWindow() != prev:
                    try:
                        auto.SetForegroundWindow(prev)
                    except Exception:
                        pass

    def _window(self, start: bool = True):
        win = auto.WindowControl(searchDepth=1, Name=self.title)
        if not win.Exists(1):
            if not start or not os.path.isfile(self.exe):
                raise RuntimeError(f"Viber Desktop window '{self.title}' not found. Start Viber Desktop.")
            subprocess.Popen([self.exe])
            if not win.Exists(30):
                raise RuntimeError("Viber Desktop did not open a window in 30s.")
        bg = BackgroundWindow(win.NativeWindowHandle)
        bg.ensure_restored()
        return win, bg

    def _find(self, root, key: str, max_depth: int = 8):
        pref = self.cls[key]
        for c, _ in auto.WalkControl(root, maxDepth=max_depth):
            if (c.ClassName or "").startswith(pref) and c.BoundingRectangle.width() > 0:
                return c
        return None

    def _require(self, root, key: str):
        c = self._find(root, key)
        if c is None:
            raise RuntimeError(f"Viber element '{key}' (class prefix '{self.cls[key]}') not found — "
                               f"open the right screen or recalibrate via dump_ui().")
        return c

    def _value(self, ctrl) -> str:
        try:
            return ctrl.GetValuePattern().Value or ""
        except Exception:
            return ""

    def _clear_search(self, win, bg) -> None:
        search = self._require(win, "search_input")
        if self._value(search):
            bg.click_rect(search.BoundingRectangle)
            bg.clear_focused_field()
            time.sleep(self.delay * 0.5)

    # ---- tools ------------------------------------------------------------
    def dump_ui(self, max_depth: int = 12) -> str:
        return self._call(self._dump_ui, max_depth)

    def _dump_ui(self, max_depth: int) -> str:
        win, _ = self._window()
        W = win.BoundingRectangle
        out = []
        for c, d in auto.WalkControl(win, includeTop=True, maxDepth=max_depth):
            r = c.BoundingRectangle
            val = self._value(c).replace("\n", " ")[:60] if c.ControlTypeName == "EditControl" else ""
            out.append(f"{'  ' * d}{c.ControlTypeName} cls='{c.ClassName}' name='{c.Name}' "
                       f"rel=({r.left - W.left},{r.top - W.top},{r.width()}x{r.height()})"
                       + (f" value='{val}'" if val else ""))
        return "\n".join(out)

    def screenshot(self, area: str = "window") -> bytes:
        return self._call(self._screenshot, area)

    def _screenshot(self, area: str) -> bytes:
        win, bg = self._window()
        left, top, right, bottom = bg.rect()
        split = self._require(win, "split_view").BoundingRectangle
        if area == "chat_list":
            return bg.capture_png((left, top, split.left, bottom))
        if area == "chat":
            return bg.capture_png((split.left, top, right, bottom))
        if area == "chat_header":
            return bg.capture_png((split.left, split.top, right, split.top + 110))
        return bg.capture_png()

    def list_chats(self) -> Dict:
        return self._call(self._list_chats)

    def _list_chats(self) -> Dict:
        win, bg = self._window()
        self._clear_search(win, bg)
        return {"image": self._screenshot("chat_list")}

    def open_chat(self, query: str) -> bool:
        return self._call(self._open_chat, query)

    def _open_chat(self, query: str) -> bool:
        win, bg = self._window()
        split = self._require(win, "split_view").BoundingRectangle
        search = self._require(win, "search_input")
        bg.click_rect(search.BoundingRectangle)
        bg.clear_focused_field()
        bg.type_text(query)
        time.sleep(self.delay * 1.5)
        # Result rows aren't in the UIA tree. Anchor on the first section header's collapse
        # chevron ("Conversations"/"Contacts") and click the row right below it.
        headers = sorted(
            (c.BoundingRectangle for c, _ in auto.WalkControl(win, maxDepth=3)
             if (c.ClassName or "").startswith(self.cls["section_header"])
             and 0 < c.BoundingRectangle.width() and c.BoundingRectangle.right <= split.left),
            key=lambda r: r.top)
        opened = False
        if headers:
            h = headers[0]
            wl = bg.rect()[0]
            bg.click((wl + split.left) // 2, (h.top + h.bottom) // 2 + int(self.cls["first_row_offset"]))
            time.sleep(self.delay)
            opened = self._find(win, "composer") is not None
        self._clear_search(win, bg)  # restore the normal chat list
        return opened

    def read_messages(self, limit: int = 20, older: int = 0) -> List[Dict]:
        return self._call(self._read_messages, limit, older)

    def _read_messages(self, limit: int, older: int = 0) -> List[Dict]:
        """`limit` messages ending `older` messages before the newest one (older=0 -> latest).

        When more history is needed than is currently loaded, the feed is scrolled up with
        background wheel messages (Viber lazy-loads history) and scrolled back afterwards.
        The whole call is bounded by desktop.read_timeout seconds (default 15); if history
        runs out or time is up, fewer messages are returned plus a trailing
        {"kind": "notice"} item saying why.
        """
        win, bg = self._window()
        acc = self._snapshot(win)
        older = max(0, older)
        need = (limit or 0) + older
        if older == 0 and (not limit or len(acc) >= limit):
            return acc[-limit:] if limit else acc
        deadline = time.time() + self.read_timeout
        S = self._require(win, "chat_stack").BoundingRectangle
        x, y = (S.left + S.right) // 2, (S.top + S.bottom) // 2
        acc = self._scroll_to_bottom(win, bg, x, y, acc, deadline)  # start from the newest
        bottom = acc[-1] if acc else None
        stalls, reason = 0, None
        try:
            while len(acc) < need:
                if time.time() > deadline - 3:  # keep ~3 s to scroll back
                    reason = "time limit reached"
                    break
                bg.wheel(x, y, 3)
                time.sleep(0.25)
                merged = self._merge_older(self._snapshot(win), acc)
                back = 0
                while merged is None and back < 3:  # jumped past the overlap -> step back
                    bg.wheel(x, y, -1)
                    back += 1
                    time.sleep(0.3)
                    merged = self._merge_older(self._snapshot(win), acc)
                if merged is None:
                    reason = "lost track of the scroll position"
                    break
                if len(merged) == len(acc):
                    stalls += 1  # top of history, or Viber still loading it
                    if stalls >= 4:
                        reason = "start of the chat reached"
                        break
                    time.sleep(0.5 * stalls)
                else:
                    stalls = 0
                acc = merged
        finally:
            self._scroll_to_bottom(win, bg, x, y, None, deadline + 5, bottom)
        end = max(0, len(acc) - older)
        out = acc[max(0, end - limit):end] if limit else acc[:end]
        if reason and len(acc) < need:
            out.append({"direction": "", "kind": "notice",
                        "text": f"{reason}: only {len(acc)} of {need} messages loaded"})
        return out

    def _scroll_to_bottom(self, win, bg, x: int, y: int, snap: Optional[List[Dict]] = None,
                          deadline: float = 0, bottom: Optional[Dict] = None) -> List[Dict]:
        """Wheel down until the known newest message is last (or the feed stops changing)."""
        snap = snap if snap is not None else self._snapshot(win)
        deadline = deadline or time.time() + 5
        while True:
            if bottom is not None and snap and snap[-1] == bottom:
                return snap
            bg.wheel(x, y, -30)
            time.sleep(0.3)
            nxt = self._snapshot(win)
            if (bottom is None and nxt == snap) or time.time() > deadline:
                return nxt
            snap = nxt

    @staticmethod
    def _merge_older(snap: List[Dict], acc: List[Dict]) -> Optional[List[Dict]]:
        """Prepend messages from `snap` (a view scrolled further up) to `acc`, aligning on
        the longest suffix of snap that equals a prefix of acc. None if they don't overlap."""
        if not acc:
            return list(snap)
        # Require >= 2 matching messages so one repeated item (e.g. two media bubbles,
        # which carry no text) can't create a false alignment.
        for k in range(min(len(snap), len(acc)), min(2, len(snap), len(acc)) - 1, -1):
            if snap[len(snap) - k:] == acc[:k]:
                return snap[:len(snap) - k] + acc
        # Whole snapshot may sit inside acc (nothing new loaded yet).
        n = len(snap)
        if n and any(acc[i:i + n] == snap for i in range(len(acc) - n + 1)):
            return acc
        return None

    def _snapshot(self, win) -> List[Dict]:
        # Feed items are virtualized: while the feed scrolls/loads, an element can vanish
        # mid-walk (COMError). Let the layout settle and walk again.
        for attempt in range(4):
            try:
                return self._snapshot_once(win)
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(0.4)

    def _snapshot_once(self, win) -> List[Dict]:
        stack = self._require(win, "chat_stack")
        S = stack.BoundingRectangle
        items = []
        for c, _ in auto.WalkControl(stack, maxDepth=4):
            cls = c.ClassName or ""
            r = c.BoundingRectangle
            if r.width() == 0:
                continue
            if cls.startswith(self.cls["message_text"]):
                text = self._value(c)
                if text:
                    items.append((r.top, self._direction(S, r.left, r.right), "text", text))
            elif cls.startswith(self.cls["feed_item"]) and r.height() > 60:
                kids = c.GetChildren()
                if not kids or any((k.ClassName or "").startswith(self.cls["message_text"]) for k in kids):
                    continue
                left = min(k.BoundingRectangle.left for k in kids)
                right = max(k.BoundingRectangle.right for k in kids)
                items.append((r.top, self._direction(S, left, right), "media", ""))
        items.sort(key=lambda x: x[0])
        return [{"direction": d, "kind": k, "text": t} for _, d, k, t in items]

    @staticmethod
    def _direction(S, left: int, right: int) -> str:
        return "in" if (left - S.left) < (S.right - right) else "out"

    def send_message(self, text: str) -> bool:
        return self._call(self._send_message, text)

    def _send_message(self, text: str) -> bool:
        if not text.strip():
            raise ValueError("Empty message")
        win, bg = self._window()
        composer = self._require(win, "composer")
        bg.click_rect(composer.BoundingRectangle)
        if self._value(composer):
            bg.clear_focused_field()
        bg.type_text(text)
        time.sleep(0.4)
        typed = self._value(composer)
        if typed.strip() != text.replace("\r\n", "\n").strip():
            bg.clear_focused_field()
            raise RuntimeError(f"Composer content mismatch after typing (got {typed!r}); nothing was sent.")
        bg.click_rect(self._require(win, "send_button").BoundingRectangle)
        time.sleep(self.delay)
        return self._value(self._require(win, "composer")) == ""

    def send_attachment(self, local_path: str, caption: Optional[str] = None) -> bool:
        return self._call(self._send_attachment, local_path, caption)

    def _send_attachment(self, local_path: str, caption: Optional[str]) -> bool:
        path = os.path.abspath(local_path)
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        win, bg = self._window()
        composer = self._require(win, "composer")
        before = self._feed_signature(win)
        saved_clip = clipboard_get_text()
        clipboard_set_files([path])  # file-drop list, like Explorer's Copy
        bg.click_rect(composer.BoundingRectangle)
        bg.combo([VK_CONTROL], ord("V"))
        if saved_clip is not None:
            clipboard_set_text(saved_clip)
        # Images/videos: Viber opens a preview popup with its own caption field and send button.
        # Documents (txt/docx/xlsx/pdf...): Viber sends them right away, no preview.
        cap = send = None
        sent_directly = False
        deadline = time.time() + 10
        while time.time() < deadline and not (cap and send):
            time.sleep(0.5)
            popup = self._preview_popup(win)
            if popup:
                cap = self._find(popup, "preview_caption")
                send = self._find(popup, "preview_send")
            elif self._feed_signature(win) != before:
                time.sleep(0.5)
                if not self._preview_popup(win):
                    sent_directly = True
                    break
        if sent_directly:
            if caption:  # documents have no caption field — send it as a follow-up message
                self._send_message(caption)
            return True
        if not (cap and send):
            composer = self._find(win, "composer")
            if composer and self._value(composer):  # a failed paste may leave a stray char
                bg.click_rect(composer.BoundingRectangle)
                bg.clear_focused_field()
            raise RuntimeError("File preview did not appear after paste — nothing was sent. "
                               "Check screenshot('window'); recalibrate preview_* classes via dump_ui().")
        if caption:
            bg.click_rect(cap.BoundingRectangle)
            bg.type_text(caption)
            time.sleep(0.3)
        bg.click_rect(send.BoundingRectangle)
        deadline = time.time() + 15
        while time.time() < deadline:
            time.sleep(0.5)
            p = self._preview_popup(win)
            if not p or not self._find(p, "preview_caption"):
                return True
        raise RuntimeError("Preview is still open after pressing send — check screenshot('window').")

    def _feed_signature(self, win):
        """Positions/kinds of loaded feed items — changes when a new message lands."""
        stack = self._find(win, "chat_stack")
        if not stack:
            return None
        sig = []
        for c, _ in auto.WalkControl(stack, maxDepth=4):
            cls = c.ClassName or ""
            if cls.startswith(self.cls["feed_item"]) or cls.startswith(self.cls["message_text"]):
                r = c.BoundingRectangle
                sig.append((cls[:12], r.top, r.bottom))
        return tuple(sig)

    def _preview_popup(self, win):
        for c in win.GetChildren():
            if (c.ClassName or "").startswith(self.cls["popup"]) and c.BoundingRectangle.width() > 0:
                return c
        return None

    def pull_latest_media(self, count: int = 5, dest_dir: Optional[str] = None) -> List[Dict]:
        dest_dir = dest_dir or self.pull_dest
        if not os.path.isdir(self.downloads):
            return []
        files = [os.path.join(self.downloads, f) for f in os.listdir(self.downloads)]
        files = sorted((f for f in files if os.path.isfile(f)), key=os.path.getmtime, reverse=True)[:count]
        os.makedirs(dest_dir, exist_ok=True)
        out = []
        for f in files:
            dst = os.path.join(dest_dir, os.path.basename(f))
            shutil.copy2(f, dst)
            out.append({"path": os.path.abspath(dst), "size": os.path.getsize(f),
                        "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(f)))})
        return out
