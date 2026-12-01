#!/usr/bin/env python3
"""Split scanned photo-album pages into one image per photo.

Finds each photo on the page by colour (the album sleeve is nearly
colourless, photos are not), so it adapts when photos sit in slightly
different places from page to page. Slightly tilted photos are
straightened, and photos stored sideways or upside down in the album are
turned upright when they show a face. Dark photos are brightened.

Usage:
    python3 split_photos.py [INPUT ...] [-o OUTPUT_DIR] [--watch]

With --watch it keeps running and splits each new scan as soon as it has
finished arriving in the folder.

INPUT can be PDFs, JPEG/PNG images, or folders of them
(default: ~/scans). Output goes to OUTPUT_DIR (default: <input folder>/photos),
named by the time the page was scanned, e.g. 2026-11-15_1527_1.jpg, _2, _3
from top to bottom. Existing photos are never overwritten.

After a scan is split it is moved to <its folder>/done/, so each run only
handles new scans. Use --keep to leave scans where they are.

Needs: ImageMagick + Ghostscript (for PDFs), and Python packages
numpy + opencv-python-headless.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

DPI = 600                 # fallback resolution for PDFs that must be rendered
MIN_DPI = 300             # lower-resolution scans are enlarged to this first
DETECT_WIDTH = 1200       # pages are shrunk to this width to find photos
SAT_MIN = 25              # sleeve saturation is ~0-15; photos are higher
DARK_MAX = 150            # very dark pixels count as photo even if grey
MIN_AREA_FRAC = 0.02      # ignore blobs smaller than 2% of the page
MIN_FILL = 0.80           # blob must fill most of its rectangle
INSET_IN = 0.02           # trim this much (inches) off each edge of a photo
EXTS = {".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff"}


page_dpi = DPI             # resolution of the page loaded last (set by load_page)


def _pdf_jpeg(path: Path):
    """The scanner's own image, when the PDF is just one JPEG (as HP scans are).

    Using it directly keeps the full scan resolution and avoids decoding,
    resampling and re-rendering the page. Returns (image, dpi) or None if the
    PDF is anything more complicated, in which case it is rendered instead.
    """
    d = path.read_bytes()
    if (len(re.findall(rb"/Subtype\s*/Image", d)) != 1 or d.count(b"/DCTDecode") != 1
            or b"/DeviceCMYK" in d or re.search(rb"/Rotate\s+[1-9]", d)
            or len(re.findall(rb"/Type\s*/Page[^s]", d)) != 1):
        return None
    m = re.search(rb"/DCTDecode.*?stream\r?\n", d, re.S)
    end = d.find(b"endstream", m.end()) if m else -1
    if end < 0 or d[m.end():m.end() + 2] != b"\xff\xd8":
        return None
    img = cv2.imdecode(np.frombuffer(d[m.end():end], np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return None
    box = re.search(rb"/MediaBox\s*\[\s*[-\d.]+\s+[-\d.]+\s+([-\d.]+)\s+([-\d.]+)", d)
    width_in = float(box.group(1)) / 72 if box else 0
    return img, round(img.shape[1] / width_in) if width_in > 0 else DPI


def _image_dpi(path: Path):
    res = subprocess.run(["magick", "identify", "-units", "PixelsPerInch",
                          "-format", "%x", f"{path}[0]"], capture_output=True, text=True)
    try:
        dpi = round(float(res.stdout.split()[0]))
    except (ValueError, IndexError):
        return DPI
    return dpi if dpi >= 100 else DPI   # 72 means "unknown" in most files


def load_page(path: Path, tmp: Path):
    """Return the page as a BGR image at full scan resolution (first page only)."""
    global page_dpi
    if path.suffix.lower() == ".pdf":
        found = _pdf_jpeg(path)
        if found:
            img, page_dpi = found
        else:
            png = tmp / (path.stem + ".png")
            res = subprocess.run(
                ["magick", "-density", str(DPI), f"{path}[0]",
                 "-background", "white", "-alpha", "remove", str(png)],
                capture_output=True, text=True)
            if res.returncode != 0:
                raise RuntimeError("not a readable PDF (incomplete or damaged?)")
            img, page_dpi = cv2.imread(str(png)), DPI
    else:
        img, page_dpi = cv2.imread(str(path)), _image_dpi(path)
    if img is None:
        raise RuntimeError("not a readable image")
    if page_dpi < MIN_DPI:
        # Detection and face finding were tuned on low-resolution scans after
        # Ghostscript had enlarged them to 300 dpi, so enlarge them the same
        # way (plain pixel repetition). This adds no real detail.
        f = MIN_DPI / page_dpi
        img = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_NEAREST)
        page_dpi = MIN_DPI
    return img


EDGE_T = 10               # gradient strength that counts as a photo's border
EDGE_SUPPORT = 0.7        # fraction of a side that must lie on that border
MAX_RECOVERED_FRAC = 0.35 # a recovered "photo" bigger than this is suspect
SLIVER_FRAC = 0.005       # smaller blobs at the scan's edge are ignored entirely
ROUGH_KINDS = ("partly-off", "off-scanner", "unsure")  # missed photos cropped roughly anyway
CUTOFF_RATIO = 0.6        # a photo at the scan edge this much smaller than the
                          # page's other photos is treated as cut off
_K15 = np.ones((15, 15), np.uint8)


def _mask(hsv, sat_min=SAT_MIN, dark_max=DARK_MAX):
    """Pixels that look like photo (coloured or dark), cleaned up. Opening
    breaks thin bridges across sleeve gaps and removes specks; closing fills
    small pale areas inside a photo."""
    m = ((hsv[..., 1] > sat_min) | (hsv[..., 2] < dark_max)).astype(np.uint8) * 255
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, _K15)
    return cv2.morphologyEx(m, cv2.MORPH_CLOSE, _K15)


def _fill(c):
    (_, _), (w, h), _ = cv2.minAreaRect(c)
    return cv2.contourArea(c) / max(w * h, 1)


def _upright(rect):
    """Same rectangle with its angle in [-45, 45] (width/height swapped to match)."""
    (cx, cy), (w, h), a = rect
    while a > 45:
        a, w, h = a - 90, h, w
    while a < -45:
        a, w, h = a + 90, h, w
    return (cx, cy), (w, h), a


def _snap_to_edges(gray, rect):
    """Move each side of `rect` outward to the nearest long straight edge (the
    photo's border). Returns the snapped rect, or None if a side has no edge
    within one photo-length. Recovers photos with pale sky/snow along a side,
    where colour alone can't tell photo from sleeve."""
    (cx, cy), (w, h), a = _upright(rect)
    M = cv2.getRotationMatrix2D((cx, cy), a, 1.0)
    g = cv2.warpAffine(gray, M, gray.shape[::-1], flags=cv2.INTER_LINEAR, borderValue=255)
    g = cv2.GaussianBlur(g, (3, 3), 0).astype(np.float32)
    gy = np.abs(cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)) / 4
    gx = np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)) / 4
    H, W = g.shape
    x0, x1, y0, y1 = cx - w / 2, cx + w / 2, cy - h / 2, cy + h / 2

    def row(y, xa, xb):
        y, xa, xb = int(round(y)), int(max(xa, 0)), int(min(xb, W - 1))
        if y < 2 or y > H - 3 or xb <= xa:
            return 0.0
        return float((gy[y - 2:y + 3, xa:xb].max(axis=0) > EDGE_T).mean())

    def col(x, ya, yb):
        x, ya, yb = int(round(x)), int(max(ya, 0)), int(min(yb, H - 1))
        if x < 2 or x > W - 3 or yb <= ya:
            return 0.0
        return float((gx[ya:yb, x - 2:x + 3].max(axis=1) > EDGE_T).mean())

    def first_edge(start, step, limit, support):
        for d in range(int(limit)):
            if support(start + step * d) >= EDGE_SUPPORT:
                return start + step * d
        return None

    for _ in range(2):   # a moved side changes the span the others are measured on
        mx, my = (x1 - x0) * 0.1, (y1 - y0) * 0.1   # ignore the corners
        t = first_edge(y0, -1, y1 - y0, lambda v: row(v, x0 + mx, x1 - mx))
        b = first_edge(y1, +1, y1 - y0, lambda v: row(v, x0 + mx, x1 - mx))
        l = first_edge(x0, -1, x1 - x0, lambda v: col(v, y0 + my, y1 - my))
        r = first_edge(x1, +1, x1 - x0, lambda v: col(v, y0 + my, y1 - my))
        if None in (t, b, l, r):
            return None
        x0, x1, y0, y1 = l, r, t, b
    c = cv2.invertAffineTransform(M) @ np.array([(x0 + x1) / 2, (y0 + y1) / 2, 1.0])
    return (float(c[0]), float(c[1])), (x1 - x0, y1 - y0), a


CARD_MAX_IN = 1.6         # a mounting card's margin is at most this wide
CARD_BAND_IN = 0.06       # its colour is sampled this far in from the crop's edge
CARD_HUE = (8, 30)        # cream card: yellowish...
CARD_SAT = (20, 90)       # ...and tinted, unlike a grey sky or white wall
CARD_DIST = 25            # colour distance (BGR) still counted as card
CARD_ROW = 0.5            # a row/column at least this much card belongs to it
CARD_EDGE = 0.6           # the print's edge must run along this much of the cut


