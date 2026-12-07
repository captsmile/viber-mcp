"""Background (focus-free) interaction with a window on Windows.

- clicks / text / keys are delivered as window messages (PostMessage) straight to the
  target HWND, so the window is NOT activated and the user's foreground app keeps focus;
- key combos (Ctrl+V, Ctrl+A, Shift+Enter) temporarily fake the modifier state in the
  target thread's keyboard state (AttachThreadInput + SetKeyboardState), because apps
  (Qt included) read modifiers via GetKeyState, which posted messages don't update;
- screenshots use PrintWindow(PW_RENDERFULLCONTENT), so they work when the window is
  covered by other windows or on another monitor (not when minimized).
"""
import ctypes
import struct
import time
import zlib
from ctypes import wintypes as wt
from typing import List, Optional, Tuple

u32 = ctypes.WinDLL("user32", use_last_error=True)
g32 = ctypes.WinDLL("gdi32")
k32 = ctypes.WinDLL("kernel32")

for _f, _a, _r in (
    (u32.PostMessageW, [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM], wt.BOOL),
    (u32.ScreenToClient, [wt.HWND, ctypes.POINTER(wt.POINT)], wt.BOOL),
    (u32.MapVirtualKeyW, [wt.UINT, wt.UINT], wt.UINT),
    (u32.GetWindowThreadProcessId, [wt.HWND, ctypes.c_void_p], wt.DWORD),
    (u32.AttachThreadInput, [wt.DWORD, wt.DWORD, wt.BOOL], wt.BOOL),
    (u32.GetKeyboardState, [ctypes.c_void_p], wt.BOOL),
    (u32.SetKeyboardState, [ctypes.c_void_p], wt.BOOL),
    (u32.GetWindowRect, [wt.HWND, ctypes.POINTER(wt.RECT)], wt.BOOL),
    (u32.IsIconic, [wt.HWND], wt.BOOL),
    (u32.ShowWindow, [wt.HWND, ctypes.c_int], wt.BOOL),
    (u32.GetDC, [wt.HWND], wt.HDC),
    (u32.ReleaseDC, [wt.HWND, wt.HDC], ctypes.c_int),
    (u32.PrintWindow, [wt.HWND, wt.HDC, wt.UINT], wt.BOOL),
    (u32.OpenClipboard, [wt.HWND], wt.BOOL),
    (u32.SetClipboardData, [wt.UINT, wt.HANDLE], wt.HANDLE),
    (g32.CreateCompatibleDC, [wt.HDC], wt.HDC),
    (g32.CreateCompatibleBitmap, [wt.HDC, ctypes.c_int, ctypes.c_int], wt.HBITMAP),
    (g32.SelectObject, [wt.HDC, wt.HGDIOBJ], wt.HGDIOBJ),
    (g32.GetDIBits, [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT], ctypes.c_int),
    (g32.DeleteObject, [wt.HGDIOBJ], wt.BOOL),
    (g32.DeleteDC, [wt.HDC], wt.BOOL),
    (k32.GlobalAlloc, [wt.UINT, ctypes.c_size_t], wt.HGLOBAL),
    (k32.GlobalLock, [wt.HGLOBAL], wt.LPVOID),
    (k32.GlobalUnlock, [wt.HGLOBAL], wt.BOOL),
):
    _f.argtypes, _f.restype = _a, _r

WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MOUSEWHEEL = 0x200, 0x201, 0x202, 0x20A
WM_KEYDOWN, WM_KEYUP, WM_CHAR = 0x100, 0x101, 0x102
VK_BACK, VK_RETURN, VK_SHIFT, VK_CONTROL, VK_ESCAPE, VK_DELETE = 0x08, 0x0D, 0x10, 0x11, 0x1B, 0x2E
VK_LSHIFT, VK_LCONTROL = 0xA0, 0xA2
SW_SHOWNOACTIVATE = 4
SMTO_ABORTIFHUNG = 0x0002
u32.SendMessageTimeoutW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, wt.UINT, wt.UINT,
                                    ctypes.POINTER(wt.DWORD)]
