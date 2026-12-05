#!/usr/bin/env python3
"""snformat.py — independent reader for Ratta Supernote ``.note`` / ``.mark`` files.

The container format (undocumented by Ratta, reverse-engineered by the community,
cf. github.com/jya-dev/supernote-tool) is:

    "note"/"mark"  +  "SN_FILE_VER_YYYYMMDD"        magic + version signature
    [address: u32 LE] ... blocks ...                blocks are u32-LE length + payload
    <KEY:VALUE><KEY:VALUE>...                       payload of the metadata blocks
    u32 LE at EOF                                   address of the footer block

The footer lists the page blocks (``PAGE1``, ``PAGE2``, ...); each page block lists
its layers (``MAINLAYER``, ``LAYER1``..``LAYER3``, ``BGLAYER``) and a ``LAYERSEQ``
giving the stacking order.  Each layer block points at (``LAYERBITMAP``) an RLE
compressed, page-sized, 1-bit-ish grayscale bitmap — protocol ``RATTA_RLE``.

A ``.mark`` file is the annotation layer of a PDF: the same container with 6-tone
ink bitmaps (``LAYERTYPE:MARK``) plus, at ``HIGHLIGHTINFO``, a length-prefixed block
holding the base64-encoded highlight JSON:

    {"<page index>": [{"annotationType":0,"colorType":0,
                       "mupdfRectList":[{x0,y0,x1,y1}...],   # PDF points, top-left origin
                       "rnRectList":[{left,top,right,bottom}...],  # device pixels
                       "page":0,"time":1796149439982}, ...]}

The two rect lists are the same rectangles in the two coordinate systems, which lets
you recover the exact PDF-point <-> device-pixel transform for a page (see
``pdf_transform``).

Only numpy is required.  Written from scratch against the community format docs and
verified pixel-for-pixel against supernotelib 0.6 (see verify.py).
"""

from __future__ import annotations

import base64
import json
import re
import struct
import zlib

import numpy as np

# ---- constants -------------------------------------------------------------

LENGTH_FIELD_SIZE = 4
ADDRESS_SIZE = 4

PAGE_WIDTH_DEFAULT, PAGE_HEIGHT_DEFAULT = 1404, 1872   # A5 X / A6 X
PAGE_WIDTH_A5X2, PAGE_HEIGHT_A5X2 = 1920, 2560          # A5 X2 "Manta" / Nomad

LAYER_NAMES = ("MAINLAYER", "LAYER1", "LAYER2", "LAYER3", "BGLAYER")

# RATTA_RLE color codes -> grayscale level; TRANSPARENT means "let the layer below show"
TRANSPARENT = 0xFF
_PALETTE_X2 = {
    0x61: 0x00,          # black
    0x62: TRANSPARENT,   # background
    0x9D: 0x9D,          # dark gray   (X2)
    0xC9: 0xC9,          # gray        (X2)
    0x65: 0xFE,          # white
    0x66: 0x00,          # marker black
    0x9E: 0x9D,          # marker dark gray (X2)
    0xCA: 0xC9,          # marker gray      (X2)
    0x63: 0x30,          # dark gray, old X-series files
    0x64: 0x50,          # gray, old X-series files
}
_PALETTE_X = dict(_PALETTE_X2)
_PALETTE_X.update({0x63: 0x9D, 0x64: 0xC9})   # older firmware used different codes

SPECIAL_LENGTH_MARKER = 0xFF
SPECIAL_LENGTH = 0x4000
SPECIAL_LENGTH_FOR_BLANK = 0x400

# a white page background is stored as one extremely short RLE block
SPECIAL_WHITE_STYLE_BLOCK_SIZE = 0x140E


class SupernoteError(Exception):
    pass


# ---- low level -------------------------------------------------------------

def _u32(buf: bytes, off: int) -> int:
    return struct.unpack_from("<I", buf, off)[0]


def _block(buf: bytes, address: int) -> bytes | None:
    """Read the [len:u32le][payload] block at `address` (0 / out of range -> None)."""
    if not address or address < 0 or address + LENGTH_FIELD_SIZE > len(buf):
        return None
    size = _u32(buf, address)
    end = address + LENGTH_FIELD_SIZE + size
    if end > len(buf):
        return None
    return buf[address + LENGTH_FIELD_SIZE:end]


_META_RE = re.compile(r"<([^:<>]+):(.*?)>")


def _parse_meta(payload: bytes | None) -> dict:
    """`<KEY:VALUE>` repetitions -> dict; repeated keys become lists."""
    out: dict[str, object] = {}
    if not payload:
        return out
    text = payload.decode("utf-8", "replace")
    for key, value in _META_RE.findall(text):
        if key in out:
            cur = out[key]
            if isinstance(cur, list):
                cur.append(value)
            else:
                out[key] = [cur, value]
        else:
            out[key] = value
    return out


