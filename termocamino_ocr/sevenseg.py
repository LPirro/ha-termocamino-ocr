"""Lettura di un display LED a 7 segmenti da una foto.

Ogni cifra è descritta da un quadrilatero (4 angoli in pixel, in ordine
alto-sx, alto-dx, basso-dx, basso-sx) che segue anche l'inclinazione
(corsivo) delle cifre. Il quadrilatero viene "raddrizzato" in un rettangolo
e si misura la luminosità nel punto in cui sta ciascun segmento.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageDraw

CELL_W, CELL_H = 60, 100

# Centro di ogni segmento, in coordinate normalizzate (0..1) della cella.
#    aaa
#   f   b
#    ggg
#   e   c
#    ddd
SEGMENTS = {
    "a": (0.50, 0.06),
    "b": (0.88, 0.27),
    "c": (0.88, 0.73),
    "d": (0.50, 0.94),
    "e": (0.12, 0.73),
    "f": (0.12, 0.27),
    "g": (0.50, 0.50),
}
SAMPLE_HALF = 0.06  # mezzo lato della finestra di campionamento (frazione della cella)

PATTERNS = {
    frozenset("abcdef"): "0",
    frozenset("bc"): "1",
    frozenset("abdeg"): "2",
    frozenset("abcdg"): "3",
    frozenset("bcfg"): "4",
    frozenset("acdfg"): "5",
    frozenset("acdefg"): "6",
    frozenset("abc"): "7",
    frozenset("abcf"): "7",  # alcuni display disegnano il 7 con il segmento f
    frozenset("abcdefg"): "8",
    frozenset("abcdfg"): "9",
    frozenset("abcfg"): "9",  # 9 senza il segmento d
    frozenset(): "",  # cifra spenta (zero iniziale soppresso)
}


@dataclass
class Reading:
    text: str | None  # es. "41"; None se non decodificabile
    levels: list[dict[str, float]]  # luminosità di ogni segmento, per cifra
    threshold: float
    lit: list[frozenset]

    @property
    def value(self) -> int | None:
        if self.text is None or self.text == "":
            return None
        try:
            return int(self.text)
        except ValueError:
            return None


def _channel(img: Image.Image, channel: str) -> Image.Image:
    rgb = img.convert("RGB")
    if channel == "green":
        return rgb.getchannel("G")
    if channel == "red":
        return rgb.getchannel("R")
    if channel == "blue":
        return rgb.getchannel("B")
    return rgb.convert("L")


def _warp(gray: Image.Image, quad) -> np.ndarray:
    # PIL QUAD vuole: alto-sx, basso-sx, basso-dx, alto-dx
    tl, tr, br, bl = quad
    data = (*tl, *bl, *br, *tr)
    cell = gray.transform((CELL_W, CELL_H), Image.QUAD, data, Image.BILINEAR)
    return np.asarray(cell, dtype=np.float32)


def _segment_levels(cell: np.ndarray) -> dict[str, float]:
    levels = {}
    for name, (cx, cy) in SEGMENTS.items():
        x0 = int((cx - SAMPLE_HALF) * CELL_W)
        x1 = int((cx + SAMPLE_HALF) * CELL_W) + 1
        y0 = int((cy - SAMPLE_HALF * CELL_W / CELL_H) * CELL_H)
        y1 = int((cy + SAMPLE_HALF * CELL_W / CELL_H) * CELL_H) + 1
        levels[name] = float(cell[max(y0, 0):y1, max(x0, 0):x1].mean())
    return levels


def _auto_threshold(values: list) -> float:
    """Soglia nel "buco" più ampio tra i livelli ordinati.

    I segmenti spenti stanno tutti vicini e in basso, quelli accesi possono
    essere molto diversi tra loro (uno saturo a 250, uno debole a 120): la
    metà tra minimo e massimo finirebbe in mezzo agli accesi. Se non c'è un
    buco netto si torna alla metà.
    """
    v = sorted(values)
    lo, hi = v[0], v[-1]
    gaps = [(v[i + 1] - v[i], i) for i in range(len(v) - 1)]
    gap, i = max(gaps)
    if gap >= 0.25 * (hi - lo):
        return (v[i] + v[i + 1]) / 2
    return (lo + hi) / 2


def read_display(
    img: Image.Image,
    digits: list,
    channel: str = "green",
    threshold: float | None = None,
    min_contrast: float = 40.0,
) -> Reading:
    """Decodifica le cifre. threshold=None → soglia automatica."""
    gray = _channel(img, channel)
    levels = [_segment_levels(_warp(gray, q)) for q in digits]
    allv = [v for d in levels for v in d.values()]
    lo, hi = min(allv), max(allv)

    if threshold is None:
        if hi - lo < min_contrast:
            # nessun contrasto: display spento, coperto o immagine al buio
            return Reading(None, levels, (lo + hi) / 2, [])
        thr = _auto_threshold(allv)
    else:
        thr = threshold

    lit = [frozenset(k for k, v in d.items() if v > thr) for d in levels]
    chars = []
    for i, segs in enumerate(lit):
        ch = PATTERNS.get(segs)
        if ch is None:
            return Reading(None, levels, thr, lit)
        if ch == "" and (i == len(lit) - 1 or any(chars)):
            # solo una cifra iniziale può essere spenta
            return Reading(None, levels, thr, lit)
        chars.append(ch)
    text = "".join(chars)
    return Reading(text if text else None, levels, thr, lit)


def margin(reading: Reading) -> float:
    """Distanza tra il segmento acceso più debole e quello spento più forte."""
    on = [l[k] for l, lit in zip(reading.levels, reading.lit) for k in lit]
    off = [l[k] for l, lit in zip(reading.levels, reading.lit) for k in l if k not in lit]
    if not on or not off:
        return -1.0
    return min(on) - max(off)


def read_refined(img: Image.Image, digits: list, channel: str = "green",
                 threshold: float | None = None, radius: int = 2):
    """Prova le cifre spostate di ±radius px e tiene la lettura valida più netta.

    Con cifre piccole basta 1 px di errore per perdere un segmento: questo
    recupera il piccolo errore che resta dopo l'anchor. Restituisce
    (reading, quads usati, dx, dy).
    """
    best = None
    fallback = None
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            q = shift_quads(digits, dx, dy)
            r = read_display(img, q, channel, threshold)
            if dx == 0 and dy == 0:
                fallback = (r, q, 0, 0)
            if r.text is None:
                continue
            m = margin(r)
            if best is None or m > best[0]:
                best = (m, (r, q, dx, dy))
    return best[1] if best else fallback


# --- Allineamento con un riferimento fisso ("anchor") -----------------------
#
# Si ritaglia, una volta, un pezzo d'immagine fisso vicino al display (es. la
# scritta "Serie 3" con l'angolo della cornice). A ogni lettura lo si cerca in
# un intorno di ±search px con la correlazione normalizzata: lo spostamento
# trovato viene applicato a tutte le cifre. La correlazione normalizzata non
# risente dei cambi di luminosità/contrasto globali (stanza accesa o spenta).


def anchor_patch(img: Image.Image, box) -> np.ndarray:
    x0, y0, x1, y1 = (int(round(v)) for v in box)
    g = np.asarray(img.convert("L"), dtype=np.float32)
    patch = g[y0:y1, x0:x1].copy()
    if patch.shape[0] < 4 or patch.shape[1] < 4:
        raise ValueError(f"anchor {box} fuori dall'immagine {g.shape[1]}x{g.shape[0]}")
    return patch


def find_shift(img: Image.Image, ref: np.ndarray, box, search: int = 16):
    """Restituisce (dx, dy, score). score = correlazione normalizzata (-1..1)."""
    x0, y0 = (int(round(v)) for v in box[:2])
    h, w = ref.shape
    g = np.asarray(img.convert("L"), dtype=np.float32)
    H, W = g.shape
    sx0, sy0 = max(x0 - search, 0), max(y0 - search, 0)
    sx1, sy1 = min(x0 + w + search, W), min(y0 + h + search, H)
    region = g[sy0:sy1, sx0:sx1]
    if region.shape[0] < h or region.shape[1] < w:
        return 0, 0, -1.0

    win = np.lib.stride_tricks.sliding_window_view(region, (h, w))
    r = ref - ref.mean()
    rn = np.sqrt((r * r).sum())
    wm = win.mean(axis=(2, 3), keepdims=True)
    wc = win - wm
    num = (wc * r).sum(axis=(2, 3))
    den = np.sqrt((wc * wc).sum(axis=(2, 3))) * rn
    score = np.where(den > 1e-6, num / np.maximum(den, 1e-6), -1.0)

    iy, ix = np.unravel_index(int(np.argmax(score)), score.shape)
    return int(sx0 + ix - x0), int(sy0 + iy - y0), float(score[iy, ix])


def shift_quads(digits: list, dx: float, dy: float) -> list:
    return [[(x + dx, y + dy) for x, y in q] for q in digits]


def draw_debug(img: Image.Image, digits: list, reading: Reading,
               anchor: tuple | None = None) -> Image.Image:
    """Immagine con quadrilateri e punti di campionamento (verde=acceso, rosso=spento).
    anchor = (box, dx, dy, score) per disegnare anche il riferimento."""
    out = img.convert("RGB").copy()
    d = ImageDraw.Draw(out)
    if anchor is not None:
        (ax0, ay0, ax1, ay1), adx, ady, ascore = anchor
        d.rectangle((ax0, ay0, ax1, ay1), outline=(128, 128, 128))
        d.rectangle((ax0 + adx, ay0 + ady, ax1 + adx, ay1 + ady), outline=(255, 0, 255), width=2)
        d.rectangle((0, 22, 230, 44), fill=(0, 0, 0))
        d.text((5, 27), f"anchor dx={adx} dy={ady} score={ascore:.2f}", fill=(255, 0, 255))
    for i, quad in enumerate(digits):
        d.polygon([tuple(p) for p in quad], outline=(0, 200, 255))
        tl, tr, br, bl = [np.array(p, dtype=float) for p in quad]
        for name, (u, v) in SEGMENTS.items():
            top = tl + (tr - tl) * u
            bot = bl + (br - bl) * u
            x, y = top + (bot - top) * v
            on = i < len(reading.lit) and name in reading.lit[i]
            r = 3
            d.ellipse((x - r, y - r, x + r, y + r),
                      outline=(0, 255, 0) if on else (255, 0, 0), width=2)
    label = reading.text if reading.text is not None else "??"
    d.rectangle((0, 0, 160, 22), fill=(0, 0, 0))
    d.text((5, 5), f"lettura: {label}  soglia: {reading.threshold:.0f}", fill=(255, 255, 0))
    return out