def _trim_card(small, rect, ppi):
    """Cut off the pale card a print is mounted on (punched cream album
    cards pass the colour test, so the card comes out as part of the photo).
    Each side moves in past lines that are mostly flat and of that side's
    card colour, but only to a straight edge (the print's own border): a
    pale sky or wall without one stops it."""
    (cx, cy), (w, h), a = _upright(rect)
    M = cv2.getRotationMatrix2D((cx, cy), a, 1.0)
    H, W = small.shape[:2]
    col = cv2.warpAffine(small, M, (W, H), flags=cv2.INTER_LINEAR, borderValue=(255, 255, 255))
    x0, x1 = max(int(round(cx - w / 2)), 0), min(int(round(cx + w / 2)), W)
    y0, y1 = max(int(round(cy - h / 2)), 0), min(int(round(cy + h / 2)), H)
    crop = col[y0:y1, x0:x1].astype(np.float32)
    ch, cw = crop.shape[:2]
    if ch < 20 or cw < 20:
        return rect
    g = cv2.cvtColor(crop.astype(np.uint8), cv2.COLOR_BGR2GRAY).astype(np.float32)
    mu = cv2.blur(g, (7, 7))
    flat = np.sqrt(np.maximum(cv2.blur(g * g, (7, 7)) - mu * mu, 0)) < 4
    gb = cv2.GaussianBlur(g, (5, 5), 0)
    gy = np.abs(cv2.Sobel(gb, cv2.CV_32F, 0, 1, ksize=3)) / 4 > EDGE_T
    gx = np.abs(cv2.Sobel(gb, cv2.CV_32F, 1, 0, ksize=3)) / 4 > EDGE_T
    lim, skip, b = int(CARD_MAX_IN * ppi), max(int(0.1 * ppi), 4), max(int(CARD_BAND_IN * ppi), 3)

    def side(px, fl, ed):
        """px, fl, ed: the crop turned so this side is row 0. Rows to cut."""
        n_rows, n_cols = px.shape[:2]
        m = n_cols // 10
        depth = min(lim, n_rows // 3)
        # the card's colour, sampled just inside the crop's edge (or a little
        # further in, past a shadow or the scanner's white beyond the card)
        for off in range(0, 4 * b, b):
            ref = np.median(px[off:off + skip + b, m:n_cols - m].reshape(-1, 3), axis=0)
            hv = cv2.cvtColor(np.uint8([[ref]]), cv2.COLOR_BGR2HSV)[0, 0]
            if hv[2] >= 200 and CARD_SAT[0] <= hv[1] <= CARD_SAT[1] and CARD_HUE[0] <= hv[0] <= CARD_HUE[1]:
                break
        else:
            return 0                    # not a cream card (a pale sky or white wall)
        ph = cv2.cvtColor(px[:depth, m:n_cols - m].astype(np.uint8), cv2.COLOR_BGR2HSV).astype(int)
        card = (np.abs(ph[..., 0] - int(hv[0])) <= 4) & (np.abs(ph[..., 1] - int(hv[1])) <= 20) & \
            (ph[..., 2] >= int(hv[2]) - 25) & fl[:depth, m:n_cols - m]
        frac = card.mean(axis=1)
        n = next((k for k in range(min(off + skip, depth)) if frac[k] >= CARD_ROW), None)
        if n is None:
            return 0
        line = ed[:depth + 4, m:n_cols - m].mean(axis=1)
        # the card ends where its colour does, or at the first straight edge
        # (the print's border: a sky as pale as the card lies beyond it)
        while n < depth and frac[n] >= CARD_ROW and line[n] < CARD_EDGE:
            n += 1
        edge = max((ed[max(k - 2, 0):k + 3, m:n_cols - m].max(axis=0).mean()
                    for k in range(max(n - 3, 0), min(n + 4, n_rows))), default=0)
        return n if edge >= CARD_EDGE else 0
    t, bm, l, r = 0, ch, 0, cw
    done = [False] * 4
    for _ in range(2):              # a cut side changes the span the others are judged on
        sub, f, ey, ex = crop[t:bm, l:r], flat[t:bm, l:r], gy[t:bm, l:r], gx[t:bm, l:r]
        # a side already cut ends at the print's border: never cut it again
        d = [0 if done[0] else side(sub, f, ey),
             0 if done[1] else side(sub[::-1], f[::-1], ey[::-1]),
             0 if done[2] else side(sub.transpose(1, 0, 2), f.T, ex.T),
             0 if done[3] else side(sub.transpose(1, 0, 2)[::-1], f.T[::-1], ex.T[::-1])]
        t, bm, l, r = t + d[0], bm - d[1], l + d[2], r - d[3]
        done = [x or bool(v) for x, v in zip(done, d)]
        if not any(d):
            break
    if (t, bm, l, r) == (0, ch, 0, cw) or (r - l) * (bm - t) < 0.4 * cw * ch:
        return rect
    c = cv2.invertAffineTransform(M) @ np.array([x0 + (l + r) / 2, y0 + (t + bm) / 2, 1.0])
    return (float(c[0]), float(c[1])), (float(r - l), float(bm - t)), a


def _recover(hsv, gray, c, page_area):
    """Try to find the photo inside a blob that isn't rectangular enough.
    Returns a rect (detection coords) or None."""
    region = np.zeros(hsv.shape[:2], np.uint8)
    cv2.drawContours(region, [c], 0, 255, -1)
    region = cv2.dilate(region, _K15)
    area0 = cv2.contourArea(c)

    # 1. The photo merged with the sleeve's yellowed edge: stricter colour
    #    thresholds drop the pale-yellow plastic and keep the photo.
    for sat in (40, 55, 70, 90):
        for dark in (DARK_MAX, 120):
            cs, _ = cv2.findContours(_mask(hsv, sat, dark) & region,
                                     cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            if cs:
                best = max(cs, key=cv2.contourArea)
                a = cv2.contourArea(best)
                if a >= MIN_AREA_FRAC * page_area and a >= 0.5 * area0 and _fill(best) >= 0.88:
                    return cv2.minAreaRect(best)

    # 2. Pale sky/snow along a side: snap the box to the photo's border.
    r = _snap_to_edges(gray, cv2.minAreaRect(cv2.convexHull(c)))
    if r and r[1][0] * r[1][1] >= MIN_AREA_FRAC * page_area:
        return r

    # 3. A small pale notch: the convex hull is still a clean rectangle.
    hull = cv2.convexHull(c)
    r = cv2.minAreaRect(hull)
    ra = r[1][0] * r[1][1]
    if cv2.contourArea(hull) / ra >= 0.95 and area0 / ra >= 0.6:
        return r

    # 4. A thin attachment: a much larger opening cuts it off.
    for k in (31, 51):
        m = cv2.morphologyEx(region & _mask(hsv), cv2.MORPH_OPEN, np.ones((k, k), np.uint8))
        cs, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if cs:
            best = max(cs, key=cv2.contourArea)
            if cv2.contourArea(best) >= MIN_AREA_FRAC * page_area and _fill(best) >= 0.88:
                return cv2.minAreaRect(best)
    return None


# ---- flip albums: photos in a stack of overlapping pockets ------------------
# In a flip ("pocket") album each print sits in a pink/white pocket, and the
# pockets overlap like shingles: only the top photo of each stack is fully
# visible, with thin strips of the pockets behind it. Colour alone merges the
# whole stack (and the album cover) into one big blob. Inside such a blob each
# visible photo is a rectangle bounded by four long straight edges, with
# photo content inside and flat mat, sleeve or cover around it.
STACK_MIN_FRAC = 0.40     # a "photo" bigger than this may be a pocket stack
LINE_MIN_IN = 1.25        # straight runs at least this long are candidate edges
POCKET_MIN_IN = 3.2       # side lengths (inches) of the photos searched for:
POCKET_MAX_IN = 6.3       # snapshot prints (3.5x3.5 to 4x6); a box outside this
POCKET_SHORT_MAX_IN = 4.3 # is a photo cut short or grown over its neighbours
MAT_BLUR = 9              # blur (px) before judging flatness (sleeve emboss)
LINE_BLUR = 7             # blur (px) before looking for straight edges
LINE_TOL = 3              # px a border may wander off straight (~0.7° tilt)
SKEW_MAX = 3.0            # the stack is straightened first, by up to this many degrees,
INNER_MARGIN_IN = 0.15    # lines this close inside a side are its own double edge
COVER_V = 0.0             # dark, grey, finely textured: the album cover
COVER_SD = 12.0
FRAMED_MIN_IN = 2.5       # a print with a white border all round may be this small,
FRAMED_MAX_MAT = 0.7      # hold this much pale/pink, and have lines across the strips
FRAME_FROM_IN = 0.03      # its border is looked for this far outside the box...
FRAME_TO_IN = 0.12        # ...to this far
FRAME_MIN = 0.6           # and must be this white on every side
WHITE_SAT = 40
WHITE_V = 185
CREAM_HUE = 15            # yellowed borders and album paper: hue 16-18; pink mat: 12-13
CROSS_TILT = 1.0         # pocket check uses angles within this of the box's own
TRIM_MAT_FRAC = 0.6       # a chosen photo loses edge rows/columns this full of mat,
TRIM_MAX_IN = 1.0         # up to this much per side
POCKET_TILT = 2.0         # then searched at +-this (0.5 degree steps): photos sit askew
SIDE_SUPPORT = 0.7        # fraction of a side that must lie on an edge
POCKET_LINE = 0.85        # an inner line this complete, with mat beside it,
CLEAN_LINE = 0.95         # (or this complete on its own) is a pocket boundary
MAT_PENALTY = 3.0         # score: photo pixel +1, mat pixel -MAT_PENALTY
MAX_MAT_FRAC = 0.25       # a pocket photo may contain at most this much "mat"
LEFTOVER_MIN_IN2 = 1.5    # photo content left over at the scan's edge is reported...
UNSURE_MIN_SIDE_IN = 2.6  # a whole photo's worth left uncropped (away from the edge)...
UNSURE_CORE_IN = 1.4      # ...and solid this far across (not a sleeve's frame)
UNSURE_MIN_FILL = 0.3     # ...filling its box this well is reported, not dropped
LEFTOVER_MIN_SIDE_IN = 1.5  # ...if at least this wide both ways (not a pocket strip)
SHINGLE_LINE = 0.8        # two edges this complete across a box...
SHINGLE_GAP_IN = 0.7      # ...this close together are pocket strips, not one photo
STACK_SHINGLES = 10       # this many long parallel edges across a blob = a stack
SINGLE_PRINT_MAX_FRAC = 0.9  # bigger than an 8x10 (82% of the glass): the album page itself
SINGLE_PRINT_SIDES = 0.6  # a big blob straight-edged this well all round is one print
SINGLE_PRINT_FILL = 0.9   # a "stack" with no photos in it that fills its box this
                          # well is one big print (e.g. lying partly off the glass)
BIG_PRINT_MIN_IN = 6.5    # a big print (5x7 to 8x10) mounted on an album page
BIG_PRINT_MAX_IN = 10.5   # may be found inside the page's blob too...
BIG_PRINT_SIDES = 0.7     # ...if this much of each of its four sides is a straight edge
BIG_PRINT_MAX_MAT = 0.45  # its pale skies, tablecloths and walls may look like mat
BIG_PRINT_TRIM = 0.8      # edge strips this full of plain page/mat are cut off it,
BIG_PRINT_TRIM_IN = 0.2   # up to this much per side
PAGE_SAT = 100            # tan album paper is at least this saturated
STRIPE_IN = 0.08          # ribbed album paper: fine stripes this far apart, which
STRIPE_SD = 8.0           # vary this much close up but are flat (below
STRIPE_FLAT = 3.0         # this) once blurred over one stripe
STRIPED_PAGE = 0.05       # a page with this much ribbed paper is one
FADED_V = 235             # ribbed paper faded to near white (prints' walls are darker)


def _longest_run(b):
    d = np.diff(np.r_[0, b.astype(np.int8), 0])
    starts, ends = np.where(d == 1)[0], np.where(d == -1)[0]
    return int((ends - starts).max()) if len(starts) else 0


def _line_positions(edge, lo, hi, a0, a1, minlen):
    """Rows in [lo, hi) of `edge` with a straight run at least `minlen` long
    within columns [a0, a1); neighbouring rows merge to their strongest one
    (a few at most, so a textured sleeve doesn't swallow a photo's edge)."""
    out, grp = [], []
    for p in list(range(lo, hi)) + [None]:
        n = _longest_run(edge[p, a0:a1] > 0) if p is not None else 0
        if n >= minlen and (not grp or p - grp[-1][0] <= 3 and p - grp[0][0] <= 2 * LINE_TOL + 2):
            grp.append((p, n))
            continue
        if grp:
            out.append(max(grp, key=lambda t: t[1])[0])
        grp = [(p, n)] if n >= minlen else []
    return out


class _Stack:
    """A big blob straightened by its angle, with the maps the pocket finder
    uses. Boxes are (left, right, top, bottom) in the straightened frame."""

    def __init__(self, small, contour, ppi, angle=None, axis=None):
        self.shape, self.ppi = small.shape, ppi
        (cx, cy), _, self.angle = _upright(cv2.minAreaRect(contour))
        if angle is not None:
            self.angle = angle
        self.centre = (cx, cy)
        W, H = small.shape[1], small.shape[0]
        region = np.zeros((H, W), np.uint8)
        cv2.drawContours(region, [contour], 0, 255, -1)
        self.M = cv2.getRotationMatrix2D((cx, cy), self.angle, 1.0)
        col = cv2.warpAffine(small, self.M, (W, H), borderValue=(255, 255, 255))
        self.region = cv2.warpAffine(region, self.M, (W, H), flags=cv2.INTER_NEAREST) > 0
        gray = cv2.cvtColor(col, cv2.COLOR_BGR2GRAY)
        g = cv2.GaussianBlur(gray, (3, 3), 0).astype(np.float32)
        # Edges from a softer copy: embossed sleeve texture would otherwise
        # put a "line" in every row and column.
        k = int(LINE_BLUR) | 1
        ge = cv2.GaussianBlur(gray, (k, k), 0).astype(np.float32)
        eh = (np.abs(cv2.Sobel(ge, cv2.CV_32F, 0, 1, ksize=3)) / 4 > EDGE_T).astype(np.uint8)
        ev = (np.abs(cv2.Sobel(ge, cv2.CV_32F, 1, 0, ksize=3)) / 4 > EDGE_T).astype(np.uint8)
        # Turning the scan leaves white corners; their edge is not a photo's.
        scan = cv2.warpAffine(np.ones((H, W), np.uint8), self.M, (W, H), flags=cv2.INTER_NEAREST)
        scan = cv2.erode(scan, np.ones((9, 9), np.uint8), borderType=cv2.BORDER_CONSTANT, borderValue=0)
        eh &= scan
        ev &= scan
        eh = cv2.morphologyEx(eh, cv2.MORPH_CLOSE, np.ones((1, 9), np.uint8))
        ev = cv2.morphologyEx(ev, cv2.MORPH_CLOSE, np.ones((9, 1), np.uint8))
        k = 2 * LINE_TOL + 1
        self.eh = cv2.dilate(eh, np.ones((k, 1), np.uint8))
        self.ev = cv2.dilate(ev, np.ones((1, k), np.uint8))

        km = int(MAT_BLUR) | 1
        gm = cv2.GaussianBlur(gray, (km, km), 0).astype(np.float32)

        def local_sd(n):
            mu = cv2.blur(gm, (n, n))
            return np.sqrt(np.maximum(cv2.blur(gm * gm, (n, n)) - mu * mu, 0))
        hsv = cv2.cvtColor(cv2.medianBlur(col, 5), cv2.COLOR_BGR2HSV)
        hue, sat, val = hsv[..., 0], hsv[..., 1], hsv[..., 2]
        self.flat = local_sd(7) < 3.5
        self.pink = self.flat & (hue >= 3) & (hue <= 22) & (sat >= 30) & (sat <= 140) & (val >= 150)
        # Mat = what surrounds a pocket photo: flat pink mat, flat pale sleeve
        # or glare, flat dark cover.
        flat15 = local_sd(15) < 4
        mat = flat15 & (self.pink | ((sat < 40) & (val > 200)) | (val < 60))
        mat |= (val < COVER_V) & (sat < 60) & (local_sd(15) < COVER_SD)
        self.mat = mat
        self.plain = mat | (flat15 & (sat < 40))   # also flat grey: the scanner lid, the page
        self.score_ii = cv2.integral(np.where(mat, -MAT_PENALTY, 1.0))
        self.mat_ii = cv2.integral(mat.astype(np.float64))
        # Around a big print: mat, or the album page itself (tan paper more
        # saturated than an old sepia print).
        self.page = mat | ((hue >= 8) & (hue <= 22) & (sat >= PAGE_SAT) & (val >= 150))
        # Ribbed orange album paper: fine stripes, never flat close up, so
        # it isn't mat above; blurred over one stripe it is flat and saturated.
        n = max(int(STRIPE_IN * ppi), 3) | 1
        bl = cv2.blur(col, (n, n))
        bh = cv2.cvtColor(bl, cv2.COLOR_BGR2HSV)
        bg = cv2.cvtColor(bl, cv2.COLOR_BGR2GRAY).astype(np.float32)

        def sd(a, k):
            mu = cv2.blur(a, (k, k))
            return np.sqrt(np.maximum(cv2.blur(a * a, (k, k)) - mu * mu, 0))
        self.stripes = (sd(gray.astype(np.float32), n) > STRIPE_SD) & (sd(bg, n) < STRIPE_FLAT) & \
            (bh[..., 0] >= 8) & (bh[..., 0] <= 22) & (bh[..., 1] >= PAGE_SAT) & (bh[..., 2] >= 200)
        mat |= self.stripes
        self.mat = mat
        self.plain |= self.stripes
        self.score_ii = cv2.integral(np.where(mat, -MAT_PENALTY, 1.0))
        self.mat_ii = cv2.integral(mat.astype(np.float64))
        self.page |= self.stripes
        self.bright = val >= FADED_V
        self.page_ii = cv2.integral(self.page.astype(np.float64))
        # A print's white border, often yellowed to cream; pink mat is redder.
        white = (val > WHITE_V) & ((sat < WHITE_SAT) | (hue >= CREAM_HUE) & (hue <= 30) & (sat < 120))
        self.white_ii = cv2.integral(white.astype(np.float64))
        # Running sums along each line, so a side's support is two lookups.
        self.hcs = np.pad(np.cumsum(self.eh, axis=1, dtype=np.int32), ((0, 0), (1, 0)))
        self.vcs = np.pad(np.cumsum(self.ev, axis=0, dtype=np.int32), ((1, 0), (0, 0)))

        rows, cols = np.nonzero(self.region)
        self.blob = (float(cols.min()), float(cols.max()), float(rows.min()), float(rows.max()))
        x0, x1, y0, y1 = (int(v) for v in self.blob)
        minlen = LINE_MIN_IN * ppi
        self.ys = _line_positions(eh, y0, y1 + 1, x0, x1 + 1, minlen)
        self.xs = _line_positions(ev.T, x0, x1 + 1, y0, y1 + 1, minlen)
        self.band = max(int(0.12 * ppi), 3)
        l, r, t, b = self.blob
        mx, my = (r - l) * 0.1, (b - t) * 0.1
        self.hshingles = sum(self._hsup(y, l + mx, r - mx) >= 0.5 for y in self.ys)
        self.vshingles = sum(self._vsup(x, t + my, b - my) >= 0.5 for x in self.xs)
        self.axis = axis or ("h" if self.hshingles >= self.vshingles else "v")
        self.edge_ys, self.edge_xs = [], []

    def add_scan_edges(self):
        """Let the scan's own edge stand in for a photo's missing side, so a
        photo lying partly off the glass can still be cropped (and flagged).
        Only for a stack searched square to the scan: tilted, its edge isn't
        a straight row or column."""
        if abs(self.angle) > 1e-6:
            return
        H, W = self.region.shape
        on = self.region.copy()
        k = 2 * LINE_TOL + 1
        for y in (0, H - 1):
            if on[y].mean() > 0.2:
                self.eh[max(y - LINE_TOL, 0):y + LINE_TOL + 1] |= on[y].astype(np.uint8)
                self.edge_ys.append(y)
        for x in (0, W - 1):
            if on[:, x].mean() > 0.2:
                self.ev[:, max(x - LINE_TOL, 0):x + LINE_TOL + 1] |= on[:, x:x + 1].astype(np.uint8)
                self.edge_xs.append(x)
        self.hcs = np.pad(np.cumsum(self.eh, axis=1, dtype=np.int32), ((0, 0), (1, 0)))
        self.vcs = np.pad(np.cumsum(self.ev, axis=0, dtype=np.int32), ((1, 0), (0, 0)))

    @staticmethod
    def skew(small, contour, centre, angle):
        """Extra turn (degrees) that makes the stack's pocket edges straight.
        A blob filling the whole scan gives minAreaRect no angle to go on,
        and a border tilted more than LINE_TOL over its length breaks up
        into short runs that the line search misses."""
        g = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (3, 3), 0).astype(np.float32)
        inside = np.zeros(small.shape[:2], np.uint8)
        cv2.drawContours(inside, [contour], 0, 1, -1)
        inside = inside > 0
        eh = ((np.abs(cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)) / 4 > EDGE_T) & inside).astype(np.float32)
        ev = ((np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)) / 4 > EDGE_T) & inside).astype(np.float32)
        W, H = small.shape[1], small.shape[0]

        def sharpness(d):
            M = cv2.getRotationMatrix2D(centre, angle + d, 1.0)
            rows = cv2.warpAffine(eh, M, (W, H)).sum(axis=1)
            cols = cv2.warpAffine(ev, M, (W, H)).sum(axis=0)
            return float((rows ** 2).sum() + (cols ** 2).sum())
        coarse = max(np.arange(-SKEW_MAX, SKEW_MAX + 1e-6, 0.5), key=sharpness)
        return float(max(coarse + np.arange(-0.4, 0.41, 0.1), key=sharpness))

    def _hsup(self, y, xa, xb):
        y, xa, xb = int(y), int(xa), int(xb)
        return float(self.hcs[y, xb] - self.hcs[y, xa]) / (xb - xa) if xb > xa else 0.0

    def _vsup(self, x, ya, yb):
        x, ya, yb = int(x), int(ya), int(yb)
        return float(self.vcs[yb, x] - self.vcs[ya, x]) / (yb - ya) if yb > ya else 0.0

    def _mat_beside(self, a, b):
        return any(self.pink[s].mean() >= 0.25 or self.flat[s].mean() >= 0.8 for s in (a, b))

    def pocket_line_inside(self, l, r, t, b, both_ways=True, big=False):
        """Does a pocket boundary (a near-complete straight line with mat
        beside it) cross the box? Lines in the photo itself (door frames,
        shelves) seldom have flat mat along them. Unless `both_ways`, only
        lines running the same way as the stack's strips count: a door frame
        or tree trunk across them is part of a photo. A `big` print (an 8x10)
        is far bigger than any pocket: only a line with mat beside it counts,
        not porch steps or pillars that are merely long and straight."""
        mx, my, m, e = (r - l) * 0.1, (b - t) * 0.1, INNER_MARGIN_IN * self.ppi, self.band
        L, R, T, B = int(l), int(r), int(t), int(b)
        gap = SHINGLE_GAP_IN * self.ppi
        if self.axis == "h":
            near = [y for y in self.ys if t + m < y < b - m and self._hsup(y, l + mx, r - mx) >= SHINGLE_LINE]
        else:
            near = [x for x in self.xs if l + m < x < r - m and self._vsup(x, t + my, b - my) >= SHINGLE_LINE]
        if not big and any(q - p < gap for p, q in zip(near, near[1:])):
            return True   # pocket strips: edges stacked close like shingles
        h_ok = both_ways or self.axis == "h"
        v_ok = both_ways or self.axis == "v"
        for y in (self.ys if h_ok else ()):
            if t + m < y < b - m:
                s = self._hsup(y, l + mx, r - mx)
                if s >= CLEAN_LINE and not big or s >= POCKET_LINE and self._mat_beside(
                        (slice(y - e, y - 2), slice(L, R)), (slice(y + 2, y + e), slice(L, R))):
                    return True
        for x in (self.xs if v_ok else ()):
            if l + m < x < r - m:
                s = self._vsup(x, t + my, b - my)
                if s >= CLEAN_LINE and not big or s >= POCKET_LINE and self._mat_beside(
                        (slice(T, B), slice(x - e, x - 2)), (slice(T, B), slice(x + 2, x + e))):
                    return True
        return False

    def _outline_support(self):
        """Weakest of the blob's four sides: how much of it lies on a straight
        edge (searched within 0.1 in of the side)."""
        l, r, t, b = self.blob
        mx, my, d = (r - l) * 0.1, (b - t) * 0.1, int(0.1 * self.ppi)
        H, W = self.eh.shape

        def best(fn, at, limit, a, z):
            return max((fn(v, a, z) for v in range(max(int(at) - d, 0), min(int(at) + d, limit - 1))),
                       default=0.0)
        return min(best(self._hsup, t, H, l + mx, r - mx), best(self._hsup, b, H, l + mx, r - mx),
                   best(self._vsup, l, W, t + my, b - my), best(self._vsup, r, W, t + my, b - my))

    def is_stack(self, fill):
        """A single big print (an 8x10) is a filled rectangle with a straight
        edge all round. A pocket stack's outline is ragged on at least one
        side, and it has pocket edges inside, many of them parallel like
        shingles (each crossing at least half the blob)."""
        l, r, t, b = self.blob
        whole_page = (r - l) * (b - t) >= SINGLE_PRINT_MAX_FRAC * self.shape[0] * self.shape[1]
        if fill >= 0.9 and not whole_page and self._outline_support() >= SINGLE_PRINT_SIDES:
            return False
        if self.pocket_line_inside(*self.blob):
            return True
        return self.hshingles + self.vshingles >= STACK_SHINGLES

    def _sum(self, ii, l, r, t, b):
        l, r, t, b = int(l), int(r), int(t), int(b)
        return ii[b, r] - ii[t, r] - ii[b, l] + ii[t, l]

    def candidates(self):
        """(score, box, framed) for every rectangle that could be a fully visible
        photo at this angle: four supported sides, at most MAX_MAT_FRAC mat.
        Score: photo pixels minus penalised mat. Whether a pocket boundary
        crosses it is checked later, only for boxes that could win."""
        lo, hi = POCKET_MIN_IN * self.ppi, POCKET_MAX_IN * self.ppi
        flo = min(lo, FRAMED_MIN_IN * self.ppi)
        short_max = POCKET_SHORT_MAX_IN * self.ppi
        big_lo, big_hi = BIG_PRINT_MIN_IN * self.ppi, BIG_PRINT_MAX_IN * self.ppi
        xs, ys = np.array(sorted(self.xs + self.edge_xs), int), sorted(self.ys + self.edge_ys)
        H, W = self.mat.shape
        o1, o2 = max(int(FRAME_FROM_IN * self.ppi), 1), max(int(FRAME_TO_IN * self.ppi), 3)
        wi = self.white_ii

        def band(x0, x1, y0, y1):   # white fraction of [y0,y1) x [x0,x1), clipped
            x0, x1 = np.clip(x0, 0, W), np.clip(x1, 0, W)
            y0, y1 = np.clip(y0, 0, H), np.clip(y1, 0, H)
            area = np.maximum((x1 - x0) * (y1 - y0), 1)
            return (wi[y1, x1] - wi[y0, x1] - wi[y1, x0] + wi[y0, x0]) / area
        out = []
        for i, t in enumerate(ys):
            for b in ys[i + 1:]:
                if not flo <= b - t <= max(hi, big_hi):
                    continue
                m = (b - t) * 0.1
                ya, yb = int(t + m), int(b - m)
                vsup = (self.vcs[yb, xs] - self.vcs[ya, xs]) / max(yb - ya, 1)
                keep = vsup >= SIDE_SUPPORT
                sides, vsup = xs[keep], vsup[keep]
                if len(sides) < 2:
                    continue
                L, R = np.meshgrid(sides, sides, indexing="ij")
                VL, VR = np.meshgrid(vsup, vsup, indexing="ij")
                w, h = R - L, b - t
                pocket = (w >= flo) & (w <= hi) & (h <= hi) & (np.minimum(w, h) <= short_max)
                # A big print (an 8x10) mounted on an album page: far bigger
                # than a pocket photo, so its whole outline must be clean.
                big = (np.minimum(w, h) >= big_lo) & (np.maximum(w, h) <= big_hi) & \
                    (np.minimum(VL, VR) >= BIG_PRINT_SIDES)
                # A side on the scan's edge only ever stands in for a snapshot's.
                if t in self.edge_ys or b in self.edge_ys:
                    big[:] = False
                big &= ~np.isin(L, self.edge_xs) & ~np.isin(R, self.edge_xs)
                ok = pocket | big
                L, R, big = L[ok], R[ok], big[ok]
                mx = (R - L) * 0.1
                xa, xb = (L + mx).astype(int), (R - mx).astype(int)
                st = (self.hcs[t, xb] - self.hcs[t, xa]) / np.maximum(xb - xa, 1)
                sb = (self.hcs[b, xb] - self.hcs[b, xa]) / np.maximum(xb - xa, 1)
                big &= np.minimum(st, sb) >= BIG_PRINT_SIDES
                ok = (np.minimum(st, sb) >= SIDE_SUPPORT) & ((R - L <= hi) & (b - t <= hi) | big)
                L, R, big = L[ok], R[ok], big[ok]
                # A print with a white border all round (stuck on an album
                # page) may be smaller and may hold pale or pink areas; a
                # photo in a pocket has no such frame and keeps the strict rules.
                framed = np.minimum.reduce([
                    band(L, R, np.full_like(L, t - o2), np.full_like(L, t - o1)),
                    band(L, R, np.full_like(L, b + o1), np.full_like(L, b + o2)),
                    band(L - o2, L - o1, np.full_like(L, t), np.full_like(L, b)),
                    band(R + o1, R + o2, np.full_like(L, t), np.full_like(L, b))]) >= FRAME_MIN \
                    if len(L) else np.zeros(0, bool)
                sized = (R - L >= lo) & (b - t >= lo)
                ii = self.mat_ii
                mat = ii[b, R] - ii[t, R] - ii[b, L] + ii[t, L]
                area = (R - L) * (b - t)
                ok = ((sized & (mat <= MAX_MAT_FRAC * area)) | (framed & (mat <= FRAMED_MAX_MAT * area)) | \
                    (big & (mat <= BIG_PRINT_MAX_MAT * area)))
                L, R, framed, big = L[ok], R[ok], framed[ok], big[ok]
                sc = self.score_ii
                score = sc[b, R] - sc[t, R] - sc[b, L] + sc[t, L]
                # A big print's pale areas are mostly its own: count them
                # once against it (photo minus pale and page), not MAT_PENALTY times.
                pg = self.page_ii
                page = pg[b, R] - pg[t, R] - pg[b, L] + pg[t, L]
                score = np.where(big, (b - t) * (R - L) - 2 * page, score)
                out += [(float(v), (int(l), int(r), t, b), bool(f))
                        for v, l, r, f in zip(score, L, R, framed | big)]
        return out

    def to_page(self, box):
        """Straightened-frame box -> rotated rect in detection coordinates."""
        l, r, t, b = box
        c = cv2.invertAffineTransform(self.M) @ np.array([(l + r) / 2, (t + b) / 2, 1.0])
        return (float(c[0]), float(c[1])), (float(r - l), float(b - t)), self.angle

    def trim(self, box, framed=False):
        """Pull each side of `box` in past rows/columns that are mostly mat:
        a pocket edge found where the photo's own edge was too faint. A big
        print also loses edge strips that are almost all plain page (the tan
        paper beside it, which isn't always flat enough to count as mat)."""
        l, r, t, b = (int(v) for v in box)
        most, lim = TRIM_MAT_FRAC, int(TRIM_MAX_IN * self.ppi)
        plain = self.mat
        if min(r - l, b - t) >= BIG_PRINT_MIN_IN * self.ppi:
            # only a thin strip: a big print's own pale walls and skies
            # look like page too, and cutting them took people's heads off
            plain, most = self.page, BIG_PRINT_TRIM
            lim = int(BIG_PRINT_TRIM_IN * self.ppi)
        elif framed:
            # a print framed in white ends at its frame: pale walls and skies
            # along its edge are its own, only album paper is cut off
            plain = self.stripes
        cols = plain[t:b, l:r].mean(axis=0)
        rows = plain[t:b, l:r].mean(axis=1)

        def run(v):
            # furthest mostly-mat line within reach, if the band it cuts off
            # is at least half mat (a thin cover edge may lie outside it)
            v = v[:min(lim, len(v) // 4)]
            mean = np.cumsum(v) / np.arange(1, len(v) + 1)
            ok = np.nonzero((v >= most) & (mean >= 0.5))[0]
            return int(ok[-1]) + 1 if len(ok) else 0
        return l + run(cols), r - run(cols[::-1]), t + run(rows), b - run(rows[::-1])

    def pocket_line_across(self, rect, both_ways=True):
        """pocket_line_inside() for a rotated rect found at another angle."""
        c = self.M @ np.array([rect[0][0], rect[0][1], 1.0])
        (w, h), d = rect[1], 0.1 * self.ppi   # a little inside, for the tilt
        big = min(w, h) >= BIG_PRINT_MIN_IN * self.ppi
        return self.pocket_line_inside(c[0] - w / 2 + d, c[0] + w / 2 - d,
                                       c[1] - h / 2 + d, c[1] + h / 2 - d, both_ways, big)

    def _solid(self, c):
        """Has the region a solid core (a photo), not just a frame or strips?"""
        piece = np.zeros(self.region.shape, np.uint8)
        cv2.drawContours(piece, [c], 0, 1, -1)
        k = max(int(UNSURE_CORE_IN * self.ppi), 3)
        return bool(cv2.erode(piece, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))).any())

    def leftovers(self, taken):
        """Photo content in the stack outside `taken` (a mask, detection
        coordinates, of the photos found), as (rect, area, kind): "partly-off"
        where it reaches the scan's edge (a photo lying partly off the glass),
        "unsure" where a whole photo's worth was left (its edges weren't clear
        enough to crop). Thin pocket strips and the uncovered parts of photos
        tucked under others are ignored."""
        content = (self.region & ~self.plain).astype(np.uint8) * 255
        if self.stripes.mean() >= STRIPED_PAGE:
            # On ribbed paper everything but the paper is print: a print's
            # pale walls and skies count too, or a pale print would go
            # unreported. Paper faded where a print once lay is near white.
            k = max(int(STRIPE_IN * self.ppi), 3)
            paper = cv2.dilate(self.stripes.astype(np.uint8), np.ones((k, k), np.uint8)) > 0
            content = (self.region & ~paper & ~self.bright).astype(np.uint8) * 255
        pad = 2 * int(0.1 * self.ppi) + 1
        H, W = taken.shape
        taken = cv2.warpAffine(taken, self.M, (W, H), flags=cv2.INTER_NEAREST)
        content[cv2.dilate(taken, np.ones((pad, pad), np.uint8)) > 0] = 0
        k = max(int(0.4 * self.ppi), 3)
        content = cv2.morphologyEx(content, cv2.MORPH_OPEN, np.ones((k, k), np.uint8))
        cs, _ = cv2.findContours(content, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        out = []
        for c in cs:
            x, y, w, h = cv2.boundingRect(c)
            if cv2.contourArea(c) < LEFTOVER_MIN_IN2 * self.ppi ** 2 or \
                    min(w, h) < LEFTOVER_MIN_SIDE_IN * self.ppi:
                continue
            rect = self.to_page((x, x + w, y, y + h))
            if _touches_edge(rect, self.shape):
                out.append((rect, cv2.contourArea(c), "partly-off"))
            elif min(w, h) >= UNSURE_MIN_SIDE_IN * self.ppi and \
                    cv2.contourArea(c) >= UNSURE_MIN_FILL * w * h and self._solid(c):
                out.append((rect, cv2.contourArea(c), "unsure"))
        return out


def _pocket_photos(small, contour, ppi):
    """Photos in a pocket stack, or None if the blob isn't one. Each photo
    sits in its pocket at its own slight tilt, so the search runs at several
    angles around the stack's own and the best boxes from all of them win.
    Returns (rects, leftover (rect, area) pairs)."""
    base = _Stack(small, contour, ppi)
    if not base.is_stack(_fill(contour)):
        return None
    a0 = base.angle + _Stack.skew(small, contour, base.centre, base.angle)
    cands, stacks = [], []
    for a in sorted({round(float(v), 2) for v in
                     np.r_[base.angle, a0 + np.arange(-POCKET_TILT, POCKET_TILT + 1e-6, 0.5)]}):
        st = _Stack(small, contour, ppi, a, base.axis)
        st.add_scan_edges()
        stacks.append(st)
        cands += [(score, st, box, framed) for score, box, framed in st.candidates()]
    def at_edge(st, box):
        return box[2] in st.edge_ys or box[3] in st.edge_ys or \
            box[0] in st.edge_xs or box[1] in st.edge_xs
    rects, framed_ids, partial = [], set(), []
    # Whole photos first: a box running to the scan's edge only gets what's left.
    for _, st, box, framed in sorted(cands, key=lambda c: (at_edge(c[1], c[2]), -c[0])):
        rect = st.to_page(box)
        area = rect[1][0] * rect[1][1]
        if any(_shared(rect, other) > 0.03 * area for other in rects):
            continue
        # A pocket edge tilted against this box's angle can look too broken
        # to count; seen at its own angle it is straight.
        if any(o.pocket_line_across(rect, not framed) for o in stacks
               if abs(o.angle - rect[2]) <= CROSS_TILT + 1e-6):
            continue
        rects.append(rect)
        partial.append(at_edge(st, box))
        if framed:
            framed_ids.add(len(rects) - 1)
    rects = [_trim_rect(stacks, r, i in framed_ids) for i, r in enumerate(rects)]
    taken = np.zeros(small.shape[:2], np.uint8)
    for rect in rects:
        cv2.fillPoly(taken, [cv2.boxPoints(rect).astype(np.int32)], 1)
    return rects, base.leftovers(taken), partial


def _trim_rect(stacks, rect, framed=False):
    """Trim a chosen photo with the stack searched closest to its angle."""
    st = min(stacks, key=lambda o: abs(o.angle - rect[2]))
    c = st.M @ np.array([rect[0][0], rect[0][1], 1.0])
    (w, h) = rect[1]
    l, r, t, b = st.trim((c[0] - w / 2, c[0] + w / 2, c[1] - h / 2, c[1] + h / 2), framed)
    c2 = cv2.invertAffineTransform(st.M) @ np.array([(l + r) / 2, (t + b) / 2, 1.0])
    return (float(c2[0]), float(c2[1])), (float(r - l), float(b - t)), rect[2]


def _shared(r1, r2):
    """Area two rotated rects have in common."""
    kind, pts = cv2.rotatedRectangleIntersection(r1, r2)
    if kind == cv2.INTERSECT_NONE or pts is None or len(pts) < 3:
        return 0.0
    return cv2.contourArea(cv2.convexHull(pts))   # the points come unordered


def _touches_edge(rect, shape, margin=0.01):
    """Does the rotated rect reach within `margin` of the image border?"""
    pts = cv2.boxPoints(rect)
    h, w = shape[:2]
    return bool(pts[:, 0].min() < w * margin or pts[:, 1].min() < h * margin
                or pts[:, 0].max() > w * (1 - margin) or pts[:, 1].max() > h * (1 - margin))


def cut_off(rects, shape):
    """Indexes of photos that touch the scan's edge and are much smaller than
    the page's other photos, i.e. probably partly off the scanner."""
    areas = [r[1][0] * r[1][1] for r in rects]
    out = []
    for i, r in enumerate(rects):
        others = areas[:i] + areas[i + 1:]
        if others and _touches_edge(r, shape) and areas[i] < CUTOFF_RATIO * float(np.median(others)):
            out.append(i)
    return out


def _looks_like_photo_piece(hsv, c, shape):
    """Is this small blob at the scan's edge a piece of a photo, rather than a
    yellowed sleeve corner or a thin strip of the album page's edge?"""
    (_, _), (w, h), _ = cv2.minAreaRect(c)
    if min(w, h) < 0.015 * shape[1] or _fill(c) < 0.75:
        return False
    m = np.zeros(shape[:2], np.uint8)
    cv2.drawContours(m, [c], 0, 255, -1)
    sat, val = hsv[..., 1][m > 0], hsv[..., 2][m > 0]
    return bool(np.median(sat) >= 60 or np.median(val) <= 120)


def _overlap(r1, r2):
    ret, pts = cv2.rotatedRectangleIntersection(r1, r2)
    return cv2.contourArea(pts) if ret != cv2.INTERSECT_NONE and pts is not None else 0.0


def find_photos(img, missed=None, recovered=None, pocketed=None, partial=None):
    """Return rotated rectangles (cv2.minAreaRect) for each photo, in full-res coords.

    Blobs that aren't rectangular enough (a photo merged with the sleeve edge,
    or with pale sky/snow along a side) go through _recover(); very big blobs
    that turn out to be a flip album's pocket stack go through _Stack. If
    `recovered` / `pocketed` are lists, the indexes (in the returned order) of
    photos found those ways are stored in them, and in `partial` those of
    pocket photos cropped up to the scan's edge (probably partly off the glass). If `missed` is a list,
    photo-sized regions that still couldn't be extracted are appended as dicts
    (rect, kind, area_frac, fill) for reporting."""
    scale = DETECT_WIDTH / img.shape[1]
    small = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(cv2.medianBlur(small, 7), cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    mask = _mask(hsv)

    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    page_area = mask.shape[0] * mask.shape[1]
    good, fixed, lost, slivers, pockets, extra_missed, edge_cut = [], [], [], [], [], [], []
    for c in contours:
        area = cv2.contourArea(c)
        if area < MIN_AREA_FRAC * page_area:
            # A photo lying mostly off the scanner leaves a small piece at the
            # edge of the scan; report it rather than ignoring it.
            if area >= SLIVER_FRAC * page_area and _touches_edge(cv2.minAreaRect(c), mask.shape) \
                    and _looks_like_photo_piece(hsv, c, mask.shape):
                slivers.append(c)
            continue
        if area > STACK_MIN_FRAC * page_area:
            found = _pocket_photos(small, c, page_dpi * scale)
            # A big print lying partly off the glass has no straight edge on
            # that side, so it can pass for a stack; its inner lines (a door,
            # a jacket) never make a photo there. If the search found nothing
            # and the blob is a filled rectangle, it is one print after all.
            if found and not found[0] and _fill(c) >= SINGLE_PRINT_FILL:
                found = None
            if found:
                boxes, rest, part = found
                pockets.extend(boxes)
                edge_cut.extend(b for b, p in zip(boxes, part) if p)
                for r, a, kind in rest:
                    extra_missed.append((r, kind, a / page_area, 1.0))
                if not boxes:
                    extra_missed.append((cv2.minAreaRect(c), "stack", area / page_area, _fill(c)))
                continue
        if _fill(c) >= MIN_FILL:
            good.append(_trim_card(small, cv2.minAreaRect(c), page_dpi * scale))
            continue
        r = _recover(hsv, gray, c, page_area)
        if r:
            r = _trim_card(small, r, page_dpi * scale)
            fixed.append((r, c))
        else:
            lost.append(c)

    # A recovered photo must be photo-sized and must not overlap a photo found
    # normally; otherwise it probably swallowed its neighbours.
    for r, c in fixed:
        ra = r[1][0] * r[1][1]
        if ra > MAX_RECOVERED_FRAC * page_area or any(
                _overlap(r, o) > 0.05 * min(ra, o[1][0] * o[1][1]) for o in good):
            lost.append(c)
        else:
            good.append(r)
    good.extend(pockets)
    fixed_ids = {id(r) for r, _ in fixed}
    pocket_ids = {id(r) for r in pockets}
    partial_ids = {id(r) for r in edge_cut}

    def to_full(r):
        (cx, cy), (w, h), ang = r
        return (cx / scale, cy / scale), (w / scale, h / scale), ang

    row_tol = img.shape[0] * 0.05
    key = lambda r: (round(r[0][1] / row_tol), r[0][0])
    triples = sorted(((to_full(r), id(r) in fixed_ids, id(r) in pocket_ids, id(r) in partial_ids)
                      for r in good), key=lambda p: key(p[0]))
    rects = [r for r, _, _, _ in triples]
    if recovered is not None:
        recovered.extend(i for i, (_, was_fixed, _, _) in enumerate(triples) if was_fixed)
    if pocketed is not None:
        pocketed.extend(i for i, (_, _, in_pocket, _) in enumerate(triples) if in_pocket)
    if partial is not None:
        partial.extend(i for i, t in enumerate(triples) if t[3])
    if missed is not None:
        for kind, cs in (("irregular", lost), ("off-scanner", slivers)):
            for c in cs:
                missed.append({"rect": to_full(cv2.minAreaRect(c)), "kind": kind,
                               "area_frac": cv2.contourArea(c) / page_area, "fill": _fill(c)})
        for r, kind, frac, fill in extra_missed:
            missed.append({"rect": to_full(r), "kind": kind, "area_frac": frac, "fill": fill})
        missed.sort(key=lambda m: key(m["rect"]))
    return rects


def crop_rect(img, rect):
    """Cut out a rotated rectangle and return it straightened."""
    (cx, cy), (w, h), ang = rect
    # Keep the crop upright: minAreaRect may report the box turned by 90
    # degrees (angle near +/-90 with width and height swapped).
    while ang > 45:
        ang -= 90
        w, h = h, w
    while ang < -45:
        ang += 90
        w, h = h, w
    m = cv2.getRotationMatrix2D((cx, cy), ang, 1.0)
    rotated = cv2.warpAffine(img, m, (img.shape[1], img.shape[0]),
                             flags=cv2.INTER_CUBIC, borderValue=(255, 255, 255))
    inset = int(round(INSET_IN * page_dpi))
    x0 = int(round(cx - w / 2)) + inset
    y0 = int(round(cy - h / 2)) + inset
    x1 = int(round(cx + w / 2)) - inset
    y1 = int(round(cy + h / 2)) - inset
    return rotated[max(y0, 0):y1, max(x0, 0):x1]


# ---- turning sideways photos upright ----------------------------------------
# Photos are often stored sideways in an album. We try each quarter turn and
# keep the one where a face detector (OpenCV's YuNet, a small model that runs
# locally) finds upright faces. Photos without a clear face are left alone.
FACE_MODEL = Path(__file__).resolve().parent / "models" / "face_detection_yunet_2023mar.onnx"
FACE_SIZE = 960           # photos are shrunk to this long side for face finding
FACE_MIN_SCORE = 0.75     # ignore weaker face detections
TURN_MIN_SCORE = 0.80     # a turn needs a face at least this confident...
TURN_SURE_SCORE = 0.88    # ...and this confident if another turn also shows one
_TURNS = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180,
          270: cv2.ROTATE_90_COUNTERCLOCKWISE}
_face_detector = None


def _faces_upright_score(det, img):
    """Sum of confidences of faces that are upright in img."""
    s = FACE_SIZE / max(img.shape[:2])
    small = cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA) if s < 1 else img
    det.setInputSize((small.shape[1], small.shape[0]))
    _, faces = det.detect(small)
    total = 0.0
    for f in faces if faces is not None else ():
        if f[14] < FACE_MIN_SCORE:
            continue
        # Landmarks: right eye, left eye, nose, right and left mouth corner.
        # The detector also fires on faces turned well off upright, so check
        # the landmarks really are in upright order.
        reye, leye, nose = f[4:6], f[6:8], f[8:10]
        eyes, mouth = (reye + leye) / 2, (f[10:12] + f[12:14]) / 2
        down = mouth - eyes
        tilt = abs(np.degrees(np.arctan2(down[0], down[1])))
        if tilt < 35 and leye[0] > reye[0] and eyes[1] < nose[1] < mouth[1]:
            total += float(f[14])
    return total