def _first(meta: dict, key: str, default=None):
    v = meta.get(key, default)
    return v[0] if isinstance(v, list) and v else v


def _int(meta: dict, key: str, default: int = 0) -> int:
    v = _first(meta, key, None)
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


# ---- RATTA_RLE decoder -----------------------------------------------------

def decode_ratta_rle(data: bytes, width: int, height: int, *,
                     palette: dict | None = None,
                     all_blank: bool = False,
                     horizontal: bool = False) -> tuple[np.ndarray, bool]:
    """Decode a RATTA_RLE layer into a grayscale array (TRANSPARENT = 0xFF).

    Returns ``(array, exact)``; ``exact`` is False if the run stream did not fill
    the whole page (a corrupt/truncated layer — padded with transparency).
    """
    if palette is None:
        palette = _PALETTE_X2
    if horizontal:                      # the bitmap is stored transposed
        width, height = height, width

    expected = width * height
    runs: list[tuple[int, int]] = []
    holder: tuple[int, int] | None = None

    i, n = 0, len(data) - (len(data) & 1)
    while i < n:
        code = data[i]
        length = data[i + 1]
        i += 2
        pushed = False
        if holder is not None:
            prev_code, prev_len = holder
            holder = None
            if code == prev_code:
                # continuation of a long run: 7 more length bits
                length = 1 + length + (((prev_len & 0x7F) + 1) << 7)
                runs.append((code, length))
                pushed = True
            else:
                runs.append((prev_code, ((prev_len & 0x7F) + 1) << 7))
        if pushed:
            continue
        if length == SPECIAL_LENGTH_MARKER:
            runs.append((code, SPECIAL_LENGTH_FOR_BLANK if all_blank else SPECIAL_LENGTH))
        elif length & 0x80:             # high bit set: run continues in the next pair
            holder = (code, length)
        else:
            runs.append((code, length + 1))

    exact = True
    total = sum(r[1] for r in runs)
    if holder is not None:              # last run has no continuation: largest shift that fits
        code, length = holder
        gap = expected - total
        for shift in reversed(range(8)):
            run = ((length & 0x7F) + 1) << shift
            if run <= gap:
                runs.append((code, run))
                total += run
                break
        if total != expected:
            exact = False                # supernotelib raises here; we tolerate it
    if total < expected:
        exact = False
        runs.append((TRANSPARENT, expected - total))
    elif total > expected:
        exact = False

    lut = np.arange(256, dtype=np.uint8)          # unknown code -> literal gray level
    for code, level in palette.items():
        lut[code] = level

    codes = np.repeat(
        np.fromiter((c for c, _ in runs), dtype=np.uint8, count=len(runs)),
        np.fromiter((l for _, l in runs), dtype=np.int64, count=len(runs)),
    )[:expected]
    if codes.size < expected:
        codes = np.concatenate([codes, np.full(expected - codes.size, TRANSPARENT, np.uint8)])
    plane = lut[codes].reshape(height, width)
    return plane, exact


def decode_flate(data: bytes, width: int, height: int) -> tuple[np.ndarray, bool]:
    """Old ``SN_ASA_COMPRESS`` protocol (X-series, firmware C.237 and older)."""
    internal_w, internal_h = 1404, 1888
    raw = zlib.decompress(data)
    bitmap = np.frombuffer(raw, dtype="<u2").reshape(internal_w, internal_h)
    bitmap = np.rot90(bitmap, -1)[:-16]            # 90 deg clockwise, drop 16 blank rows
    out = np.empty((height, width), dtype=np.uint8)
    out[:] = TRANSPARENT
    codes = {0x0000: 0x00, 0x2104: 0x9D, 0xE1E2: 0xC9, 0xFFFF: TRANSPARENT}
    flat = bitmap.ravel()
    for code, level in codes.items():
        out.reshape(-1)[flat == code] = level
    return out, True


def decode_png(data: bytes, width: int, height: int):
    """Custom user page templates are stored as a PNG background."""
    try:
        from PIL import Image
        import io
    except ImportError as exc:  # pragma: no cover
        raise SupernoteError(
            "this page uses a PNG background template; install Pillow to view it"
        ) from exc
    img = Image.open(io.BytesIO(data)).convert("LA")
    if img.size != (width, height):
        img = img.resize((width, height))
    arr = np.asarray(img)
    gray = arr[..., 0].astype(np.uint8)
    alpha = arr[..., 1]
    gray = np.where(alpha < 128, TRANSPARENT, gray)
    return gray