u32.SendMessageTimeoutW.restype = ctypes.c_ssize_t


class BackgroundWindow:
    def __init__(self, hwnd: int):
        self.hwnd = hwnd

    # ---- state ----------------------------------------------------------------
    def ensure_restored(self) -> None:
        """Un-minimize without activating (minimized windows don't render or lay out)."""
        if u32.IsIconic(self.hwnd):
            u32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
            time.sleep(0.8)

    def rect(self) -> Tuple[int, int, int, int]:
        r = wt.RECT()
        u32.GetWindowRect(self.hwnd, ctypes.byref(r))
        return r.left, r.top, r.right, r.bottom

    # ---- mouse ----------------------------------------------------------------
    def _lparam_at(self, sx: int, sy: int) -> int:
        pt = wt.POINT(sx, sy)
        u32.ScreenToClient(self.hwnd, ctypes.byref(pt))
        return ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)

    def click(self, sx: int, sy: int) -> None:
        """Left click at screen coordinates, delivered to the window only."""
        lp = self._lparam_at(sx, sy)
        u32.PostMessageW(self.hwnd, WM_MOUSEMOVE, 0, lp)
        time.sleep(0.03)
        u32.PostMessageW(self.hwnd, WM_LBUTTONDOWN, 0x0001, lp)
        time.sleep(0.05)
        u32.PostMessageW(self.hwnd, WM_LBUTTONUP, 0, lp)
        time.sleep(0.15)

    def click_rect(self, r) -> None:
        """Click the center of a uiautomation Rect (screen coords)."""
        self.click((r.left + r.right) // 2, (r.top + r.bottom) // 2)

    def wheel(self, sx: int, sy: int, ticks: int) -> None:
        """Mouse-wheel at screen coords; ticks > 0 scrolls up, < 0 down."""
        lp = ((sy & 0xFFFF) << 16) | (sx & 0xFFFF)
        delta = 120 if ticks > 0 else -120
        for _ in range(abs(ticks)):
            u32.PostMessageW(self.hwnd, WM_MOUSEWHEEL, (delta & 0xFFFF) << 16, lp)
            time.sleep(0.04)

    # ---- keyboard -------------------------------------------------------------
    @staticmethod
    def _key_lparam(vk: int, up: bool) -> int:
        lp = 1 | (u32.MapVirtualKeyW(vk, 0) << 16)
        return lp | 0xC0000000 if up else lp

    def key(self, vk: int) -> None:
        u32.PostMessageW(self.hwnd, WM_KEYDOWN, vk, self._key_lparam(vk, False))
        u32.PostMessageW(self.hwnd, WM_KEYUP, vk, self._key_lparam(vk, True))
        time.sleep(0.02)

    def combo(self, mods: List[int], vk: int, hold: float = 0.3) -> None:
        """Press vk while the target thread believes `mods` (VK_CONTROL/VK_SHIFT) are down."""
        tid = u32.GetWindowThreadProcessId(self.hwnd, None)
        me = k32.GetCurrentThreadId()
        attached = bool(u32.AttachThreadInput(me, tid, True))
        try:
            st = (ctypes.c_ubyte * 256)()
            u32.GetKeyboardState(st)
            saved = bytes(st)
            for m in mods:
                st[m] = 0x80
                if m == VK_CONTROL:
                    st[VK_LCONTROL] = 0x80
                if m == VK_SHIFT:
                    st[VK_LSHIFT] = 0x80
            u32.SetKeyboardState(st)
            # Deliver synchronously: SendMessageTimeout returns only after the window procedure
            # handled the key, so the fake modifier state is guaranteed to be seen (a posted
            # message could be processed after we restore the state -> plain 'v' gets typed).
            res = wt.DWORD()
            for msg, up in ((WM_KEYDOWN, False), (WM_KEYUP, True)):
                u32.SendMessageTimeoutW(self.hwnd, msg, vk, self._key_lparam(vk, up),
                                        SMTO_ABORTIFHUNG, 3000, ctypes.byref(res))
            time.sleep(hold)
            ctypes.memmove(st, saved, 256)
            u32.SetKeyboardState(st)
        finally:
            if attached:
                u32.AttachThreadInput(me, tid, False)

    def type_text(self, text: str) -> None:
        """Type text into the focused field without activating the window.

        BMP characters go as WM_CHAR (layout-independent); '\\n' -> Shift+Enter (newline,
        not send). Characters outside the BMP (emoji) are dropped by Qt when posted as
        WM_CHAR surrogates, so those runs are pasted via the clipboard, which is restored.
        """
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        i = 0
        while i < len(text):
            ch = text[i]
            if ord(ch) > 0xFFFF:
                j = i
                while j < len(text) and (ord(text[j]) > 0xFFFF or text[j] in "‍️"):
                    j += 1
                self._paste_text(text[i:j])
                i = j
                continue
            if ch == "\n":
                self.combo([VK_SHIFT], VK_RETURN, hold=0.15)
            else:
                u32.PostMessageW(self.hwnd, WM_CHAR, ord(ch), 1)
                time.sleep(0.01)
            i += 1

    def _paste_text(self, s: str) -> None:
        saved = clipboard_get_text()
        clipboard_set_text(s)
        self.combo([VK_CONTROL], ord("V"), hold=0.3)
        if saved is not None:
            clipboard_set_text(saved)

    def clear_focused_field(self) -> None:
        self.combo([VK_CONTROL], ord("A"), hold=0.2)
        self.key(VK_DELETE)
        time.sleep(0.1)

    # ---- capture --------------------------------------------------------------
    def capture_png(self, crop: Optional[Tuple[int, int, int, int]] = None) -> bytes:
        """PNG of the window (even if covered). crop = (left, top, right, bottom) in screen coords."""
        buf, w, h = self.capture_raw()
        wl, wtop, _, _ = self.rect()
        x0, y0, x1, y1 = 0, 0, w, h
        if crop:
            x0, y0 = max(0, crop[0] - wl), max(0, crop[1] - wtop)
            x1, y1 = min(w, crop[2] - wl), min(h, crop[3] - wtop)
        return _png_from_bgra(buf, w, x0, y0, x1, y1)

    def capture_pixels(self) -> "Pixels":
        """Window bitmap with a screen-coordinate pixel accessor (for layout probing)."""
        buf, w, h = self.capture_raw()
        wl, wtop, _, _ = self.rect()
        return Pixels(buf, w, h, wl, wtop)

    def capture_region(self, left: int, top: int, right: int, bottom: int):
        """(BGRA bytes, width, height, (left, top)) of a screen-coordinate region of the window."""
        buf, w, h = self.capture_raw()
        wl, wtop, _, _ = self.rect()
        x0, y0 = max(0, left - wl), max(0, top - wtop)
        x1, y1 = min(w, right - wl), min(h, bottom - wtop)
        if x1 <= x0 or y1 <= y0:
            return b"", 0, 0, (left, top)
        rows = [buf[(y * w + x0) * 4:(y * w + x1) * 4] for y in range(y0, y1)]
        return b"".join(rows), x1 - x0, y1 - y0, (wl + x0, wtop + y0)

    def capture_raw(self) -> Tuple[bytes, int, int]:
        """Top-down BGRA bytes of the whole window, its width and height."""
        wl, wtop, wr, wb = self.rect()
        w, h = wr - wl, wb - wtop
        sdc = u32.GetDC(None)
        mdc = g32.CreateCompatibleDC(sdc)
        bmp = g32.CreateCompatibleBitmap(sdc, w, h)
        old = g32.SelectObject(mdc, bmp)
        try:
            if not u32.PrintWindow(self.hwnd, mdc, 2):  # PW_RENDERFULLCONTENT
                raise RuntimeError("PrintWindow failed (is the window minimized?)")
            bi = ctypes.create_string_buffer(struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 32, 0, 0, 0, 0, 0, 0), 44)
            buf = ctypes.create_string_buffer(w * h * 4)
            g32.GetDIBits(mdc, bmp, 0, h, buf, bi, 0)
        finally:
            g32.SelectObject(mdc, old)
            g32.DeleteObject(bmp)
            g32.DeleteDC(mdc)
            u32.ReleaseDC(None, sdc)
        return buf.raw, w, h


