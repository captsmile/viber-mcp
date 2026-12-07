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
import re
import shutil
import subprocess
import threading
import time
from typing import Dict, List, Optional, Tuple

import uiautomation as auto

from .ocr import Ocr, similarity
from .winbg import (VK_CONTROL, VK_ESCAPE, BackgroundWindow, clipboard_get_text, clipboard_set_files,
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
    "feed_scrollbar": "ScrollBar_",      # chat feed scrollbar (RangeValue 0..100)
    "scroll_to_bottom": "ScrollToBottomItem_",  # "jump to newest" button over the feed
    "feed_button": "RoundIconButton_",   # round buttons in the feed: forward (media) / call-back
    "forward_max_size": 27,              # forward button is 26px; call-back icon is 28px
    "profile_button": "ProfileButton_",  # top-left avatar; replaced by a back arrow in search mode
}

def _norm(s: str) -> str:
    from .ocr import normalize
    return normalize(s)


class AmbiguousChat(Exception):
    """The query matches several different chats."""
    def __init__(self, titles):
        super().__init__(titles)
        self.titles = titles


# Colors of message bubbles in the light theme (used to locate attachment bubbles in pixels,
# because Viber doesn't expose them in the UI tree).
def _is_out_bubble(p) -> bool:   # purple
    return p[2] > 200 and p[0] < 170 and p[1] < 150


def _is_in_bubble(p) -> bool:    # white
    return p[0] >= 250 and p[1] >= 250 and p[2] >= 250