# ---- data model ------------------------------------------------------------

def _fit_line(pts_x: list, pts_y: list) -> tuple[float, float] | None:
    """Least-squares y = a*x + b, None if the samples are degenerate."""
    x = np.asarray(pts_x, dtype=float)
    y = np.asarray(pts_y, dtype=float)
    if x.size < 2 or float(x.max() - x.min()) < 1e-6:
        return None
    a, b = np.polyfit(x, y, 1)
    return float(a), float(b)


class Layer:
    __slots__ = ("meta", "name", "kind", "protocol", "bitmap", "_plane")

    def __init__(self, meta: dict, bitmap: bytes | None):
        self.meta = meta
        self.name = _first(meta, "LAYERNAME")
        self.kind = _first(meta, "LAYERTYPE")
        self.protocol = _first(meta, "LAYERPROTOCOL")
        self.bitmap = bitmap
        self._plane = None

    def __repr__(self) -> str:
        size = len(self.bitmap) if self.bitmap else 0
        return f"<Layer {self.name} {self.kind}/{self.protocol} {size}B>"


class Page:
    def __init__(self, number: int, meta: dict, layers: dict[str, Layer]):
        self.number = number                  # 1-based, as in the file (PAGE1, PAGE2, ...)
        self.meta = meta
        self.layers = layers
        self.style = _first(meta, "PAGESTYLE")
        self.orientation = _first(meta, "ORIENTATION")
        seq = _first(meta, "LAYERSEQ")
        self.layer_order = [s for s in (seq.split(",") if seq else []) if s] \
            or [k for k in LAYER_NAMES if k in layers]
        self.pageid = _first(meta, "PAGEID")

    @property
    def horizontal(self) -> bool:
        return str(self.orientation) in ("1090", "1270")

    def visibility(self) -> dict[str, bool]:
        """Per-layer visibility, from the LAYERINFO JSON ('#' stands in for ':')."""
        info = _first(self.meta, "LAYERINFO")
        if not info or info == "none":
            # .mark pages carry no LAYERINFO: every MARK layer is visible
            return {name: True for name in self.layers}
        text = str(info).replace("#", ":")
        try:
            entries = json.loads(text)
        except json.JSONDecodeError:
            try:
                entries = json.loads(base64.b64decode(text).decode("utf-8"))
            except Exception:
                return {name: True for name in self.layers}
        out: dict[str, bool] = {}
        for entry in entries:
            is_bg = entry.get("isBackgroundLayer")
            lid = entry.get("layerId")
            visible = bool(entry.get("isVisible", True))
            if is_bg:
                out["BGLAYER"] = visible
            elif lid == 0:
                out["MAINLAYER"] = visible
            else:
                out[f"LAYER{lid}"] = visible
        return out

    def __repr__(self) -> str:
        return f"<Page {self.number} {self.style} layers={list(self.layers)}>"