def upright_turn(img):
    """Clockwise quarter turn (0, 90, 180 or 270) that makes the photo upright."""
    global _face_detector
    if _face_detector is None:
        if not FACE_MODEL.exists():
            print(f"(auto-rotate off: {FACE_MODEL} is missing)", flush=True)
            _face_detector = False
        else:
            try:   # OpenCV prints a harmless backend warning otherwise
                cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_ERROR)
            except AttributeError:
                pass
            _face_detector = cv2.FaceDetectorYN.create(str(FACE_MODEL), "", (320, 320),
                                                       0.5, 0.3, 5000)
    if not _face_detector:
        return 0
    # A photo that already has an upright face stays as it is. This keeps
    # mixed pages (e.g. a sheet of school portraits) from being turned.
    if _faces_upright_score(_face_detector, img) >= FACE_MIN_SCORE:
        return 0
    scores = {a: _faces_upright_score(_face_detector, cv2.rotate(img, r))
              for a, r in _TURNS.items()}
    best = max(scores, key=scores.get)
    runner_up = max(v for a, v in scores.items() if a != best)
    # Weak detections show up in wrong orientations too, so only turn when
    # the winning face is clearly convincing. Leaving a photo as scanned is
    # better than turning it the wrong way.
    if scores[best] >= TURN_SURE_SCORE or (scores[best] >= TURN_MIN_SCORE
                                           and runner_up < FACE_MIN_SCORE):
        return best
    return 0


