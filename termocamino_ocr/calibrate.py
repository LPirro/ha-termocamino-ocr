"""Calibrazione automatica: trova nella foto le due cifre del display e un
riquadro di riferimento (anchor) attorno al pannello.

Idea:
1. si isolano i pixel verdi e luminosi (i segmenti accesi);
2. li si raggruppa in "macchie" e si tengono quelle con la forma di una
   coppia di cifre (più alte di una spia, larghe circa 1–2 volte l'altezza);
3. per ogni macchia si provano larghezza delle cifre, inclinazione (corsivo)
   e posizione, e si tiene la combinazione che il decodificatore legge come
   un numero valido di due cifre, con lo stacco più netto tra segmenti
   accesi e spenti, su tutte le foto date.

Non serve conoscere il numero mostrato: la validazione è "si legge come
due cifre a 7 segmenti, in modo netto e uguale in tutte le foto".
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from PIL import Image

from sevenseg import CELL_H, CELL_W, _channel, _warp, read_display

# Dimensione massima del riquadro anchor: la ricerca dello spostamento usa
# memoria proporzionale all'area del riquadro.
ANCHOR_MAX_W, ANCHOR_MAX_H = 200, 90


@dataclass
class Calibration:
    digits: list  # due quadrilateri [(x,y) x4] alto-sx, alto-dx, basso-dx, basso-sx
    anchor: tuple  # (x0, y0, x1, y1)
    text: str  # numero letto durante la calibrazione
    margin: float  # stacco minimo acceso/spento sulle foto usate
    height: float  # altezza delle cifre in px

    def digits_option(self) -> list[str]:
        return [";".join(f"{round(x)},{round(y)}" for x, y in q) for q in self.digits]

    def anchor_option(self) -> str:
        return ",".join(str(int(v)) for v in self.anchor)


def _lit_mask(img: Image.Image) -> np.ndarray:
    a = np.asarray(img.convert("RGB"), dtype=np.int16)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    thr = max(110, int(np.percentile(g, 99.0)))
    return (g >= thr) & (g >= r) & (g >= b)


def _dilate(mask: np.ndarray, r: int) -> np.ndarray:
    out = mask.copy()
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            if dx == 0 and dy == 0:
                continue
            sh = np.zeros_like(mask)
            ys = slice(max(dy, 0), mask.shape[0] + min(dy, 0))
            yd = slice(max(-dy, 0), mask.shape[0] + min(-dy, 0))
            xs = slice(max(dx, 0), mask.shape[1] + min(dx, 0))
            xd = slice(max(-dx, 0), mask.shape[1] + min(-dx, 0))
            sh[ys, xs] = mask[yd, xd]
            out |= sh
    return out


def _components(mask: np.ndarray, max_pixels: int = 60000) -> list[tuple[int, int, int, int]]:
    """Riquadri (x0, y0, x1, y1) delle zone connesse (8-connessione)."""
    if mask.sum() > max_pixels:
        return []
    seen = np.zeros_like(mask)
    H, W = mask.shape
    boxes = []
    for sy, sx in zip(*np.nonzero(mask)):
        if seen[sy, sx]:
            continue
        stack = [(sy, sx)]
        seen[sy, sx] = True
        x0 = x1 = sx
        y0 = y1 = sy
        while stack:
            y, x = stack.pop()
            x0, x1, y0, y1 = min(x0, x), max(x1, x), min(y0, y), max(y1, y)
            for ny in (y - 1, y, y + 1):
                for nx in (x - 1, x, x + 1):
                    if 0 <= ny < H and 0 <= nx < W and mask[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
        boxes.append((int(x0), int(y0), int(x1) + 1, int(y1) + 1))
    return boxes


def _pair_candidates(mask: np.ndarray) -> list[tuple[int, int, int, int]]:
    """Zone con la forma di una coppia di cifre.

    Due fonti: una macchia unica larga 1–2 volte la sua altezza (cifre vicine,
    che si fondono), oppure due macchie "a forma di cifra" affiancate, alte
    uguali e allineate (cifre più grandi, separate da uno spazio)."""
    out = []
    for r in (2, 3, 1):
        digits = []
        for x0, y0, x1, y1 in _components(_dilate(mask, r)):
            # tolgo il bordo aggiunto dalla dilatazione
            x0, y0, x1, y1 = x0 + r, y0 + r, x1 - r, y1 - r
            h, w = y1 - y0, x1 - x0
            if h < 10 or w < 3:
                continue
            if 0.95 * h <= w <= 2.2 * h:
                out.append((x0, y0, x1, y1))
            if 0.15 * h <= w <= 0.9 * h:
                digits.append((x0, y0, x1, y1))
        for a in digits:
            for b in digits:
                if b[0] <= a[2]:
                    continue  # b deve stare a destra di a
                ha, hb = a[3] - a[1], b[3] - b[1]
                if not 0.75 <= ha / hb <= 1.33:
                    continue
                overlap = min(a[3], b[3]) - max(a[1], b[1])
                if overlap < 0.6 * min(ha, hb):
                    continue
                if b[0] - a[2] > 0.8 * max(ha, hb):
                    continue
                out.append((a[0], min(a[1], b[1]), b[2], max(a[3], b[3])))
    # più grandi prima, senza doppioni
    uniq = sorted(set(out), key=lambda b: -(b[3] - b[1]) * (b[2] - b[0]))
    return uniq[:12]


def _quad(x_top_left: float, y0: float, y1: float, w: float, shear: float):
    """Quadrilatero di una cifra: shear = spostamento orizzontale (px) dell'alto
    rispetto al basso, positivo per il corsivo verso destra."""
    return [
        (x_top_left, y0),
        (x_top_left + w, y0),
        (x_top_left + w - shear, y1),
        (x_top_left - shear, y1),
    ]


def _vertical_extent(mask: np.ndarray, quad, y0: float, y1: float) -> tuple[float, float]:
    """Alto e basso dei pixel accesi dentro la colonna della cifra."""
    xs = [p[0] for p in quad]
    xa, xb = int(min(xs)), int(max(xs)) + 1
    ya, yb = int(y0) - 2, int(y1) + 3
    sub = mask[max(ya, 0):yb, max(xa, 0):xb]
    rows = np.nonzero(sub.any(axis=1))[0]
    if len(rows) == 0:
        return y0, y1
    return max(ya, 0) + rows[0], max(ya, 0) + rows[-1] + 1


# Punti lungo ogni segmento (coordinate normalizzate della cella): un
# segmento vero è acceso per tutta la lunghezza, una spia no.
_SEG_LINES = {
    "a": [(0.35, 0.06), (0.50, 0.06), (0.65, 0.06)],
    "d": [(0.35, 0.94), (0.50, 0.94), (0.65, 0.94)],
    "g": [(0.35, 0.50), (0.50, 0.50), (0.65, 0.50)],
    "b": [(0.88, 0.18), (0.88, 0.27), (0.88, 0.36)],
    "c": [(0.88, 0.64), (0.88, 0.73), (0.88, 0.82)],
    "e": [(0.12, 0.64), (0.12, 0.73), (0.12, 0.82)],
    "f": [(0.12, 0.18), (0.12, 0.27), (0.12, 0.36)],
}


def _strict_margin(gray, quads, lit) -> float:
    """Stacco tra il punto più scuro dei segmenti accesi e il più chiaro di
    quelli spenti, campionando ogni segmento in 3 punti."""
    lo_on, hi_off = 1e9, -1e9
    for quad, on in zip(quads, lit):
        cell = _warp(gray, quad)
        for name, pts in _SEG_LINES.items():
            vals = []
            for cx, cy in pts:
                x, y = int(cx * CELL_W), int(cy * CELL_H)
                vals.append(float(cell[max(y - 2, 0):y + 3, max(x - 2, 0):x + 3].mean()))
            if name in on:
                lo_on = min(lo_on, min(vals))
            else:
                hi_off = max(hi_off, max(vals))
    return lo_on - hi_off


def _is_green(img: Image.Image, quads) -> bool:
    """I segmenti accesi del display sono verdi: il verde supera il rosso.
    Fili di metallo, lampadine e riflessi caldi hanno invece il rosso >= verde."""
    a = np.asarray(img.convert("RGB"), dtype=np.float32)
    m = _lit_mask(img)
    px = []
    for q in quads:
        xs, ys = [p[0] for p in q], [p[1] for p in q]
        x0, x1 = max(int(min(xs)), 0), int(max(xs)) + 1
        y0, y1 = max(int(min(ys)), 0), int(max(ys)) + 1
        sel = m[y0:y1, x0:x1]
        if not sel.any():
            return False
        px.append(a[y0:y1, x0:x1][sel])
    rgb = np.concatenate(px).mean(axis=0)
    return rgb[1] - rgb[0] >= 8


def _evaluate(imgs, quads, channel):
    # le due cifre non devono sovrapporsi
    if max(quads[0][1][0], quads[0][2][0]) > min(quads[1][0][0], quads[1][3][0]) + 1:
        return None
    if not _is_green(imgs[0], quads):
        return None
    # Il display è multiplexato: in qualche foto una cifra può risultare
    # spenta. Basta che la maggioranza delle foto dia lo stesso numero.
    found = {}
    for im in imgs:
        r = read_display(im, quads, channel)
        if r.text is None or len(r.text) != 2:
            continue
        m = _strict_margin(_channel(im, channel), quads, r.lit)
        found.setdefault(r.text, []).append(m)
    if not found:
        return None
    text, margins = max(found.items(), key=lambda kv: len(kv[1]))
    if len(margins) < len(imgs) // 2 + 1:
        return None
    return text, min(margins)


def _anchor_box(box, h, W, H):
    x0, y0, x1, y1 = box
    ax0 = max(0, int(x0 - 1.5 * h))
    ay0 = max(0, int(y0 - 1.5 * h))
    ax1 = min(W, ax0 + ANCHOR_MAX_W, int(x1 + 8 * h))
    ay1 = min(H, ay0 + ANCHOR_MAX_H, int(y1 + 2.5 * h))
    return ax0, ay0, ax1, ay1


def calibrate(imgs: list[Image.Image], channel: str = "green",
              min_margin: float = 15.0) -> Calibration | None:
    """Cerca le cifre usando una o più foto della stessa inquadratura."""
    base = imgs[0].convert("RGB")
    # unione dei segmenti accesi in tutte le foto (contro il multiplexing)
    mask = np.zeros((base.size[1], base.size[0]), dtype=bool)
    for im in imgs:
        mask |= _lit_mask(im)
    W, H = base.size
    best = None
    for box in _pair_candidates(mask):
        x0, y0, x1, y1 = box
        h = y1 - y0
        for wr in np.arange(0.40, 0.66, 0.03):
            w = wr * h
            for sr in np.arange(-0.10, 0.36, 0.04):
                s = sr * h
                # cifra delle unità: allineata al bordo destro della macchia
                right = _quad(x1 - w, y0, y1, w, s)
                # cifra delle decine: o al bordo sinistro, o accanto alle unità
                lefts = [_quad(x0 + s, y0, y1, w, s)]
                for gr in (0.12, 0.2, 0.3):
                    lefts.append(_quad(x1 - 2 * w - gr * h, y0, y1, w, s))
                for left in lefts:
                    quads = []
                    for q in (left, right):
                        ty, by = _vertical_extent(mask, q, y0, y1)
                        top_x = q[0][0] + s * (ty - y0) / max(h, 1)
                        quads.append(_quad(top_x, ty, by, w, s * (by - ty) / max(h, 1)))
                    res = _evaluate(imgs, quads, channel)
                    if res is None:
                        continue
                    text, m = res
                    if best is None or m > best[1]:
                        best = (quads, m, text, box, h)
    if best is None or best[1] < min_margin:
        return None
    quads, m, text, box, h = best
    return Calibration(
        digits=[[(float(x), float(y)) for x, y in q] for q in quads],
        anchor=_anchor_box(box, h, W, H),
        text=text,
        margin=float(m),
        height=float(h),
    )
