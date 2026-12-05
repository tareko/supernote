#!/usr/bin/env python3
"""snview.py — a local viewer for Ratta Supernote `.note` and `.mark` files.

    python3 snview.py 20261202_Outline.note "healthcare under siege in Gaza.pdf.mark"

Starts a small web server on 127.0.0.1 (default port 8765), prints the URL and
opens your browser.  Notebook pages are decoded directly; a `.mark` file is drawn
on top of the PDF it belongs to (the sibling file with the `.mark` suffix removed),
using the coordinate transform recovered from the file itself.

    python3 snview.py --export out/ FILE...      # just write PNGs, no server
    python3 snview.py --no-browser FILE...       # start server, don't open a browser

Requirements: python3 + numpy; for `.mark`/PDF pages also `pdftoppm`
(poppler-utils) or `mutool` (mupdf-tools).  Nothing else.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import webbrowser
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import snformat  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")

# highlight tints by colorType (empirical: the tablet writes 0 for yellow)
HIGHLIGHT_COLORS = {
    0: (255, 226, 92),
    1: (120, 220, 130),
    2: (120, 190, 255),
    3: (255, 150, 190),
    4: (255, 180, 100),
}
HIGHLIGHT_ALPHA = 0.42


# ---- PDF rasterising -------------------------------------------------------

def _parse_pnm(data: bytes) -> np.ndarray:
    """Minimal PGM/PPM (P5/P6) reader — pdftoppm and mutool both emit these."""
    if not data[:2] in (b"P5", b"P6"):
        raise RuntimeError("rasteriser did not produce a PGM/PPM image")
    channels = 1 if data[:2] == b"P5" else 3
    fields, pos = [], 2
    while len(fields) < 3:
        while pos < len(data) and data[pos:pos + 1].isspace():
            pos += 1
        if data[pos:pos + 1] == b"#":
            pos = data.index(b"\n", pos) + 1
            continue
        start = pos
        while pos < len(data) and not data[pos:pos + 1].isspace():
            pos += 1
        fields.append(int(data[start:pos]))
    pos += 1                                    # single whitespace after maxval
    width, height, _maxval = fields
    buf = np.frombuffer(data, dtype=np.uint8, count=width * height * channels, offset=pos)
    image = buf.reshape(height, width) if channels == 1 else buf.reshape(height, width, channels)
    return image.copy()


def _pdf_page_sizes(path: str) -> list[tuple[float, float]] | None:
    """Page sizes in PDF points, via `mutool pages` (MediaBox, quotes optional)."""
    mutool = shutil.which("mutool")
    if not mutool:
        return None
    try:
        out = subprocess.run([mutool, "pages", path], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    sizes: dict[int, tuple[float, float]] = {}
    for block in re.finditer(r'<page[^>]*pagenum="(\d+)"(.*?)</page>', out.stdout, re.S):
        page_no = int(block.group(1))
        box = re.search(r"<MediaBox([^>]*)>", block.group(2))
        if not box:
            continue
        attrs = dict(re.findall(r'([lbrt])=["\']?([-\d.]+)', box.group(1)))
        try:
            sizes[page_no] = (float(attrs["r"]) - float(attrs.get("l", 0)),
                              float(attrs["t"]) - float(attrs.get("b", 0)))
        except (KeyError, ValueError):
            continue
    return [sizes[n] for n in sorted(sizes)] or None


def render_pdf_page(path: str, page_number: int, target_width: int, page_pt_width: float | None) -> np.ndarray:
    """Rasterise one PDF page: (H,W) or (H,W,3) uint8."""
    pdftoppm = shutil.which("pdftoppm")
    if pdftoppm:
        fd, stem = tempfile.mkstemp(prefix="snview-")
        os.close(fd)
        os.unlink(stem)
        cmd = [pdftoppm, "-gray", "-singlefile",
               "-f", str(page_number), "-l", str(page_number),
               "-scale-to-x", str(target_width), "-scale-to-y", "-1",
               path, stem]
        try:
            out = subprocess.run(cmd, capture_output=True, timeout=180)
        finally:
            pass
        produced = stem + ".pgm"
        if out.returncode != 0 or not os.path.exists(produced):
            if os.path.exists(produced):
                os.unlink(produced)
            raise RuntimeError(f"pdftoppm failed: {out.stderr.decode('utf-8', 'replace')[:200]}")
        try:
            return _parse_pnm(open(produced, "rb").read())
        finally:
            os.unlink(produced)

    mutool = shutil.which("mutool")
    if mutool and page_pt_width:
        resolution = 72.0 * target_width / page_pt_width
        out = subprocess.run(
            [mutool, "draw", "-F", "pgm", "-o", "-", "-r", f"{resolution:.3f}", path, str(page_number)],
            capture_output=True, timeout=180)
        if out.returncode == 0 and out.stdout:
            return _parse_pnm(out.stdout)
        raise RuntimeError(f"mutool failed: {out.stderr.decode('utf-8', 'replace')[:200]}")
    raise RuntimeError("cannot rasterise PDF pages: install poppler-utils (pdftoppm) or mupdf-tools (mutool)")


def downscale(image: np.ndarray, width: int) -> np.ndarray:
    """Block-average downscale to `width` columns (keeps output sharp-ish, no deps)."""
    h, w = image.shape[:2]
    if width >= w:
        return image
    factor = w // width
    if factor < 2:
        return image
    new_h = h - h % factor
    new_w = w - w % factor
    cropped = image[:new_h, :new_w]
    blocks = cropped.reshape(new_h // factor, factor, new_w // factor, factor, *image.shape[2:])
    return blocks.mean(axis=(1, 3)).astype(np.uint8)


# ---- document model --------------------------------------------------------

class Document:
    """One input file: a notebook, an annotated PDF, or a bare PDF."""

    def __init__(self, path: str, notebook: snformat.Notebook | None = None,
                 pdf_path: str | None = None):
        self.path = path
        self.name = os.path.basename(path)
        self.nb = notebook
        self.pdf_path = pdf_path
        self._sizes: list[tuple[float, float]] | None = None
        self._sizes_loaded = False
        self._cache: dict[int, np.ndarray] = {}
        self._lock = threading.Lock()
        if self.nb is None and pdf_path:
            self.nb = None
        if self.pdf_path and os.path.exists(self.pdf_path):
            self.pdf_pages = self._count_pdf_pages()
        else:
            self.pdf_path = None
            self.pdf_pages = 0

    # -- pages ---------------------------------------------------------

    def _count_pdf_pages(self) -> int:
        sizes = self.pdf_sizes()
        if sizes:
            return len(sizes)
        pdfinfo = shutil.which("pdfinfo")
        if pdfinfo:
            out = subprocess.run([pdfinfo, self.pdf_path], capture_output=True, text=True, timeout=60)
            for line in out.stdout.splitlines():
                if line.startswith("Pages:"):
                    return int(line.split()[1])
        return 0

    def pdf_sizes(self) -> list[tuple[float, float]] | None:
        if not self._sizes_loaded:
            self._sizes_loaded = True
            if self.pdf_path:
                self._sizes = _pdf_page_sizes(self.pdf_path)
        return self._sizes

    @property
    def page_count(self) -> int:
        if self.pdf_pages:
            if self.nb is None:
                return self.pdf_pages
            return max(self.pdf_pages, max((p.number for p in self.nb.pages), default=0))
        return len(self.nb.pages) if self.nb else 0

    @property
    def kind(self) -> str:
        if self.nb is not None and self.nb.type == "note":
            return "notebook"
        if self.nb is not None and self.pdf_path:
            return "annotated-pdf"
        if self.nb is not None:
            return "marks"
        return "pdf"

    def meta(self) -> dict:
        nb = self.nb
        return {
            "name": self.name,
            "kind": self.kind,
            "pages": self.page_count,
            "pdf": os.path.basename(self.pdf_path) if self.pdf_path else None,
            "width": nb.width if nb else None,
            "height": nb.height if nb else None,
            "signature": nb.signature if nb else None,
            "highlights": (sum(len(v) for v in nb.annotations.values())
                           if nb is not None and nb.annotations else 0),
            "inkPages": [p.number for p in nb.pages] if nb is not None and nb.type == "mark" else [],
        }

    # -- rendering -----------------------------------------------------

    def page_image(self, index: int, show_hl: bool = True, show_ink: bool = True) -> np.ndarray:
        """Composite one page -> uint8 array.

        A `.note` page is drawn at its own size.  A `.mark` page is drawn in the
        device's pixel space (1920x2560), i.e. what the tablet showed: the PDF page
        fitted the way the device fitted it, with margins, then ink 1:1 and the
        highlight boxes on top.  Ink in the margins therefore survives.
        """
        nb = self.nb
        if nb is not None and nb.type == "note":
            return snformat.to_rgb(nb.render_page(index))

        if nb is None or not self.pdf_path:          # bare PDF, or .mark alone
            if self.pdf_path:
                base = self._pdf_raster(index, nb.width if nb else None)
                return snformat.to_rgb(base)
            return np.full((nb.height, nb.width, 3), 255, np.uint8)

        sizes = self.pdf_sizes() or []
        pdf_w_pt, pdf_h_pt = sizes[index] if index < len(sizes) else (nb.width, nb.height)

        # PDF points -> device pixels for this page (fitted from its highlights)
        scale, dx, dy = nb.pdf_transform(index)
        if scale is None:                            # no highlights: fit width, centre
            scale, dx, dy = nb.pdf_fit(pdf_w_pt, pdf_h_pt)

        canvas = np.full((nb.height, nb.width, 3), 255, np.uint8)

        # rasterise at exactly the size the device gave the page -> no resampling
        target_w = max(1, int(round(pdf_w_pt * scale)))
        base = self._pdf_raster(index, target_w)
        px = int(round(dx))
        py = int(round(dy))
        x0, y0 = max(0, px), max(0, py)
        x1 = min(canvas.shape[1], px + base.shape[1])
        y1 = min(canvas.shape[0], py + base.shape[0])
        if x1 > x0 and y1 > y0:
            canvas[y0:y1, x0:x1] = snformat.to_rgb(base)[y0 - py:y1 - py, x0 - px:x1 - px]

        if show_hl and nb.annotations:
            for hl in nb.highlights(index):
                self._paint_highlight(canvas, hl, scale, dx, dy)

        if show_ink:
            mark_index = next((j for j, p in enumerate(nb.pages) if p.number == index + 1), None)
            if mark_index is not None:               # PAGE<n> is the PDF page number
                put_ink(canvas, nb.render_ink(mark_index), scale)
        return canvas

    def _pdf_raster(self, index: int, target_width: int | None) -> np.ndarray:
        """Rasterise PDF page `index` (cached), at `target_width` px if given."""
        sizes = self.pdf_sizes() or []
        pt_w = sizes[index][0] if index < len(sizes) else None
        width = target_width or (self.nb.width if self.nb else 1400)
        key = ("pdf", index, width)
        with self._lock:
            cached = self._cache.get(key)
        if cached is None:
            cached = render_pdf_page(self.pdf_path, index + 1, width, pt_w)
            with self._lock:
                if len(self._cache) > 8:
                    self._cache.clear()
                self._cache[key] = cached
        return cached

    @staticmethod
    def _paint_highlight(canvas: np.ndarray, hl: dict, scale: float, dx: float, dy: float) -> None:
        """Tint one highlight rectangle (PDF points -> device pixels) in place."""
        x0 = int(hl["x0"] * scale + dx)
        x1 = int(hl["x1"] * scale + dx)
        y0 = int(hl["y0"] * scale + dy)
        y1 = int(hl["y1"] * scale + dy)
        x0, x1 = max(0, x0), min(canvas.shape[1], max(0, x1))
        y0, y1 = max(0, y0), min(canvas.shape[0], max(0, y1))
        if x1 <= x0 or y1 <= y0:
            return
        tint = np.array(HIGHLIGHT_COLORS.get(hl["color"], HIGHLIGHT_COLORS[0]), np.float32)
        if hl["type"] in (1, 2):                     # underline / strikethrough
            band = max(2, (y1 - y0) // 8)
            yy0 = y0 if hl["type"] == 2 else max(y0, y1 - band)
            yy1 = min(yy0 + band, y1)
            region = canvas[yy0:yy1, x0:x1].astype(np.float32)
            canvas[yy0:yy1, x0:x1] = (region * 0.25 + tint * 0.75).astype(np.uint8)
        else:
            region = canvas[y0:y1, x0:x1].astype(np.float32)
            canvas[y0:y1, x0:x1] = (region * (1 - HIGHLIGHT_ALPHA) + tint * HIGHLIGHT_ALPHA).astype(np.uint8)


def put_ink(canvas: np.ndarray, ink: np.ndarray, scale: float) -> None:
    """Draw the transparent ink layer onto a device-space canvas, 1:1.

    `canvas` is in the same pixel space the ink layer was recorded in, so the only
    possible mismatch is the fitted scale (ink px per device px), normally 1.0.
    """
    if ink.shape[:2] != canvas.shape[:2]:
        h, w = canvas.shape[:2]
        ink_h, ink_w = ink.shape[:2]
        ys = np.clip((np.arange(h) * ink_h / h).astype(np.int64), 0, ink_h - 1)
        xs = np.clip((np.arange(w) * ink_w / w).astype(np.int64), 0, ink_w - 1)
        ink = ink[ys][:, xs]
    mask = ink[..., 3] > 0
    canvas[mask] = ink[..., :3][mask]


def open_document(path: str) -> Document:
    """Pick the right document model for a path.

    The type is detected from the magic bytes, so this works for real files
    (``Doc.pdf.mark``, ``MyNotes.note``) and for extensionless fixtures named
    like ``sample-note`` / ``sample-mark`` / ``sample-pdf``.  A ``.mark`` is
    paired with the PDF it annotates: the same name minus ``.mark``, then the
    common fixture variants (``<stem>.pdf``, ``<stem>-pdf``).
    """
    with open(path, "rb") as fh:
        head = fh.read(4)
    if head not in (b"note", b"mark", b"%PDF"):
        raise SystemExit(f"{path}: not a .note/.mark/.pdf file")

    def strip_suffix(name: str) -> str:
        stem = re.sub(r"\.(mark|note|pdf)$", "", name)
        return re.sub(r"-(mark|note|pdf)$", "", stem)

    directory = os.path.dirname(path)

    def sibling(stem: str) -> str | None:
        for name in (stem, stem + ".pdf", stem + "-pdf"):
            cand = os.path.join(directory, name)
            if os.path.exists(cand):
                return cand
        return None

    if head == b"note":
        # a notebook stands on its own — no companion PDF
        return Document(path, notebook=snformat.load(path))

    if head == b"mark":
        return Document(path, notebook=snformat.load(path),
                        pdf_path=sibling(strip_suffix(os.path.basename(path))))

    mark = None
    for cand in (path + ".mark",
                 os.path.join(directory, strip_suffix(os.path.basename(path)) + "-mark")):
        if os.path.exists(cand):
            mark = cand
            break
    nb = snformat.load(mark) if mark else None
    return Document(mark if nb else path, notebook=nb, pdf_path=path)


def fit_for_thumbnail(image: np.ndarray, size: int) -> np.ndarray:
    """Downscale so the longest side is `size` px (box average, numpy only)."""
    h, w = image.shape[:2]
    scale = size / max(h, w)
    if scale >= 1:
        return image
    target_w, target_h = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    factor = max(1, int(min(w / target_w, h / target_h)))
    if factor > 1:
        ch, cw = h - h % factor, w - w % factor
        blocks = image[:ch, :cw].reshape(ch // factor, factor, cw // factor, factor,
                                        *image.shape[2:])
        image = blocks.mean(axis=(1, 3)).astype(np.uint8)
    h, w = image.shape[:2]
    if (h, w) != (target_h, target_w):
        ys = np.clip((np.arange(target_h) * h / target_h).astype(np.int64), 0, h - 1)
        xs = np.clip((np.arange(target_w) * w / target_w).astype(np.int64), 0, w - 1)
        image = image[ys][:, xs]
    return image


def scale_to_width(image: np.ndarray, width: int) -> np.ndarray:
    """Downscale to exactly `width` px wide, keeping the aspect (box average)."""
    h, w = image.shape[:2]
    if width >= w:
        return image
    target_h = max(1, int(round(h * width / w)))
    factor = max(1, int(min(w / width, h / target_h)))
    if factor > 1:
        ch, cw = h - h % factor, w - w % factor
        blocks = image[:ch, :cw].reshape(ch // factor, factor, cw // factor, factor,
                                        *image.shape[2:])
        image = blocks.mean(axis=(1, 3)).astype(np.uint8)
    h, w = image.shape[:2]
    if (w, h) != (width, target_h):
        ys = np.clip((np.arange(target_h) * h / target_h).astype(np.int64), 0, h - 1)
        xs = np.clip((np.arange(width) * w / width).astype(np.int64), 0, w - 1)
        image = image[ys][:, xs]
    return image


def page_geometry(doc: Document) -> tuple[int, int, int]:
    """(pages, width_px, height_px) — device pixels for .note/.mark, else PDF size."""
    pages = doc.page_count
    if doc.nb is not None:
        return pages, doc.nb.width, doc.nb.height
    sizes = doc.pdf_sizes() or []
    if sizes:
        pt_w, pt_h = sizes[0]
        return pages, int(round(pt_w * DPI / 72.0)), int(round(pt_h * DPI / 72.0))
    return pages, 1920, 2560


def make_thumbnail(in_path: str, out_path: str, size: str) -> None:
    """Write a page-1 thumbnail, as called by the freedesktop thumbnailer spec."""
    doc = open_document(in_path)
    if not doc.page_count:
        raise SystemExit(f"{in_path}: no pages")
    image = fit_for_thumbnail(doc.page_image(0), int(size))
    with open(out_path, "wb") as fh:
        fh.write(snformat.png_bytes(image))
    print(f"thumbnail {out_path} {image.shape[1]}x{image.shape[0]} from {os.path.basename(in_path)}")


DPI = 232.3                     # 1920 px across an A4 width


def pdf_bytes(pages: list[np.ndarray]) -> bytes:
    """Build a minimal, lossless PDF: one Flate-compressed grayscale image per page.

    Written by hand (no reportlab/pillow): text stays pixel-exact, which matters for
    ink and fine print.  Page size follows the device resolution.
    """
    out = bytearray()
    offsets: dict[int, int] = {}

    def obj(number: int, body: bytes) -> None:
        offsets[number] = len(out)
        out.extend(f"{number} 0 obj\n".encode())
        out.extend(body)
        out.extend(b"\nendobj\n")

    n_pages = len(pages)
    kids = " ".join(f"{3 + 3 * i} 0 R" for i in range(n_pages))
    out.extend(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    obj(1, f"<< /Type /Catalog /Pages 2 0 R >>".encode())
    obj(2, f"<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>".encode())

    for i, image in enumerate(pages):
        if image.ndim == 3:
            image = image[..., 0]
        h, w = image.shape[:2]
        pt_w = w * 72.0 / DPI
        pt_h = h * 72.0 / DPI
        data = zlib.compress(np.ascontiguousarray(image).tobytes(), 6)
        content = f"q\n{pt_w:.3f} 0 0 {pt_h:.3f} 0 0 cm\n/Im0 Do\nQ\n".encode()
        obj(3 + 3 * i, (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {pt_w:.3f} {pt_h:.3f}] "
                        f"/Resources << /XObject << /Im0 {5 + 3 * i} 0 R >> >> "
                        f"/Contents {4 + 3 * i} 0 R >>").encode())
        obj(4 + 3 * i, (f"<< /Length {len(content)} >>\nstream\n".encode()
                        + content + b"endstream"))
        obj(5 + 3 * i, (f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} "
                        f"/ColorSpace /DeviceGray /BitsPerComponent 8 "
                        f"/Filter /FlateDecode /Length {len(data)} >>\nstream\n").encode()
                        + data + b"\nendstream")

    xref_at = len(out)
    total = 3 + 3 * n_pages
    out.extend(f"xref\n0 {total}\n".encode())
    out.extend(b"0000000000 65535 f \n")
    for number in range(1, total):
        out.extend(f"{offsets[number]:010d} 00000 n \n".encode())
    out.extend((f"trailer\n<< /Size {total} /Root 1 0 R >>\n"
                f"startxref\n{xref_at}\n%%EOF\n").encode())
    return bytes(out)


def export_pdf(docs: list[Document], outfile: str) -> None:
    """Write every page of the given documents as one PDF, for PDF readers.

    Pillow does the encoding (grayscale, multi-page); page size follows the
    device resolution, so an A4-ish sheet comes out at 595x793 pt.
    """
    pages = []
    for doc in docs:
        for i in range(doc.page_count):
            pages.append(doc.page_image(i))
    if not pages:
        raise SystemExit("nothing to write")
    with open(outfile, "wb") as fh:
        fh.write(pdf_bytes(pages))
    print(f"wrote {outfile} ({len(pages)} pages, {os.path.getsize(outfile) / 1e6:.2f} MB)")


# ---- static assets ---------------------------------------------------------

def _read_static(name: str) -> bytes:
    with open(os.path.join(STATIC, name), "rb") as fh:
        return fh.read()


# ---- HTTP server -----------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    docs: list[Document] = []
    png_cache: dict[tuple, bytes] = {}
    cache_lock = threading.Lock()
    server_version = "snview"

    def log_message(self, fmt, *args):      # keep the console quiet
        pass

    def _send(self, body: bytes, ctype: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status: int = 200) -> None:
        self._send(json.dumps(obj).encode(), "application/json", status)

    def do_GET(self):                       # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            return self._send(_read_static("index.html"), "text/html; charset=utf-8")
        if path.startswith("/static/"):
            name = os.path.basename(path[len("/static/"):])
            try:
                data = _read_static(name)
            except FileNotFoundError:
                return self._send(b"not found", "text/plain", 404)
            ctype = "text/javascript" if name.endswith(".js") else "text/css"
            return self._send(data, ctype + "; charset=utf-8")
        if path == "/api/docs":
            return self._json({
                "docs": [dict(doc.meta(), id=i) for i, doc in enumerate(self.docs)],
            })
        if path.startswith("/api/page/"):
            parts = path[len("/api/page/"):].split("/")
            if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
                return self._json({"error": "bad page path"}, 400)
            doc_id, page_no = int(parts[0]), int(parts[1])
            if doc_id >= len(self.docs):
                return self._json({"error": "no such document"}, 404)
            doc = self.docs[doc_id]
            if page_no < 0 or page_no >= doc.page_count:
                return self._json({"error": "page out of range"}, 404)
            ink = query.get("ink", ["1"])[0] != "0"
            hl = query.get("hl", ["1"])[0] != "0"
            width = int(query.get("w", ["0"])[0])
            key = (doc_id, page_no, ink, hl, width)
            with self.cache_lock:
                png = self.png_cache.get(key)
            if png is None:
                try:
                    image = doc.page_image(page_no, show_hl=hl, show_ink=ink)
                except Exception as exc:                  # noqa: BLE001
                    return self._json({"error": str(exc)}, 500)
                if width:
                    image = downscale(image, width)
                png = snformat.png_bytes(image)
                with self.cache_lock:
                    if len(self.png_cache) > 256:
                        self.png_cache.clear()
                    self.png_cache[key] = png
            ctype = "image/png"
            if query.get("download", ["0"])[0] == "1":
                ctype = "application/octet-stream"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition",
                                 f'attachment; filename="{doc.name}-page{page_no + 1}.png"')
                self.send_header("Content-Length", str(len(png)))
                self.end_headers()
                return self.wfile.write(png)
            return self._send(png, ctype)
        return self._send(b"not found", "text/plain", 404)


CHROME_LIKE = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
               "brave-browser", "microsoft-edge", "microsoft-edge-stable", "vivaldi-stable")


def open_app_window(url: str) -> tuple[subprocess.Popen | None, bool]:
    """Open `url` in a chromeless browser window.

    Returns ``(process, opened)``: the process to wait on (or None when the window
    was handed to an already-running browser), and whether a window opened at all.
    """
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return None, False
    flags = [f"--app={url}", "--window-size=1320,1000", "--no-first-run"]
    for name in CHROME_LIKE:
        exe = shutil.which(name)
        if not exe:
            continue
        try:
            proc = subprocess.Popen([exe, *flags], stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        except OSError:
            continue
        try:
            died = proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            return proc, True            # ours to wait on: closing the window ends the server
        if died == 0:
            return None, True            # handed off to a running Chrome; window is up
    return None, False


def serve(docs: list[Document], host: str, port: int, open_browser: bool,
          window: bool = False) -> None:
    Handler.docs = docs
    httpd = None
    candidates = [port] if port == 0 else range(port, port + 20)
    for candidate in candidates:
        try:
            httpd = ThreadingHTTPServer((host, candidate), Handler)
            break
        except OSError:
            continue
    if httpd is None:
        raise SystemExit(f"could not bind a port in {port}..{port + 19}")
    url = f"http://{host}:{httpd.server_port}/"
    print(f"snview: serving {len(docs)} document(s) at {url}", flush=True)
    for i, doc in enumerate(docs):
        print(f"   [{i}] {doc.name}  ({doc.kind}, {doc.page_count} pages)", flush=True)

    proc = None
    if window:
        proc, opened = open_app_window(url)
        if opened:
            if proc is None:
                print("snview: window opened (Ctrl+C to stop)", flush=True)
            else:
                # own browser process: close the window, the server stops with it
                thread = threading.Thread(target=httpd.serve_forever, daemon=True)
                thread.start()
                try:
                    proc.wait()
                except KeyboardInterrupt:
                    proc.terminate()
                httpd.shutdown()
                httpd.server_close()
                print("snview: window closed", flush=True)
                return
        else:
            print("snview: no browser app-mode available — opening the default browser", flush=True)
            open_browser = True

    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nsnview: stopped")


def export(docs: list[Document], outdir: str) -> None:
    os.makedirs(outdir, exist_ok=True)
    for doc in docs:
        stem = os.path.splitext(doc.name)[0].replace("/", "_")
        for i in range(doc.page_count):
            image = doc.page_image(i)
            target = os.path.join(outdir, f"{stem}-page{i + 1:02d}.png")
            with open(target, "wb") as fh:
                fh.write(snformat.png_bytes(image))
            print(f"  wrote {target}")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="snview",
        description="View Supernote .note / .mark files (and the PDFs they annotate).")
    ap.add_argument("files", nargs="*", help=".note, .mark or .pdf files")
    ap.add_argument("--port", type=int, default=8765,
                    help="port to listen on (0 = pick a free one)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--export", metavar="DIR", help="write PNGs and exit (no server)")
    ap.add_argument("--to-pdf", metavar="FILE",
                    help="write all pages as one PDF and exit (open it in Papers/Evince)")
    ap.add_argument("--thumbnail", nargs=3, metavar=("IN", "OUT", "SIZE"),
                    help="write a page-1 thumbnail (freedesktop thumbnailer protocol)")
    ap.add_argument("--page-info", metavar="FILE",
                    help="print '<pages> <width> <height>' (used by the Papers backend)")
    ap.add_argument("--page-png", nargs=4, metavar=("FILE", "PAGE", "WIDTH", "OUT"),
                    help="write one page as PNG at WIDTH px (used by the Papers backend)")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--window", action="store_true",
                    help="open a standalone browser window (app mode) and stop when it closes")
    args = ap.parse_args(argv)

    if args.thumbnail:
        make_thumbnail(*args.thumbnail)
        return 0

    if args.page_info:
        pages, width, height = page_geometry(open_document(args.page_info))
        print(f"{pages} {width} {height}")
        return 0

    if args.page_png:
        path, page, width, out = args.page_png
        doc = open_document(path)
        image = scale_to_width(doc.page_image(int(page)), int(width))
        with open(out, "wb") as fh:
            fh.write(snformat.png_bytes(image))
        return 0

    if not args.files:
        ap.error("give at least one .note/.mark/.pdf file")

    docs = []
    seen = set()
    for path in args.files:
        if not os.path.exists(path):
            raise SystemExit(f"{path}: no such file")
        doc = open_document(path)
        key = (os.path.abspath(doc.path), os.path.abspath(doc.pdf_path) if doc.pdf_path else None)
        if key in seen:                     # e.g. Doc.pdf and Doc.pdf.mark both listed
            continue
        seen.add(key)
        docs.append(doc)

    if args.export:
        export(docs, args.export)
        return 0
    if args.to_pdf:
        export_pdf(docs, args.to_pdf)
        return 0
    serve(docs, args.host, args.port, not args.no_browser, window=args.window)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