def turn(img, angle):
    return img if angle == 0 else cv2.rotate(img, _TURNS[angle])


# ---- brightening dark photos ------------------------------------------------
# The scanner can't be adjusted, and old prints often come out dark. A photo
# whose typical (median) brightness is below DARK_MEDIAN has its black and
# white points set and its mid-tones lifted towards TARGET_MEDIAN, on the
# lightness channel only so colours stay as they are. The lift is capped so a
# real night photo isn't turned into daylight. Other photos are untouched.
DARK_MEDIAN = 0.40        # median lightness (0-1) below which a photo is "dark"
TARGET_MEDIAN = 0.45      # lift dark photos' median towards this
MIN_GAMMA = 0.55          # strongest lift allowed (gamma; 1 = none)


def brighten(img):
    """Return (image, True) with a dark photo brightened, or (img, False)."""
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    light = lab[..., 0].astype(np.float32) / 255
    if float(np.median(light)) >= DARK_MEDIAN:
        return img, False
    # Stretch only a squashed range: never move the black point above 6% or
    # the white point below 85%, so little detail is clipped.
    lo = min(float(np.percentile(light, 0.5)), 0.06)
    hi = max(float(np.percentile(light, 99.5)), 0.85)
    light = np.clip((light - lo) / (hi - lo), 0, 1)
    med = max(float(np.median(light)), 1e-3)
    if med < TARGET_MEDIAN:
        light **= max(np.log(TARGET_MEDIAN) / np.log(med), MIN_GAMMA)
    lab[..., 0] = np.clip(light * 255 + 0.5, 0, 255).astype(np.uint8)
    return cv2.cvtColor(lab, cv2.COLOR_LAB2BGR), True