class Pixels:
    """RGB lookup in a captured window bitmap, by screen coordinates."""

    def __init__(self, raw: bytes, w: int, h: int, left: int, top: int):
        self.raw, self.w, self.h, self.left, self.top = raw, w, h, left, top

    def __call__(self, sx: int, sy: int) -> Tuple[int, int, int]:
        x, y = sx - self.left, sy - self.top
        if not (0 <= x < self.w and 0 <= y < self.h):
            return (0, 0, 0)
        i = (y * self.w + x) * 4
        b, g, r = self.raw[i], self.raw[i + 1], self.raw[i + 2]
        return (r, g, b)


def _png_from_bgra(raw: bytes, stride_px: int, x0: int, y0: int, x1: int, y1: int) -> bytes:
    cw = x1 - x0
    rows = []
    for y in range(y0, y1):
        row = raw[(y * stride_px + x0) * 4:(y * stride_px + x1) * 4]
        rgb = bytearray(cw * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = row[2::4], row[1::4], row[0::4]
        rows.append(b"\x00" + bytes(rgb))

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", cw, y1 - y0, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 6))
            + chunk(b"IEND", b""))


CF_UNICODETEXT = 13
u32.GetClipboardData.argtypes, u32.GetClipboardData.restype = [wt.UINT], wt.HANDLE
u32.IsClipboardFormatAvailable.argtypes, u32.IsClipboardFormatAvailable.restype = [wt.UINT], wt.BOOL


