"""Text recognition for the parts of Viber's UI that UI Automation doesn't expose
(chat titles, search results) — fully offline, nothing to install in Windows.

Text lines are located with a simple layout analysis (Viber draws flat text on flat
backgrounds, so a full text-detection network isn't needed); each line is then read by
PaddleOCR's PP-OCRv5 "eslav" recognizer (Ukrainian / Russian / Belarusian + Latin, 8 MB,
Apache-2.0, shipped in viber_mcp/models) through onnxruntime.
"""
import difflib
import os
import re
import threading
import unicodedata
from typing import List, Optional, Sequence, Tuple

try:
    import numpy as np
    import onnxruntime as ort
except ImportError:  # pragma: no cover - reported via Ocr.available
    np = ort = None

Line = Tuple[str, Tuple[int, int, int, int]]  # text, (left, top, right, bottom) in screen coords

MODEL = os.path.join(os.path.dirname(__file__), "models", "eslav_PP-OCRv5_rec_mobile.onnx")
REC_H = 48            # recognizer input height
INK = 45              # min brightness difference from the row background to count as text
MIN_H, MAX_H = 7, 28  # plausible text-line heights in px (avatars/pictures are taller)

# Latin letters that look like Cyrillic ones (recognizers mix them up in names)
_LOOKALIKE = str.maketrans("aceiopxykmhtbAСEIOPXYKMHTB", "асеіорхукмнтвАСЕІОРХУКМНТВ")


def normalize(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).casefold().translate(_LOOKALIKE)
    s = s.replace("ё", "е").replace("ї", "і").replace("й", "и").replace("ґ", "г")
    return re.sub(r"[\W_]+", "", s)


def similarity(query: str, text: str) -> float:
    """How well `query` matches (a part of) `text`, 0..1."""
    q, t = normalize(query), normalize(text)
    if not q or not t:
        return 0.0
    if q in t:
        return 1.0
    best = difflib.SequenceMatcher(None, q, t).ratio()
    n = len(q)
    for i in range(0, max(1, len(t) - n + 1)):  # best-matching window of the same length
        best = max(best, difflib.SequenceMatcher(None, q, t[i:i + n]).ratio())
    return best


class Ocr:
    _lock = threading.Lock()

    def __init__(self, model: str = MODEL):
        self.error = None
        self.session = None
        if np is None:
            self.error = "numpy/onnxruntime are not installed (pip install -r requirements.txt)"
            return
        if not os.path.isfile(model):
            self.error = f"OCR model not found: {model}"
            return
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2  # light on CPU; a line takes a few ms anyway
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(model, opts, providers=["CPUExecutionProvider"])
        chars = self.session.get_modelmeta().custom_metadata_map["character"].splitlines()
        self.chars = ["", *chars, " "]  # CTC blank first, space last
        self.input = self.session.get_inputs()[0].name

    @property
    def available(self) -> bool:
        return self.session is not None

    @property
    def reads_cyrillic(self) -> bool:
        return self.available

    @property
    def languages(self) -> List[str]:
        return ["uk", "ru", "be", "en"] if self.available else []

    def read(self, bgra: bytes, width: int, height: int, origin: Tuple[int, int] = (0, 0),
             scales: Sequence[int] = (), first_hit: bool = False) -> List[List[Line]]:
        """OCR a top-down BGRA image. Returns [lines] (a list with one list of lines; the
        nesting is kept for callers that combine several readings)."""
        if not self.available or width <= 0 or height <= 0:
            return []
        img = np.frombuffer(bgra, np.uint8).reshape(height, width, 4)[:, :, :3]
        ox, oy = origin
        out = []
        for l, t, r, b in find_lines(img):
            text = self._recognize(img[t:b, l:r])
            if text.strip():
                out.append((text.strip(), (ox + l, oy + t, ox + r, oy + b)))
        return [out]

    def _recognize(self, crop) -> str:
        h, w = crop.shape[:2]
        nw = max(8, int(round(w * REC_H / h)))
        x = _resize(crop.astype(np.float32), REC_H, nw)
        x = (x / 255.0 - 0.5) / 0.5
        x = np.ascontiguousarray(x.transpose(2, 0, 1)[None], dtype=np.float32)
        with self._lock:
            probs = self.session.run(None, {self.input: x})[0][0]
        idx = probs.argmax(axis=1)
        text, prev = [], 0
        for i in idx:
            if i != prev and i != 0 and i < len(self.chars):
                text.append(self.chars[i])
            prev = i
        return "".join(text)

    def find(self, query: str, per_engine: List[List[Line]],
             min_score: float = 0.8) -> Optional[Tuple[float, Line]]:
        """Best line matching `query` (ties -> the topmost)."""
        best = None
        for lines in per_engine:
            for line in lines:
                sc = similarity(query, line[0])
                key = (sc, -line[1][1])
                if sc >= min_score and (best is None or key > best[0]):
                    best = (key, line)
        return (best[0][0], best[1]) if best else None