def unused_name(folder: Path, stem: str, suffix: str) -> Path:
    """folder/stem+suffix, or stem-2, stem-3 ... if that name is taken."""
    p = folder / f"{stem}{suffix}"
    n = 2
    while p.exists():
        p = folder / f"{stem}-{n}{suffix}"
        n += 1
    return p


def scan_stamp(path: Path) -> str:
    """Scan time from the file's modification time, e.g. 2026-11-15_1527."""
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d_%H%M")


def gather(inputs):
    files = []
    for p in inputs:
        p = Path(p).expanduser()
        if p.is_dir():
            files += sorted(f for f in p.iterdir()
                            if f.suffix.lower() in EXTS and not f.name.startswith("."))
        elif p.suffix.lower() in EXTS:
            files.append(p)
    return files


def draw_boxes(img, rects, missed=(), cutoff=()):
    """Copy of the page with extracted photos boxed in red (numbered), cut-off
    photos in magenta (CUT OFF n) and missed regions in yellow (MISSED n)."""
    dbg = img.copy()
    font, scale, thick = cv2.FONT_HERSHEY_SIMPLEX, 3.0, 8

    def box(rect, colour, label):
        pts = cv2.boxPoints(rect).astype(np.int32)
        cv2.drawContours(dbg, [pts], 0, colour, 10)
        # Keep the label on the page even when the box starts above or left of it.
        x = max(pts[:, 0].min(), 0) + 20
        y = min(max(pts[:, 1].min(), 0) + 110, dbg.shape[0] - 30)
        cv2.putText(dbg, label, (int(x), int(y)), font, scale, (0, 0, 0), thick + 8)
        cv2.putText(dbg, label, (int(x), int(y)), font, scale, colour, thick)

    for i, r in enumerate(rects):
        if i in cutoff:
            box(r, (255, 0, 255), f"CUT OFF {i + 1}")
        else:
            box(r, (0, 0, 255), str(i + 1))
    for i, m in enumerate(missed, 1):
        box(m["rect"], (0, 200, 255), f"MISSED {i}")
    return dbg