class ViberDesktop:
    def __init__(self, cfg: dict):
        d = cfg.get("desktop", {})
        self.title = d.get("window_title", "Rakuten Viber")
        self.exe = os.path.expandvars(d.get("exe", r"%LOCALAPPDATA%\Viber\Viber.exe"))
        self.downloads = os.path.expanduser(os.path.expandvars(
            d.get("downloads_dir", r"~\Documents\ViberDownloads")))
        # Documents (pdf/docx/xlsx/rar...) are saved by Viber to the user's Downloads folder.
        self.documents = os.path.expanduser(os.path.expandvars(
            d.get("documents_dir", r"~\Downloads")))
        pull = cfg.get("paths", {}).get("pull_dest", "./pulled")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.pull_dest = os.path.normpath(pull if os.path.isabs(pull) else os.path.join(root, pull))
        self.cls = {**DEFAULT_CLASSES, **d.get("classes", {})}
        self.delay = float(d.get("ui_delay", 1.0))
        self.restore_focus = bool(d.get("restore_focus", True))
        self.read_timeout = float(d.get("read_timeout", 30))
        self.history_ttl = float(d.get("history_ttl", 600))
        self._hist: Dict = {}
        self._last_snap: List[Dict] = []
        self.title_min_score = float(d.get("title_min_score", 0.8))
        self._ocr: Optional[Ocr] = None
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
        """Empty the search box and leave search mode (back to the normal chat list)."""
        search = self._require(win, "search_input")
        if self._value(search):
            bg.click_rect(search.BoundingRectangle)
            bg.clear_focused_field()
            time.sleep(self.delay * 0.5)
        # In search mode the profile button (top-left) is replaced by a back arrow.
        for _ in range(2):
            if self._find(win, "profile_button", max_depth=4) is not None:
                return
            bg.click_rect(self._require(win, "search_input").BoundingRectangle)
            time.sleep(0.2)
            bg.key(VK_ESCAPE)
            time.sleep(0.6)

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

    # ---- chat identity (OCR) ---------------------------------------------------
    @property
    def ocr(self) -> Ocr:
        if self._ocr is None:
            self._ocr = Ocr()
        return self._ocr

    def _can_verify(self, name: str) -> Optional[str]:
        """None if OCR can read `name`; otherwise the reason it can't."""
        if not self.ocr.available:
            return f"OCR is not available: {self.ocr.error}"
        if not _norm(name):
            return "The chat name has no letters or digits to check."
        return None

    def _header_lines(self, win, bg) -> List[List[tuple]]:
        split = self._require(win, "split_view").BoundingRectangle
        right = bg.rect()[2]
        img = bg.capture_region(split.left + 60, split.top + 45, right - 200, split.top + 112)
        return self.ocr.read(*img[:3], origin=img[3], first_hit=True)

    def chat_title(self) -> str:
        return self._call(lambda: self._chat_title(*self._window()))

    def _chat_title(self, win, bg) -> str:
        """Title of the open chat as read by OCR (first line of the header)."""
        best = ""
        for lines in self._header_lines(win, bg):
            if lines:
                t = min(lines, key=lambda l: l[1][1])[0]
                if len(_norm(t)) > len(_norm(best)):
                    best = t
        return best

    def _title_score(self, win, bg, name: str) -> Tuple[float, str]:
        best, text = 0.0, ""
        for lines in self._header_lines(win, bg):
            if not lines:
                continue
            first = min(lines, key=lambda l: l[1][1])[0]
            sc = similarity(name, first)
            if sc >= best:
                best, text = sc, first
        return best, text

    def _wait_title(self, win, bg, name: str, timeout: float) -> Tuple[float, str]:
        """Poll the header until its title matches `name` (the header updates a bit later
        than the click, and OCR is occasionally flaky) or the timeout runs out."""
        end = time.time() + timeout
        time.sleep(0.5)
        while True:
            sc, title = self._title_score(win, bg, name)
            if sc >= self.title_min_score or time.time() > end:
                return sc, title
            time.sleep(0.4)

    def _ensure_chat(self, win, bg, chat: str) -> str:
        """Make sure the open chat is `chat` (opening it if needed); returns the OCR title."""
        if not chat or not chat.strip():
            raise ValueError("Name the target chat (as shown in Viber) — nothing is sent without it.")
        why = self._can_verify(chat)
        if why:
            raise RuntimeError("Can't confirm the target chat, nothing was sent. " + why)
        res = self._open_chat(chat)
        if res["result"] not in ("opened", "already_open"):
            extra = (f"; matching chats: {res['candidates']} — use the full name"
                     if res.get("candidates") else "")
            raise RuntimeError(f"Couldn't open chat {chat!r} ({res['result']}, open chat: "
                               f"{res.get('title')!r}{extra}) — nothing was sent.")
        return res["title"]

    # ---- open chat ---------------------------------------------------------------
    SECTION_TITLES = ("conversations", "contacts", "recentchats", "recentsearches", "messages",
                      "localbusinesses", "chats", "communities", "channels", "bots", "groups")

    def open_chat(self, query: str) -> Dict:
        return self._call(self._open_chat, query)

    def _open_chat(self, query: str) -> Dict:
        """Open the chat whose title matches `query`.

        Search results and the chat header aren't in the UI tree, so both are read with OCR:
        the result row whose text matches the query is clicked, then the header title is
        checked. Returns {result, title}: result = opened | already_open | not_found |
        wrong_chat (something else opened — see title) | ambiguous (several chats match —
        see candidates, nothing clicked) | not_typed | unverified (the name can't be checked:
        the first result was opened without checking).
        """
        self._hist = {}
        win, bg = self._window()
        why = self._can_verify(query)
        if not why:
            # only an exact title counts here: "Оля" must not pass for "Оля Александрова" just
            # because that chat happens to be open — partial names go through the search,
            # which refuses when they match several chats
            title = self._chat_title(win, bg)
            if _norm(title) == _norm(query):
                return {"result": "already_open", "title": title}
        if not self._type_search(win, bg, query):
            self._clear_search(win, bg)
            return {"result": "not_typed", "title": self._chat_title(win, bg) if not why else ""}
        try:
            if why:
                return {"result": "unverified" if self._click_first_result(win, bg) else "not_found",
                        "title": "", "warning": why}
            tried = set()
            for _ in range(3):
                try:
                    row = self._find_result_row(win, bg, query, tried)
                except AmbiguousChat as e:
                    return {"result": "ambiguous", "title": self._chat_title(win, bg),
                            "candidates": e.titles}
                if row is None:
                    return {"result": "not_found" if not tried else "wrong_chat",
                            "title": self._chat_title(win, bg)}
                tried.add(row)
                split = self._require(win, "split_view").BoundingRectangle
                bg.click((bg.rect()[0] + split.left) // 2, row)
                sc, title = self._wait_title(win, bg, query, 4.0)
                if sc >= self.title_min_score:
                    return {"result": "opened", "title": title}
                # wrong row (e.g. a message preview matched) — search again and try the next one
                if not self._type_search(win, bg, query):
                    break
            return {"result": "wrong_chat", "title": self._chat_title(win, bg)}
        finally:
            self._clear_search(win, bg)  # restore the normal chat list

    def _type_search(self, win, bg, query: str) -> bool:
        for _ in range(3):
            search = self._require(win, "search_input")
            bg.click_rect(search.BoundingRectangle)
            time.sleep(0.2)
            bg.clear_focused_field()
            bg.type_text(query)
            time.sleep(0.4)  # results are awaited separately (_stable_region)
            if self._value(self._require(win, "search_input")).strip() == query.strip():
                return True
            time.sleep(0.5)
        return False

    def _find_result_row(self, win, bg, query: str, skip: set) -> Optional[int]:
        """Screen y of the search-result row whose title best matches `query` (OCR)."""
        split = self._require(win, "split_view").BoundingRectangle
        search = self._require(win, "search_input").BoundingRectangle
        L, _, _, B = bg.rect()
        img = self._stable_region(bg, (L, search.bottom + 8, split.left, B))
        lines = [ln for per in self.ocr.read(*img[:3], origin=img[3]) for ln in per]
        # rows under the "Messages" section are message previews, not chats
        msg_y = min((b[1] for t, b in lines if _norm(t) == "messages"), default=10 ** 9)
        cands = []
        for text, (l, t, r, b) in lines:
            if _norm(text) in self.SECTION_TITLES or t > msg_y:
                continue
            sc = similarity(query, text)
            if sc >= self.title_min_score:
                cands.append((sc, -t, (t + b) // 2, text))
        exact = [c for c in cands if _norm(c[3]) == _norm(query)]
        if not exact:
            full = {_norm(c[3]): c[3] for c in cands if c[0] >= 0.999}
            if len(full) > 1:  # "Оля" matches several chats — don't guess
                raise AmbiguousChat(sorted(full.values()))
        for sc, _, y, _t in sorted(exact or cands, reverse=True):
            if all(abs(y - s) > 20 for s in skip):
                return y
        return None

    @staticmethod
    def _stable_region(bg, box, settle: float = 0.6, timeout: float = 5.0):
        """Capture `box` once it has stopped changing for `settle` seconds (search results
        render with a delay; reading too early sees the previous panel)."""
        end = time.time() + timeout
        img = bg.capture_region(*box)
        since = time.time()
        while time.time() < end:
            time.sleep(0.2)
            nxt = bg.capture_region(*box)
            if nxt[0] != img[0]:
                img, since = nxt, time.time()
            elif time.time() - since >= settle:
                break
        return img

    def _click_first_result(self, win, bg) -> bool:
        """Fallback without OCR: click the row under the first section header."""
        split = self._require(win, "split_view").BoundingRectangle
        headers = sorted(
            (c.BoundingRectangle for c, _ in auto.WalkControl(win, maxDepth=3)
             if (c.ClassName or "").startswith(self.cls["section_header"])
             and 0 < c.BoundingRectangle.width() and c.BoundingRectangle.right <= split.left),
            key=lambda r: r.top)
        if not headers:
            return False
        h = headers[0]
        bg.click((bg.rect()[0] + split.left) // 2, (h.top + h.bottom) // 2 + int(self.cls["first_row_offset"]))
        time.sleep(self.delay)
        return True

    def read_messages(self, limit: int = 20, older: int = 0,
                      timeout_s: Optional[float] = None) -> List[Dict]:
        return self._call(self._read_messages, limit, older, timeout_s)

    def _read_messages(self, limit: int, older: int = 0,
                       timeout_s: Optional[float] = None) -> List[Dict]:
        """`limit` messages ending `older` messages before the newest one (older=0 -> latest).

        History is lazy-loaded by Viber, so the feed is scrolled up with background wheel
        messages. Everything read is cached (per chat, `history_ttl` seconds) and the feed is
        left where it stopped, so a follow-up call with a larger `older` continues from there
        instead of starting at the bottom again. older=0 always returns to the newest message.
        When fewer than requested could be loaded (time limit / start of chat) a trailing
        {"kind": "notice", "loaded": N, "reached_start": bool} item is appended.
        """
        win, bg = self._window()
        older = max(0, int(older))
        limit = max(0, int(limit or 0))
        need = limit + older if limit else 0
        timeout = min(max(float(timeout_s or self.read_timeout), 5.0), 180.0)
        deadline = time.time() + timeout
        S = self._require(win, "chat_stack").BoundingRectangle
        x, y = (S.left + S.right) // 2, (S.top + S.bottom) // 2

        snap = self._snapshot(win)
        if older == 0 and limit and len(snap) >= limit and self._scroll_pos(win) >= 99.5:
            return snap[-limit:]  # fast path: everything asked for is on screen

        h = self._hist
        fresh = time.time() - h.get("t", 0) < self.history_ttl
        if older == 0 or not fresh:
            snap = self._scroll_to_bottom(win, bg, x, y, snap, deadline)
        acc = None
        if fresh and h.get("acc"):
            acc = self._merge_older(snap, h["acc"])  # still the same chat & history?
            if acc is None:
                # The view drifted away from the cached range (e.g. Viber inserted a freshly
                # loaded batch above). Search back down for it before giving up the cache.
                acc = self._realign(win, bg, x, y, h["acc"], 40, deadline)
            if acc is None:
                snap = self._scroll_to_bottom(win, bg, x, y, None, deadline)
                acc = self._merge_older(snap, h["acc"])  # same chat -> catch up from bottom
        if acc is None:  # nothing usable cached: start over from the bottom
            acc = snap
            h = self._hist = {"acc": acc, "reached_start": False}

        reached_start = bool(h.get("reached_start"))
        timed_out = lost = False
        if not need or len(acc) < need:
            # Feed may be at the bottom (fresh) or where the last call stopped (resumed);
            # either way the view overlaps acc, so wheel up and keep merging.
            step, stalls = 3, 0
            while (not need or len(acc) < need) and not reached_start:
                if time.time() > deadline:
                    timed_out = True
                    break
                bg.wheel(x, y, step)
                time.sleep(0.25)
                cur = self._snapshot(win)
                merged = self._merge_older(cur, acc)
                if merged is None:  # jumped past the overlap -> step back until it reappears
                    merged = self._realign(win, bg, x, y, acc, 40, deadline + 10)
                    cur = self._last_snap
                if merged is None:
                    lost = True
                    break
                added = len(merged) - len(acc)
                if added == 0 and cur and cur[0] != acc[0]:
                    step = 10  # still inside already-read history: catch up quickly
                elif added == 0:
                    stalls += 1  # top of history, or Viber still loading older messages
                    if stalls >= 4 and self._scroll_pos(win) <= 0.5:
                        reached_start = True
                    elif stalls >= 8:
                        reached_start = self._scroll_pos(win) <= 0.5
                        break
                    time.sleep(0.4 * min(stalls, 3))
                    step = 3
                else:
                    stalls = 0
                    step = min(step + 1, 6) if len(cur) - added >= 3 else max(2, step - 1)
                acc = merged
        self._hist = {"acc": acc, "t": time.time(), "reached_start": reached_start}

        end = max(0, len(acc) - older)
        out = acc[max(0, end - limit):end] if limit else acc[:end]
        if (need and len(acc) < need) or (not limit) or lost:
            reason = ("lost track of the scroll position" if lost else
                      "start of the chat reached" if reached_start else
                      "time limit reached" if timed_out else "")
            out.append({"direction": "", "kind": "notice", "loaded": len(acc),
                        "reached_start": reached_start,
                        "text": f"{reason + ': ' if reason else ''}{len(acc)} messages loaded"
                                + ("" if reached_start or not need else
                                   f" of {need} requested; call again to continue")})
        return out

    def _realign(self, win, bg, x: int, y: int, acc: List[Dict], max_ticks: int,
                 deadline: float) -> Optional[List[Dict]]:
        """Wheel down in small steps until the view overlaps `acc` again (merged list) or give up."""
        self._last_snap = []
        moved = 0
        while moved < max_ticks and time.time() < deadline:
            n = 1 if moved < 4 else 2
            bg.wheel(x, y, -n)
            moved += n
            time.sleep(0.3)
            self._last_snap = self._snapshot(win)
            merged = self._merge_older(self._last_snap, acc)
            if merged is not None:
                return merged
        return None

    def _scroll_pos(self, win) -> float:
        """Feed scrollbar position, 0 (top of loaded history) .. 100 (newest). 100 if unknown."""
        stack = self._find(win, "chat_stack")
        if stack:
            for c, _ in auto.WalkControl(stack, maxDepth=4):
                if (c.ClassName or "").startswith(self.cls["feed_scrollbar"]):
                    try:
                        return float(c.GetRangeValuePattern().Value)
                    except Exception:
                        break
        return 100.0

    def _scroll_to_bottom(self, win, bg, x: int, y: int, snap: Optional[List[Dict]] = None,
                          deadline: float = 0) -> List[Dict]:
        """Wheel down until the scrollbar is at the bottom and the feed stops changing."""
        snap = snap if snap is not None else self._snapshot(win)
        end = max(deadline, time.time() + 5) if deadline else time.time() + 10
        if self._scroll_pos(win) < 99.5:
            btn = self._find(win, "scroll_to_bottom")  # Viber's "jump to newest" button
            if btn is not None:
                bg.click_rect(btn.BoundingRectangle)
                time.sleep(0.6)
                snap = self._snapshot(win)
        while time.time() < end:
            if self._scroll_pos(win) >= 99.5:
                time.sleep(0.2)
                nxt = self._snapshot(win)
                if nxt == snap:
                    return nxt
                snap = nxt
                continue
            bg.wheel(x, y, -30)
            time.sleep(0.3)
            snap = self._snapshot(win)
        return snap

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
        return [it for it, _ in self._snapshot_rects(win)]

    def _snapshot_rects(self, win):
        """[(item, rect)] top->bottom; rect = text box / forward button / call icon."""
        stack = self._require(win, "chat_stack")
        S = stack.BoundingRectangle
        texts, forwards, calls = self._feed_controls(stack)
        items = [(r, self._direction(S, r.left, r.right), "text", t) for r, t in texts]
        # Media bubbles aren't in the tree; their forward button is. Direction from which half
        # of the feed the button sits in (stable even when the bubble is cut off by the edge,
        # which matters for merging snapshots while scrolling).
        for f in forwards:
            if not self._owned_by_text(f, texts):
                side = "out" if (f.left + f.right) > (S.left + S.right) else "in"
                items.append((f, side, "media", ""))
        items += [(r, "", "call", "") for r in calls]
        items.sort(key=lambda x: x[0].top)
        return [({"direction": d, "kind": k, "text": t}, r) for r, d, k, t in items]

    def _feed_controls(self, stack):
        """(texts [(rect, text)], forward buttons [rect], call-back icons [rect]) in the feed."""
        texts, forwards, calls = [], [], []
        fmax = int(self.cls["forward_max_size"])
        for c, _ in auto.WalkControl(stack, maxDepth=4):
            cls = c.ClassName or ""
            r = c.BoundingRectangle
            if r.width() == 0:
                continue
            if cls.startswith(self.cls["message_text"]):
                text = self._value(c)
                if text:
                    texts.append((r, text))
            elif cls.startswith(self.cls["feed_button"]):
                (forwards if r.width() <= fmax else calls).append(r)
        return texts, forwards, calls

    @staticmethod
    def _owned_by_text(f, texts) -> bool:
        """A forward button next to a text bubble (e.g. a link preview) belongs to that text."""
        cy = (f.top + f.bottom) // 2
        for r, _ in texts:
            if r.top - 20 <= cy <= r.bottom + 45 and (-10 <= f.left - r.right <= 200
                                                      or -10 <= r.left - f.right <= 200):
                return True
        return False

    @staticmethod
    def _media_bubble(px, S, f) -> Dict:
        """Locate the bubble a forward button belongs to, from pixels.
        Returns {direction} and, for solid (file) bubbles, {left, top, color}."""
        cy = (f.top + f.bottom) // 2
        run = 0
        for x in range(f.right, S.right):  # outgoing: purple bubble to the right
            run = run + 1 if _is_out_bubble(px(x, cy)) else 0
            if run >= 40:
                left = x - 39
                return {"direction": "out", "left": left, "color": "out",
                        "top": ViberDesktop._bubble_top(px, left + 14, cy, _is_out_bubble)}
        run = 0
        for x in range(S.left, f.left):  # incoming: white bubble at the left edge
            run = run + 1 if _is_in_bubble(px(x, cy)) else 0
            if run >= 12:
                left = x - 11
                return {"direction": "in", "left": left, "color": "in",
                        "top": ViberDesktop._bubble_top(px, left + 14, cy, _is_in_bubble)}
        # image/video bubbles: no solid color — decide by which half the button is in
        return {"direction": "out" if (f.left + f.right) > (S.left + S.right) else "in"}

    @staticmethod
    def _bubble_top(px, x: int, y: int, is_bubble) -> int:
        while y > 0 and is_bubble(px(x, y - 1)):
            y -= 1
        return y

    @staticmethod
    def _direction(S, left: int, right: int) -> str:
        return "in" if (left - S.left) < (S.right - right) else "out"

    def send_message(self, chat: str, text: str) -> bool:
        return self._call(self._send_message, text, chat)

    def _send_message(self, text: str, chat: Optional[str] = None) -> bool:
        if not text.strip():
            raise ValueError("Empty message")
        win, bg = self._window()
        if chat is not None:
            self._ensure_chat(win, bg, chat)
        self._hist = {}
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

    def send_attachment(self, chat: str, local_path: str, caption: Optional[str] = None) -> bool:
        return self._call(self._send_attachment, local_path, caption, chat)

    def _send_attachment(self, local_path: str, caption: Optional[str], chat: Optional[str] = None) -> bool:
        path = os.path.abspath(local_path)
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        win, bg = self._window()
        if chat is not None:
            self._ensure_chat(win, bg, chat)
        self._hist = {}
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
            if cls.startswith((self.cls["feed_item"], self.cls["message_text"], self.cls["feed_button"])):
                r = c.BoundingRectangle
                sig.append((cls[:12], r.top, r.bottom))
        return tuple(sig)

    def _preview_popup(self, win):
        for c in win.GetChildren():
            if (c.ClassName or "").startswith(self.cls["popup"]) and c.BoundingRectangle.width() > 0:
                return c
        return None

    # ---- attachments --------------------------------------------------------
    def download_attachment(self, index: int = 0, timeout_s: float = 60) -> Dict:
        return self._call(self._download_attachment, index, timeout_s)

    def _download_attachment(self, index: int, timeout_s: float) -> Dict:
        """Download the `index`-th attachment of the open chat, counted from the newest
        (0 = latest) — the same order as kind='media' items of read_messages.

        Returns {status, path?, size?, image(bytes: PNG of the bubble), ...}:
        downloaded | already_downloaded | not_available | timeout.
        Already-downloaded files are NOT clicked (that would open them in another app).
        """
        index = max(0, int(index))
        win, bg = self._window()
        deadline = time.time() + max(20.0, float(timeout_s or 60)) + 30
        # 1) make sure the attachment is in the (cached) history, loading older pages if needed
        fresh = time.time() - self._hist.get("t", 0) < self.history_ttl
        if not (fresh and self._hist.get("acc")):
            self._read_messages(20, 0, 30)
        while True:
            acc = self._hist["acc"]
            media = [i for i, m in enumerate(acc) if m["kind"] == "media"]
            if len(media) > index or self._hist.get("reached_start") or time.time() > deadline:
                break
            n = len(acc)
            self._read_messages(20, n, 30)
            if len(self._hist["acc"]) == n:
                break
        if len(media) <= index:
            raise RuntimeError(f"Found only {len(media)} attachment(s) in this chat"
                               + ("" if self._hist.get("reached_start") else " so far (time limit)") + ".")
        target = media[len(media) - 1 - index]
        # 2) scroll it on screen and find its bubble
        f = self._bring_into_view(win, bg, acc, target, deadline)
        S = self._require(win, "chat_stack").BoundingRectangle
        # Viber scrolls smoothly: wait until the bubble stops moving, so the pixels we probe
        # and the point we click match the final layout.
        for _ in range(8):
            time.sleep(0.4)
            f2 = self._bring_into_view(win, bg, acc, target, deadline)
            if (f2.top, f2.left) == (f.top, f.left):
                break
            f = f2
        px = bg.capture_pixels()
        b = self._media_bubble(px, S, f)
        time.sleep(0.3)
        if self._bring_into_view(win, bg, acc, target, deadline).top != f.top:
            raise RuntimeError("The chat kept moving while locating the attachment — try again.")
        if "left" not in b:
            raise RuntimeError("That attachment is a photo/video, not a file. Viber saves viewed "
                               "media to ViberDownloads by itself — use pull_latest_media.")
        left, top = b["left"], b["top"]
        crop = ((left - 6, top - 6, S.right - 4, f.bottom + 30) if b["direction"] == "out"
                else (S.left + 4, top - 6, f.right + 6, f.bottom + 30))
        image = bg.capture_png(crop)
        state = self._file_icon_state(px, left, top)
        if state == "downloaded":
            return {"status": "already_downloaded", "image": image,
                    "hint": "Read the file name from the image; recent candidates are listed.",
                    "recent": self._recent_files(5)}
        if state != "arrow":
            raise RuntimeError("That attachment doesn't look like a file bubble with a download icon "
                               "(probably a photo/video — Viber saves those itself, see pull_latest_media). "
                               "Nothing was clicked; check screenshot('chat').")
        # 3) click the download arrow and wait for the file
        before = self._download_dir_state()
        bg.click(left + 31, top + 29)
        deadline = time.time() + max(5.0, float(timeout_s or 60))
        while time.time() < deadline:
            time.sleep(0.5)
            popup = self._preview_popup(win)
            if popup is not None:  # "File not available" (expired on Viber's servers) or similar
                self._close_popup(win, bg, popup)
                return {"status": "not_available", "image": image,
                        "hint": "Viber showed a dialog instead of downloading — usually 'File not "
                                "available': the file expired on Viber's servers; ask the sender to resend."}
            new = self._new_downloads(before)
            if new:
                path = self._wait_stable(new, deadline)
                return {"status": "downloaded", "path": path, "size": os.path.getsize(path), "image": image}
        return {"status": "timeout", "image": image,
                "hint": "No new file appeared yet (big file or slow network) — check pull_latest_media later."}

    def _bring_into_view(self, win, bg, acc: List[Dict], target: int, deadline: float):
        """Scroll until acc[target] is comfortably on screen; return its rect (forward button)."""
        S = self._require(win, "chat_stack").BoundingRectangle
        x, y = (S.left + S.right) // 2, (S.top + S.bottom) // 2
        while time.time() < deadline:
            snap = self._snapshot_rects(win)
            o = self._align([it for it, _ in snap], acc)
            if o is None:
                bg.wheel(x, y, -1)
            else:
                j = target - o
                if 0 <= j < len(snap):
                    r = snap[j][1]
                    if S.top + 110 <= r.top and r.bottom <= S.bottom - 130:
                        return r
                    bg.wheel(x, y, 1 if r.top < S.top + 110 else -1)
                else:
                    bg.wheel(x, y, 3 if j < 0 else -3)
            time.sleep(0.35)
        raise RuntimeError("Couldn't scroll the attachment into view in time.")

    @staticmethod
    def _align(items: List[Dict], acc: List[Dict]) -> Optional[int]:
        """Offset o such that the on-screen items equal acc[o:...] (edge items may be partial)."""
        for a in range(3):
            for b in range(3):
                sub = items[a:len(items) - b]
                n = len(sub)
                if n < 2:
                    continue
                for o in range(len(acc) - n + 1):
                    if acc[o:o + n] == sub:
                        return o - a
        return None

    def _file_icon_state(self, px, left: int, top: int) -> str:
        """'arrow' = not downloaded yet, 'downloaded' = file-type icon, else 'unknown'.
        The download arrow is a single tall vertical stroke in the middle of the icon box;
        file-type icons are a document outline (tall strokes at both sides)."""
        base = px(left + 8, top + 22)
        tall = []
        for i, cx in enumerate(range(left + 17, left + 48)):
            best = cur = 0
            for cy in range(top + 10, top + 48):
                p = px(cx, cy)
                cur = cur + 1 if sum(abs(a - b) for a, b in zip(p, base)) > 120 else 0
                best = max(best, cur)
            if best >= 8:
                tall.append(i)
        if 1 <= len(tall) <= 2 and all(9 <= i <= 19 for i in tall):
            return "arrow"
        if any(i <= 4 for i in tall) and any(i >= 24 for i in tall):
            return "downloaded"  # a document outline: tall strokes at both sides of the icon
        return "unknown"

    def _close_popup(self, win, bg, popup) -> None:
        buttons = [c.BoundingRectangle for c, _ in auto.WalkControl(popup, maxDepth=8)
                   if c.ControlTypeName == "ButtonControl" and c.BoundingRectangle.width() > 0]
        if buttons:
            bg.click_rect(max(buttons, key=lambda r: r.width()))  # the OK button
        else:
            bg.key(VK_ESCAPE)
        time.sleep(0.6)
        if self._preview_popup(win) is not None:
            bg.key(VK_ESCAPE)
            time.sleep(0.4)

    def _download_dirs(self):
        return [(self.downloads, True), (self.documents, False)]  # (dir, recursive)

    def _download_dir_state(self) -> Dict[str, tuple]:
        state = {}
        for d, recursive in self._download_dirs():
            if not os.path.isdir(d):
                continue
            walker = os.walk(d) if recursive else [(d, None, os.listdir(d))]
            for root, _, names in walker:
                for n in names:
                    p = os.path.join(root, n)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    if os.path.isfile(p):
                        state[p] = (st.st_size, st.st_mtime)
        return state

    def _new_downloads(self, before: Dict[str, tuple]) -> List[str]:
        partial = (".tmp", ".part", ".crdownload", ".download")
        now = self._download_dir_state()
        return [p for p, st in now.items() if before.get(p) != st and not p.lower().endswith(partial)]

    @staticmethod
    def _wait_stable(paths: List[str], deadline: float) -> str:
        path = max(paths, key=lambda p: os.path.getmtime(p))
        size = -1
        while time.time() < deadline + 10:
            cur = os.path.getsize(path)
            if cur == size and cur > 0:
                break
            size = cur
            time.sleep(0.7)
        return path

    def _recent_files(self, count: int) -> List[Dict]:
        st = self._download_dir_state()
        files = sorted(st, key=lambda p: st[p][1], reverse=True)[:count]
        return [{"path": p, "size": st[p][0],
                 "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st[p][1]))} for p in files]

    def pull_latest_media(self, count: int = 5, dest_dir: Optional[str] = None,
                          include_documents: bool = False) -> List[Dict]:
        """Copy the newest files Viber saved: media from ViberDownloads (top level) and, with
        include_documents, also the user's Downloads folder (where Viber puts documents —
        note that other apps' downloads live there too)."""
        dest_dir = dest_dir or self.pull_dest
        dirs = [self.downloads] + ([self.documents] if include_documents else [])
        files = []
        for d in dirs:
            if os.path.isdir(d):
                files += [os.path.join(d, f) for f in os.listdir(d)]
        files = sorted((f for f in files if os.path.isfile(f)), key=os.path.getmtime, reverse=True)[:count]
        os.makedirs(dest_dir, exist_ok=True)
        out = []
        for f in files:
            dst = os.path.join(dest_dir, os.path.basename(f))
            shutil.copy2(f, dst)
            out.append({"path": os.path.abspath(dst), "source": f, "size": os.path.getsize(f),
                        "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(f)))})
        return out