# ---- layout analysis ------------------------------------------------------------------------
def _ink_mask(img):
    """Pixels that stand out from their row's background (the most common shade in the row,
    so highlighted rows and coloured panels work too)."""
    g = img.astype(np.int16).mean(axis=2)
    q = (g // 8).astype(np.int16)
    bgv = np.empty(g.shape[0], np.float32)
    for y in range(g.shape[0]):
        bgv[y] = np.bincount(q[y], minlength=32).argmax() * 8 + 4
    return np.abs(g - bgv[:, None]) > INK


def _runs(profile, min_gap):
    """[start, end) runs where profile > 0, merging gaps shorter than `min_gap`."""
    runs, start, gap = [], None, 0
    for i, v in enumerate(profile):
        if v:
            if start is None:
                start = i
            gap = 0
            end = i + 1
        elif start is not None:
            gap += 1
            if gap >= min_gap:
                runs.append((start, end))
                start = None
    if start is not None:
        runs.append((start, end))
    return runs


def _cut(mask, l, t, r, b, out, depth=0):
    """Recursive XY-cut down to single text lines."""
    sub = mask[t:b, l:r]
    rows = _runs(sub.any(axis=1), 1)
    if len(rows) > 1 and depth < 12:
        for rt, rb in rows:
            _cut(mask, l, t + rt, r, t + rb, out, depth + 1)
        return
    if not rows:
        return
    t, b = t + rows[0][0], t + rows[0][1]
    sub = mask[t:b, l:r]
    h = b - t
    # columns separated by a gap wider than a word space are separate blocks; a block taller
    # than a line (avatar + name + preview) is split at any clear gap
    cols = _runs(sub.any(axis=0), 5 if h > MAX_H else max(4, int(h * 0.9)))
    if len(cols) > 1 and depth < 12:
        for cl, cr in cols:
            _cut(mask, l + cl, t, l + cr, b, out, depth + 1)
        return
    if cols:
        l, r = l + cols[0][0], l + cols[0][1]
    if MIN_H <= h <= MAX_H and r - l >= 4:
        out.append((l, t, r, b))


def find_lines(img) -> List[Tuple[int, int, int, int]]:
    """Boxes (l, t, r, b) of the text lines in an image, with a little padding."""
    mask = _ink_mask(img)
    boxes = []
    _cut(mask, 0, 0, mask.shape[1], mask.shape[0], boxes)
    H, W = mask.shape
    out = []
    for l, t, r, b in boxes:
        p = max(2, (b - t) // 5)
        out.append((max(0, l - p), max(0, t - p), min(W, r + p), min(H, b + p)))
    return out


def _resize(img, nh, nw):
    """Bilinear resize of an HxWxC float array."""
    h, w = img.shape[:2]
    ys = (np.arange(nh) + 0.5) * h / nh - 0.5
    xs = (np.arange(nw) + 0.5) * w / nw - 0.5
    y0 = np.clip(np.floor(ys).astype(int), 0, h - 1)
    x0 = np.clip(np.floor(xs).astype(int), 0, w - 1)
    y1, x1 = np.clip(y0 + 1, 0, h - 1), np.clip(x0 + 1, 0, w - 1)
    wy = np.clip(ys - y0, 0, 1)[:, None, None]
    wx = np.clip(xs - x0, 0, 1)[None, :, None]
    top = img[y0][:, x0] * (1 - wx) + img[y0][:, x1] * wx
    bot = img[y1][:, x0] * (1 - wx) + img[y1][:, x1] * wx
    return top * (1 - wy) + bot * wy