def _where(rect, shape):
    """'top', 'middle' or 'bottom' (plus left/right if off-centre) of the page."""
    (cx, cy), _, _ = rect
    h, w = shape[:2]
    v = "top" if cy < h / 3 else "bottom" if cy > 2 * h / 3 else "middle"
    hz = " left" if cx < w / 3 else " right" if cx > 2 * w / 3 else ""
    return v + hz


def _upright_size(rect):
    """(width, height) of a rotated rect as it will look once straightened."""
    _, (w, h), ang = rect
    while ang > 45:
        ang -= 90
        w, h = h, w
    while ang < -45:
        ang += 90
        w, h = h, w
    return w, h


def _size_text(rect):
    w, h = _upright_size(rect)
    return f"{int(w)}x{int(h)} px, about {w / page_dpi:.1f} x {h / page_dpi:.1f} in"


def write_report(out: Path, stamp: str, source: str, kept_at: str, img=None,
                 rects=(), names=(), missed=(), cutoff=(), recovered=(), error=None,
                 pocketed=()):
    """Write <stamp>_PROBLEM.txt (and a marked-up page image) explaining a
    scan whose photos weren't all extracted cleanly. Returns the report path."""
    report = unused_name(out, f"{stamp}_PROBLEM", ".txt")
    boxes = None
    if img is not None:
        boxes = report.with_name(report.stem + "_boxes.jpg")
        cv2.imwrite(str(boxes), draw_boxes(img, rects, missed, cutoff),
                    [cv2.IMWRITE_JPEG_QUALITY, 80])

    lines = [
        "photoScanner: some photos on this scan were not extracted cleanly",
        "=" * 64,
        "",
        f"Scan file:     {source}",
        f"Scan kept at:  {kept_at}",
        f"Scanned:       {stamp[:10]} {stamp[11:13]}:{stamp[13:15]}",
        f"Checked:       {datetime.now():%Y-%m-%d %H:%M}",
    ]
    if boxes:
        lines.append(f"Marked-up page: {boxes.name}")
        lines.append("  (red = extracted, magenta = cut off, yellow = missed)")
    lines.append("")

    if error:
        lines += ["PROBLEM", f"  The scan couldn't be read: {error}",
                  "  It was probably still being written, or the file is damaged.",
                  "  It stays in the scans folder and is retried if it changes;",
                  "  otherwise scan the page again.", ""]
    else:
        lines.append(f"EXTRACTED WHOLE ({len(names) - len(cutoff)})")
        for i, (n, r) in enumerate(zip(names, rects)):
            if i in cutoff:
                continue
            note = "  (recovered: outline merged with sleeve or pale edge; check the crop)" \
                if i in recovered else \
                "  (found in a flip album's pocket stack; check the crop)" if i in pocketed else ""
            lines.append(f"  {n}  {_where(r, img.shape)}, {_size_text(r)}{note}")
        if len(names) == len(cutoff):
            lines.append("  none")
        lines.append("")

        if cutoff:
            lines.append(f"CUT OFF BY THE SCANNER EDGE ({len(cutoff)}), saved and uploaded: check them")
            for i in cutoff:
                lines.append(f"  {names[i]}  {_where(rects[i], img.shape)}, {_size_text(rects[i])}")
            lines += ["  These run to the edge of the scan, so part of each is probably",
                      "  missing (the photo was lying partly off the scanner glass).", ""]

        lines.append(f"MISSED ({len(missed)})")
        if not missed and not rects:
            lines += ["  No photo-sized region was found at all. The page may be",
                      "  blank, or every photo is black-and-white / very faded",
                      "  (detection relies on colour)."]
        elif not missed:
            lines.append("  none")
        for i, m in enumerate(missed, 1):
            r = m["rect"]
            lines.append(f"  {i}. {_where(r, img.shape)} of the page, {_size_text(r)} "
                         f"({m['area_frac'] * 100:.1f}% of the page)")
            if m.get("saved_as"):
                lines.append(f"     Roughly cropped anyway and uploaded as {m['saved_as']}:")
                lines.append("     check it, it may be cut short or take in its neighbours.")
            if m.get("kind") == "off-scanner":
                lines.append("     Only a small piece is on the scan, at its edge: the photo")
                lines.append("     was probably lying mostly off the scanner glass.")
            elif m.get("kind") == "partly-off":
                lines.append("     A photo in a flip album's pocket stack runs off the edge of")
                lines.append("     the scan: it was probably lying partly off the scanner glass.")
            elif m.get("kind") == "unsure":
                lines.append("     A photo in a flip album's pocket stack whose edges weren't")
                lines.append("     clear enough to crop it safely, so it was left out.")
            elif m.get("kind") == "stack":
                lines.append("     This looks like a flip album's stack of overlapping pockets,")
                lines.append("     but no fully visible photo with four clear edges was found")
                lines.append("     in it, so nothing was extracted from it.")
            else:
                lines.append(f"     Its outline only fills {m['fill'] * 100:.0f}% of its bounding "
                             f"box (a photo should fill {MIN_FILL * 100:.0f}%), and it")
                lines.append("     couldn't be straightened out. Often several small photos")
                lines.append("     overlapping in one slot, or a photo merged with the page edge.")
        lines.append("")

    lines += [
        "WHAT TO DO",
        "  - Rescan the page with the album page fully on the glass, slightly",
        "    away from the scanner's edges.",
        "  - Or crop the photo by hand from the scan above.",
        "  - To see the detection again:",
        f"      python3 split_photos.py \"{kept_at}\" --keep --debug -o /tmp/check",
        "",
        "This file and the marked-up image are not uploaded to Google Photos;",
        "delete them once you've dealt with the scan. The *_partial.jpg photos",
        "are uploaded: delete any you don't want from the album.",
    ]
    report.write_text("\n".join(lines) + "\n")
    return report