class Notebook:
    """A parsed .note or .mark file."""

    def __init__(self, buf: bytes):
        self.buf = buf
        if len(buf) < 64:
            raise SupernoteError("file too small to be a Supernote document")
        magic = buf[:4].decode("ascii", "replace")
        if magic not in ("note", "mark"):
            raise SupernoteError(f"not a Supernote .note/.mark file (magic={magic!r})")
        self.type = magic
        sig = buf[4:28].decode("ascii", "replace")
        m = re.match(r"SN_FILE_VER_(\d{8})", sig)
        if not m:
            raise SupernoteError(f"unknown signature {sig!r}")
        self.signature = sig[: len(m.group(0))]
        self.version = int(m.group(1))

        footer_addr = _u32(buf, len(buf) - ADDRESS_SIZE)
        self.footer = _parse_meta(_block(buf, footer_addr))
        if not self.footer:
            raise SupernoteError("footer block missing or unreadable")
        self.header = _parse_meta(_block(buf, _int(self.footer, "FILE_FEATURE")))

        # page size follows the device the file was written on
        equipment = _first(self.header, "APPLY_EQUIPMENT")
        if equipment == "N5":
            self.width, self.height = PAGE_WIDTH_A5X2, PAGE_HEIGHT_A5X2
        else:
            self.width, self.height = PAGE_WIDTH_DEFAULT, PAGE_HEIGHT_DEFAULT

        # highlights (.mark only): base64 JSON behind the HIGHLIGHTINFO address
        self.annotations: dict[str, list] | None = None
        hl_addr = _int(self.header, "HIGHLIGHTINFO")
        if self.type == "mark" and hl_addr:
            payload = _block(buf, hl_addr)
            if payload:
                try:
                    self.annotations = json.loads(base64.b64decode(payload, validate=False))
                except Exception:
                    try:
                        self.annotations = json.loads(payload)
                    except Exception:
                        self.annotations = None

        self.pages: list[Page] = []
        page_keys = [(k, _int(self.footer, k)) for k in self.footer if re.fullmatch(r"PAGE\d+", str(k))]
        for key, addr in sorted(page_keys, key=lambda k: int(str(k[0])[4:])):
            number = int(str(key)[4:])
            meta = _parse_meta(_block(buf, addr))
            layers: dict[str, Layer] = {}
            # a page with duplicate MAINLAYER names: the second one is the background
            seen_main = False
            for name in LAYER_NAMES:
                layer_addr = _int(meta, name)
                if not layer_addr:
                    continue
                lmeta = _parse_meta(_block(buf, layer_addr))
                if not lmeta:
                    continue
                bitmap = None
                bm_addr = _int(lmeta, "LAYERBITMAP")
                if bm_addr:
                    bitmap = _block(buf, bm_addr)
                actual = _first(lmeta, "LAYERNAME") or name
                if actual == "MAINLAYER" and seen_main:
                    actual = "BGLAYER"
                seen_main = seen_main or actual == "MAINLAYER"
                layers[actual] = Layer(lmeta, bitmap)
            self.pages.append(Page(number, meta, layers))

    # -- convenience -------------------------------------------------------

    def __len__(self) -> int:
        return len(self.pages)

    def page(self, index: int) -> Page:
        return self.pages[index]

    def info(self) -> dict:
        return {
            "type": self.type,
            "signature": self.signature,
            "pages": len(self.pages),
            "width": self.width,
            "height": self.height,
            "fileId": _first(self.header, "FILE_ID"),
            "highlights": None if self.annotations is None
            else sum(len(v) for v in self.annotations.values()),
            "pageNumbers": [p.number for p in self.pages],
        }

    def decode_layer(self, index: int, name: str) -> np.ndarray:
        """Grayscale plane of one layer (TRANSPARENT where the layer is empty)."""
        page = self.pages[index]
        layer = page.layers.get(name)
        if layer is None or not layer.bitmap:
            return np.full((self.height, self.width), TRANSPARENT, np.uint8)
        if layer._plane is not None:
            return layer._plane
        protocol = (layer.protocol or "").upper()
        style = str(page.style or "")
        if name == "BGLAYER" and style.startswith("user_"):
            plane = decode_png(layer.bitmap, self.width, self.height)
        elif protocol.startswith("RATTA_RLE"):
            palette = _PALETTE_X2 if self.version >= 20230015 else _PALETTE_X
            all_blank = (name == "BGLAYER" and style == "style_white"
                         and len(layer.bitmap) == SPECIAL_WHITE_STYLE_BLOCK_SIZE)
            plane, _exact = decode_ratta_rle(
                layer.bitmap, self.width, self.height,
                palette=palette, all_blank=all_blank, horizontal=page.horizontal)
        elif protocol.startswith("SN_ASA_COMPRESS"):
            plane, _exact = decode_flate(layer.bitmap, self.width, self.height)
        else:
            raise SupernoteError(f"unsupported layer protocol {protocol!r} on page {index + 1}")
        layer._plane = plane
        return plane

    def render_page(self, index: int) -> np.ndarray:
        """Flatten a .note page to grayscale (paper = pure white)."""
        page = self.pages[index]
        w, h = self.width, self.height
        if page.horizontal:
            w, h = h, w
        canvas = np.full((h, w), 0xFF, np.uint8)         # paper (reference uses pure white)
        visibility = page.visibility()

        for name in reversed(page.layer_order):          # bottom-most layer first
            if not visibility.get(name, True):
                continue
            plane = self.decode_layer(index, name)
            if plane.shape != canvas.shape:
                plane = plane.T
            opaque = plane != TRANSPARENT
            if name == "BGLAYER":
                canvas[opaque] = plane[opaque]           # transparent parts keep paper
            else:
                canvas[opaque] = plane[opaque]
        return canvas

    def render_ink(self, index: int) -> np.ndarray:
        """Ink-only plane of a .mark page: RGBA with a transparent background."""
        page = self.pages[index]
        w, h = self.width, self.height
        if page.horizontal:
            w, h = h, w
        gray = np.full((h, w), TRANSPARENT, np.uint8)
        for name in page.layer_order:
            if name == "BGLAYER":
                continue
            plane = self.decode_layer(index, name)
            if plane.shape != gray.shape:
                plane = plane.T
            mask = plane != TRANSPARENT
            gray[mask] = plane[mask]
        rgba = np.zeros((h, w, 4), np.uint8)
        ink = gray != TRANSPARENT
        rgba[ink, :3] = gray[ink][:, None]
        rgba[ink, 3] = 255
        return rgba

    # -- .mark geometry ----------------------------------------------------

    def pdf_transform(self, index: int) -> tuple[float, float, float]:
        """Map PDF points -> device pixels for a .mark page: (scale, dx, dy).

        Recovered from the paired mupdf/rn rects of the highlights on that page;
        falls back to "fit the PDF page to the device page" when it has none.
        """
        scale, dx, dy = None, 0.0, 0.0
        anns = (self.annotations or {}).get(str(index)) or []
        pairs = []
        for ann in anns:
            mupdf = ann.get("mupdfRectList") or []
            rn = ann.get("rnRectList") or []
            if len(mupdf) != len(rn):
                continue
            for m, r in zip(mupdf, rn):
                pairs.append((m, r))
        if pairs:
            xs, ys, cx, cy = [], [], [], []
            for m, r in pairs:
                for pdf_v, dev_v in ((m["x0"], r["left"] * 1.0), (m["x1"], r["right"] * 1.0)):
                    xs.append(pdf_v)
                    cx.append(dev_v)
                for pdf_v, dev_v in ((m["y0"], r["top"] * 1.0), (m["y1"], r["bottom"] * 1.0)):
                    ys.append(pdf_v)
                    cy.append(dev_v)
            xfit, yfit = _fit_line(xs, cx), _fit_line(ys, cy)
            if xfit and yfit:      # square pixels: the two axes must agree
                scale = (xfit[0] + yfit[0]) / 2.0
                dx, dy = xfit[1], yfit[1]
        if not scale or scale <= 0:
            return (None, 0.0, 0.0)  # type: ignore[return-value]
        return scale, dx, dy

    def pdf_fit(self, pdf_w: float, pdf_h: float) -> tuple[float, float, float]:
        """Fallback mapping when a page has no annotations: full page width, centred vertically.

        Measured on real files: the tablet fits the PDF page to the device width and
        centres it vertically (letter-size page -> scale 3.1377, dy +36.6 px).
        """
        scale = self.width / pdf_w
        return scale, 0.0, (self.height - pdf_h * scale) / 2.0

    def highlights(self, index: int) -> list[dict]:
        """Highlight rectangles for a page, in PDF points (top-left origin)."""
        anns = (self.annotations or {}).get(str(index)) or []
        out = []
        for ann in anns:
            for r in ann.get("mupdfRectList") or []:
                out.append({
                    "x0": float(r.get("x0", 0)), "y0": float(r.get("y0", 0)),
                    "x1": float(r.get("x1", 0)), "y1": float(r.get("y1", 0)),
                    "type": int(ann.get("annotationType", 0)),
                    "color": int(ann.get("colorType", 0)),
                })
        return out