def _open_clipboard() -> None:
    for _ in range(20):
        if u32.OpenClipboard(None):
            return
        time.sleep(0.05)
    raise RuntimeError("Could not open the clipboard")


def clipboard_get_text() -> Optional[str]:
    _open_clipboard()
    try:
        if not u32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        h = u32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return None
        p = k32.GlobalLock(h)
        try:
            return ctypes.wstring_at(p)
        finally:
            k32.GlobalUnlock(h)
    finally:
        u32.CloseClipboard()


def clipboard_set_text(s: str) -> None:
    data = (s + "\0").encode("utf-16-le")
    h = k32.GlobalAlloc(0x0002, len(data))
    p = k32.GlobalLock(h)
    ctypes.memmove(p, data, len(data))
    k32.GlobalUnlock(h)
    _open_clipboard()
    try:
        u32.EmptyClipboard()
        u32.SetClipboardData(CF_UNICODETEXT, h)
    finally:
        u32.CloseClipboard()


def clipboard_set_files(paths: List[str]) -> None:
    """Place files on the clipboard as CF_HDROP (like Explorer's Copy)."""
    CF_HDROP, GMEM_MOVEABLE = 15, 0x0002
    data = struct.pack("<IiiII", 20, 0, 0, 0, 1) + ("\0".join(paths) + "\0\0").encode("utf-16-le")
    h = k32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    p = k32.GlobalLock(h)
    ctypes.memmove(p, data, len(data))
    k32.GlobalUnlock(h)
    _open_clipboard()
    try:
        u32.EmptyClipboard()
        if not u32.SetClipboardData(CF_HDROP, h):
            raise RuntimeError("SetClipboardData failed")
    finally:
        u32.CloseClipboard()