def process(f: Path, args, tmp: Path):
    """Split one scan into photos; move it to done/ unless --keep."""
    out = Path(args.out).expanduser() if args.out else f.parent / "photos"
    out.mkdir(parents=True, exist_ok=True)
    img = load_page(f, tmp)
    missed, recovered, pocketed, partial = [], [], [], []
    rects = find_photos(img, missed, recovered, pocketed, partial)
    cutoff = sorted(set(cut_off(rects, img.shape)) | set(partial))
    stamp = scan_stamp(f)
    names, turned, brightened = [], [], []
    # Photos that are probably partly off the glass, or whose edges weren't
    # clear, are cropped anyway (roughly, from the region found) and uploaded
    # with the rest, so they can be judged by eye; the report lists them.
    rough = [m for m in missed if m["kind"] in ROUGH_KINDS]
    for i, r in enumerate(list(rects) + [m["rect"] for m in rough]):
        dest = unused_name(out, f"{stamp}_{i + 1}" + ("_partial" if i in cutoff or i >= len(rects) else ""),
                           ".jpg")
        photo = crop_rect(img, r)
        angle = 0 if args.no_rotate else upright_turn(photo)
        if angle:
            turned.append(f"{dest.name} {angle}°")
        photo = turn(photo, angle)
        if not args.no_brighten:
            photo, lifted = brighten(photo)
            if lifted:
                brightened.append(dest.name)
        cv2.imwrite(str(dest), photo, [cv2.IMWRITE_JPEG_QUALITY, 95])
        if i < len(rects):
            names.append(dest.name)
        else:
            rough[i - len(rects)]["saved_as"] = dest.name
    if args.debug:
        cv2.imwrite(str(unused_name(out, f"{stamp}_boxes", ".jpg")),
                    draw_boxes(img, rects, missed, cutoff))
    moved, kept_at = "", f
    if args.keep:
        ledger_add(f)
    else:
        done = f.parent / "done"
        done.mkdir(exist_ok=True)
        target = unused_name(done, f.stem, f.suffix)
        shutil.move(str(f), str(target))
        moved, kept_at = f", moved to done/{target.name}", target
    extra = ", ".join(s for s in (f"{len(recovered)} recovered" if recovered else "",
                                  f"{len(pocketed)} from a pocket stack" if pocketed else "") if s)
    extra = f" ({extra})" if extra else ""
    print(f"{f.name}: {len(rects)} photo(s){extra} -> {', '.join(names) or 'none'}{moved}",
          flush=True)
    if rough:
        print(f"  roughly cropped: {', '.join(m['saved_as'] for m in rough)}", flush=True)
    if turned:
        print(f"  turned upright: {', '.join(turned)}", flush=True)
    if brightened:
        print(f"  brightened: {', '.join(brightened)}", flush=True)
    if missed or cutoff or not rects:
        report = write_report(out, stamp, f.name, str(kept_at), img, rects, names,
                              missed, cutoff, recovered, pocketed=pocketed)
        problems = [f"{len(cutoff)} cut off" if cutoff else "",
                    f"{len(missed)} missed" if missed else "",
                    "none found" if not rects and not missed else ""]
        print(f"  {', '.join(p for p in problems if p)}; see {report.name}", flush=True)