def load(path_or_bytes) -> Notebook:
    if isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
        return Notebook(bytes(path_or_bytes))
    with open(path_or_bytes, "rb") as fh:
        return Notebook(fh.read())


# ---- output helpers --------------------------------------------------------

def to_rgb(gray: np.ndarray) -> np.ndarray:
    return np.repeat(gray[:, :, None], 3, axis=2)


def png_bytes(image: np.ndarray) -> bytes:
    """Minimal PNG encoder for grayscale (H,W), RGB (H,W,3) or RGBA (H,W,4)."""
    if image.ndim == 2:
        channels, color_type = 1, 0
    else:
        channels = image.shape[2]
        color_type = {3: 2, 4: 6}.get(channels)
        if color_type is None:
            raise ValueError("unsupported channel count")
    h, w = image.shape[:2]
    raw = np.ascontiguousarray(image).reshape(h, w * channels)
    rows = np.zeros((h, w * channels + 1), np.uint8)   # filter byte 0 per row
    rows[:, 1:] = raw
    compressed = zlib.compress(rows.tobytes(), 6)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, color_type, 0, 0, 0))
            + chunk(b"IDAT", compressed)
            + chunk(b"IEND", b""))


if __name__ == "__main__":  # quick structural dump
    import sys
    for path in sys.argv[1:]:
        nb = load(path)
        print(f"{path}: {nb.info()}")
        for i, page in enumerate(nb.pages):
            print(f"  page {i} (PAGE{page.number}) style={page.style} order={page.layer_order}")
            for name, layer in page.layers.items():
                print(f"    {layer!r} bitmap={len(layer.bitmap) if layer.bitmap else 0}B")