def report_unreadable(f: Path, args, error):
    """Write a problem report for a scan that couldn't be read at all."""
    out = Path(args.out).expanduser() if args.out else f.parent / "photos"
    out.mkdir(parents=True, exist_ok=True)
    try:
        stamp = scan_stamp(f)
    except OSError:
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    return write_report(out, stamp, f.name, str(f), error=str(error))


# With --keep, scans stay in place, so remember which ones were split in a
# small ledger file next to them (name, size and modification time).
LEDGER = ".split_photos_done"


def _ledger_key(f: Path) -> str:
    st = f.stat()
    return f"{f.name}\t{st.st_size}\t{int(st.st_mtime)}"


def ledger_has(f: Path) -> bool:
    ledger = f.parent / LEDGER
    return ledger.exists() and _ledger_key(f) in ledger.read_text().splitlines()


def ledger_add(f: Path):
    with open(f.parent / LEDGER, "a") as fh:
        fh.write(_ledger_key(f) + "\n")


def pending(inputs, keep):
    """Scans that still need splitting."""
    files = gather(inputs)
    return [f for f in files if not (keep and ledger_has(f))]


def out_dirs(args):
    """Folders the photos are written to."""
    if args.out:
        return [Path(args.out).expanduser()]
    dirs = []
    for p in args.inputs:
        p = Path(p).expanduser()
        d = (p if p.is_dir() else p.parent) / "photos"
        if d not in dirs:
            dirs.append(d)
    return dirs


def upload(args):
    """Upload any photos not yet in Google Photos. Raises on failure."""
    import google_photos
    for d in out_dirs(args):
        if d.is_dir():
            google_photos.upload_pending(d, args.album)


class Uploader:
    """Upload in watch mode, backing off after failures and printing each
    distinct error only once so the log doesn't fill up."""
    RETRY = [30, 60, 300, 900]

    def __init__(self, args):
        self.args, self.next_try, self.fails, self.last_err = args, 0.0, 0, None

    def tick(self):
        if not self.args.upload or time.time() < self.next_try:
            return
        try:
            upload(self.args)
            if self.last_err:
                print("Google Photos upload working again.", flush=True)
            self.fails, self.last_err, self.next_try = 0, None, 0.0
        except Exception as e:
            msg = str(e)
            if msg != self.last_err:
                print(f"Google Photos upload failed: {msg}", flush=True)
            self.last_err = msg
            self.next_try = time.time() + self.RETRY[min(self.fails, len(self.RETRY) - 1)]
            self.fails += 1


def watch(args, tmp: Path):
    """Keep checking the folder; split each new scan once it has finished
    arriving (same size and time on two checks in a row)."""
    last_seen = {}   # path -> (size, mtime) at previous check
    failed = {}      # path -> (size, mtime) when it last failed
    reports = {}     # path -> problem report written for an unreadable scan
    uploader = Uploader(args)
    where = ", ".join(str(Path(p).expanduser()) for p in args.inputs)
    extra = f', uploading to Google Photos album "{args.album}"' if args.upload else ""
    print(f"Watching {where} every {args.interval:g}s{extra}. Press Ctrl-C to stop.",
          flush=True)
    while True:
        uploader.tick()
        current = {}
        for f in pending(args.inputs, args.keep):
            try:
                st = f.stat()
            except FileNotFoundError:
                continue
            current[f] = (st.st_size, st.st_mtime)
        for f, sig in current.items():
            if sig[0] == 0 or last_seen.get(f) != sig or failed.get(f) == sig:
                continue  # empty, still being written, or already failed as-is
            try:
                process(f, args, tmp)
                failed.pop(f, None)
                stale = reports.pop(f, None)   # it worked after all
                if stale:
                    stale.unlink(missing_ok=True)
            except Exception as e:  # keep watching even if one scan is bad
                failed[f] = sig
                print(f"{f.name}: could not split ({e}); will retry if it changes",
                      flush=True)
                if f not in reports:
                    try:
                        reports[f] = report_unreadable(f, args, e)
                    except Exception:
                        pass
        last_seen = current
        time.sleep(args.interval)


AGENT_LABEL = "com.photoscanner.watch"
AGENT_PLIST = Path.home() / "Library/LaunchAgents" / f"{AGENT_LABEL}.plist"
AGENT_LOG = Path.home() / "Library/Logs/photoScanner.log"


def _launchctl(*cmd):
    return subprocess.run(["launchctl", *cmd], capture_output=True, text=True)


def install_agent(args):
    """Install a macOS LaunchAgent that runs --watch at login and keeps it running."""
    import plistlib
    if sys.platform != "darwin":
        sys.exit("--install is for macOS. On Linux, run --watch from a systemd user service.")
    prog = [sys.executable, "-u", str(Path(__file__).resolve()),
            *[str(Path(p).expanduser().resolve()) for p in args.inputs],
            "--watch", "--interval", f"{args.interval:g}"]
    if args.out:
        prog += ["-o", str(Path(args.out).expanduser().resolve())]
    if args.keep:
        prog.append("--keep")
    if args.debug:
        prog.append("--debug")
    if args.no_rotate:
        prog.append("--no-rotate")
    if args.no_brighten:
        prog.append("--no-brighten")
    if args.upload:
        prog += ["--upload", "--album", args.album]
    # launchd starts with a bare PATH; include Homebrew so ImageMagick and
    # Ghostscript are found.
    path = ":".join(["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
                     "/usr/sbin", "/sbin"])
    plist = {
        "Label": AGENT_LABEL,
        "ProgramArguments": prog,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "EnvironmentVariables": {"PATH": path},
        "StandardOutPath": str(AGENT_LOG),
        "StandardErrorPath": str(AGENT_LOG),
    }
    AGENT_PLIST.parent.mkdir(parents=True, exist_ok=True)
    AGENT_LOG.parent.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    # Replace any old one. bootout returns before the old watcher has fully
    # stopped, and bootstrapping too soon fails with "Input/output error".
    _launchctl("bootout", f"{domain}/{AGENT_LABEL}")
    for _ in range(50):
        if _launchctl("print", f"{domain}/{AGENT_LABEL}").returncode != 0:
            break
        time.sleep(0.2)
    with open(AGENT_PLIST, "wb") as fh:
        plistlib.dump(plist, fh)
    res = _launchctl("bootstrap", domain, str(AGENT_PLIST))
    for _ in range(4):           # still racing on a slow machine: retry briefly
        if res.returncode == 0:
            break
        time.sleep(1)
        res = _launchctl("bootstrap", domain, str(AGENT_PLIST))
    if res.returncode != 0:
        sys.exit(f"launchctl could not start it: {res.stderr.strip()}")
    print(f"Installed. Watching {', '.join(prog[3:3 + len(args.inputs)])} "
          f"now and at every login.\nLog: {AGENT_LOG}\n"
          f"Stop and remove with: python3 {Path(__file__).name} --uninstall")


def uninstall_agent():
    _launchctl("bootout", f"gui/{os.getuid()}/{AGENT_LABEL}")
    if AGENT_PLIST.exists():
        AGENT_PLIST.unlink()
        print("Uninstalled; the watcher is stopped and won't start at login.")
    else:
        print("Nothing installed.")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("inputs", nargs="*", default=["~/scans"])
    ap.add_argument("-o", "--out", help="output folder (default: <input folder>/photos)")
    ap.add_argument("--debug", action="store_true",
                    help="also save <name>_boxes.jpg showing what was detected")
    ap.add_argument("--keep", action="store_true",
                    help="don't move split scans into done/ (a ledger file "
                         "remembers which were split)")
    ap.add_argument("--no-rotate", action="store_true",
                    help="don't turn sideways photos upright")
    ap.add_argument("--no-brighten", action="store_true",
                    help="don't brighten dark photos")
    ap.add_argument("--watch", action="store_true",
                    help="keep running and split new scans as they arrive")
    ap.add_argument("--interval", type=float, default=5,
                    help="seconds between checks in --watch mode (default 5)")
    ap.add_argument("--install", action="store_true",
                    help="macOS: run --watch in the background now and at every login")
    ap.add_argument("--uninstall", action="store_true",
                    help="macOS: stop and remove the background watcher")
    ap.add_argument("--upload", action="store_true",
                    help="also upload new photos to Google Photos")
    ap.add_argument("--album", default="Photo Album Scans",
                    help='Google Photos album to upload into (default "Photo Album Scans")')
    ap.add_argument("--photos-login", action="store_true",
                    help="sign in to Google Photos (once, in your browser)")
    args = ap.parse_args()

    if args.photos_login:
        import google_photos
        return google_photos.login()
    if args.uninstall:
        return uninstall_agent()
    if args.install:
        if args.upload:
            import google_photos
            google_photos.credentials()   # fail now, not in the background
        return install_agent(args)

    with tempfile.TemporaryDirectory() as tmp:
        if args.watch:
            try:
                watch(args, Path(tmp))
            except KeyboardInterrupt:
                print("\nStopped watching.")
            return
        files = pending(args.inputs, args.keep)
        if not files:
            print("No new scans found.")
        for f in files:
            try:
                process(f, args, Path(tmp))
            except Exception as e:
                print(f"{f.name}: could not split ({e})")
                try:
                    print(f"  see {report_unreadable(f, args, e).name}")
                except Exception:
                    pass
        if args.upload:
            try:
                upload(args)
            except Exception as e:
                sys.exit(f"Google Photos upload failed: {e}")


if __name__ == "__main__":
    main()
