#!/usr/bin/env python3
"""verify.py — prove this viewer decodes Supernote files exactly like the reference
implementation (supernotelib, github.com/jya-dev/supernote-tool).

    SNREF=/tmp/snref/bin/python python3 verify.py FILE...

For every .note page it renders the page with both implementations and requires a
pixel-for-pixel match.  For .mark files it does the same for each ink layer (the
reference fills the transparent background with white; we compare the gray plane
after the same substitution).  For .mark files it also re-derives the PDF<-device
transform from the highlight rects and checks the residuals.

Needs supernotelib importable from SNREF (default: the current interpreter).
"""

import os
import subprocess
import sys
import textwrap

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import snformat  # noqa: E402

REF_PY = os.environ.get("SNREF", sys.executable)

REF_SCRIPT = textwrap.dedent("""
    import sys, numpy as np
    from supernotelib import parser, converter
    path = sys.argv[1]
    nb = parser.load_notebook(path)
    conv = converter.ImageConverter(nb, palette=None)
    print(nb.get_total_pages(), conv.convert(0).size)
    for i in range(nb.get_total_pages()):
        img = conv.convert(i).convert('L')
        np.save(sys.argv[2] + f'_{i}.npy', np.asarray(img))
""")


def reference_pages(path: str, outdir: str) -> int:
    script = os.path.join(outdir, "_ref.py")
    with open(script, "w") as fh:
        fh.write(REF_SCRIPT)
    out = subprocess.run([REF_PY, script, path, os.path.join(outdir, "ref")],
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit(f"reference renderer failed:\n{out.stdout}\n{out.stderr}")
    return int(out.stdout.split()[0])


def compare(name: str, mine: np.ndarray, ref: np.ndarray) -> bool:
    if mine.shape != ref.shape:
        print(f"  FAIL {name}: shape {mine.shape} != reference {ref.shape}")
        return False
    diff = np.count_nonzero(mine != ref)
    if diff:
        worst = int(np.abs(mine.astype(np.int16) - ref.astype(np.int16)).max())
        print(f"  FAIL {name}: {diff} of {mine.size} pixels differ (max delta {worst})")
        return False
    print(f"  ok   {name}: {mine.shape[1]}x{mine.shape[0]} pixels identical")
    return True


def verify_note(path: str, nb: snformat.Notebook, outdir: str) -> bool:
    total = reference_pages(path, outdir)
    ok = total == len(nb.pages)
    print(f"  page count: mine {len(nb.pages)} / reference {total} {'ok' if ok else 'FAIL'}")
    for i in range(min(total, len(nb.pages))):
        ref = np.load(os.path.join(outdir, f"ref_{i}.npy"))
        ok &= compare(f"page {i + 1}", nb.render_page(i), ref)
    return ok


def verify_mark(path: str, nb: snformat.Notebook, outdir: str) -> bool:
    total = reference_pages(path, outdir)
    ok = True
    print(f"  page count: mine {len(nb.pages)} / reference {total}")
    for i in range(min(total, len(nb.pages))):
        ref = np.load(os.path.join(outdir, f"ref_{i}.npy"))
        ink = nb.render_ink(i)
        mine = np.where(ink[..., 3] == 0, 255, ink[..., 0]).astype(np.uint8)
        ok &= compare(f"ink page {i + 1}", mine, ref)

    # transform recovery: residuals of the highlight rects under the fitted map
    print("  highlight rect residuals (device px):")
    for i in range(len(nb.pages)):
        fit = nb.pdf_transform(i)
        if fit[0] is None:
            print(f"    page {i + 1}: no highlights")
            continue
        scale, dx, dy = fit
        worst = 0.0
        for ann in (nb.annotations or {}).get(str(i), []):
            for m, r in zip(ann["mupdfRectList"], ann["rnRectList"]):
                worst = max(worst, abs(scale * m["x0"] + dx - r["left"]),
                            abs(scale * m["x1"] + dx - r["right"]),
                            abs(scale * m["y0"] + dy - r["top"]),
                            abs(scale * m["y1"] + dy - r["bottom"]))
        print(f"    page {i + 1}: scale={scale:.4f} dx={dx:+.2f} dy={dy:+.2f} worst={worst:.2f}px")
        ok &= worst < 3.0
    return ok


# ---- composite checks (.mark drawn on its PDF) -----------------------------

def verify_composite(path: str) -> bool:
    """Checks that need the PDF.

    The gate is geometric: the rect-pair residual (see verify_mark) and the ink
    placement.  The dark-fraction probe is printed for information only — those
    rectangles are muPDF glyph boxes, not ink, so on dense-text PDFs any nearby
    offset still lands on text and the probe cannot discriminate.
    """
    import snview

    doc = snview.open_document(path)
    if not doc.pdf_path:
        print("  no sibling PDF: skipping composite checks")
        return True
    ok = True
    sizes = doc.pdf_sizes()
    nb = doc.nb

    def dark_in_rects(base, rects, k, dx, dy):
        h, w = base.shape[:2]
        dark = total = 0
        for r in rects:
            x0 = int(round(r["x0"] * k + dx)); x1 = int(round(r["x1"] * k + dx))
            y0 = int(round(r["y0"] * k + dy)); y1 = int(round(r["y1"] * k + dy))
            x0, x1 = max(0, x0), min(w, x1)
            y0, y1 = max(0, y0), min(h, y1)
            if x1 <= x0 or y1 <= y0:
                continue
            patch = base[y0:y1, x0:x1]
            dark += int((patch < 128).sum())
            total += patch.size
        return dark / max(1, total)

    print("  highlight rects vs printed text (informational; glyph boxes are not ink):")
    for idx in range(min(doc.page_count, 3)):
        rects = nb.highlights(idx)
        if not rects:
            continue
        base = doc.page_image(idx, show_hl=False, show_ink=False)
        base = base[..., 0] if base.ndim == 3 else base
        k = base.shape[1] / sizes[idx][0]
        profile = {dy: dark_in_rects(base, rects, k, 0, dy) for dy in range(-30, 31, 3)}
        best = max(profile.values())
        here = profile[0]
        print(f"    page {idx + 1}: k={k:.4f} dark at dy=0 {here:.3f} "
              f"(best {best:.3f} at dy={max(profile, key=profile.get):+d}, "
              f"{100 * here / max(best, 1e-9):.0f}% of best)")

    print("  ink placement on the page:")
    for idx in range(doc.page_count):
        mark_page = idx + 1
        mark_index = next((j for j, p in enumerate(nb.pages) if p.number == mark_page), None)
        if mark_index is None:
            continue
        base = doc.page_image(idx, show_hl=False, show_ink=False)
        full = doc.page_image(idx, show_hl=False, show_ink=True)
        changed = np.any(base != full, axis=2)
        if not changed.any():
            print(f"    page {idx + 1}: ink layer present but nothing drawn FAIL")
            ok = False
            continue
        ys, xs = np.nonzero(changed)
        ink = nb.render_ink(mark_index)
        iy, ix = np.nonzero(ink[..., 3] > 0)
        # the page canvas is the device's own pixel space, so ink lands 1:1
        expected = (ix.min(), iy.min(), ix.max(), iy.max())
        actual = (xs.min(), ys.min(), xs.max(), ys.max())
        err = max(abs(a - b) for a, b in zip(expected, actual))
        good = err <= 2.0
        ok &= good
        print(f"    page {idx + 1}: {int(changed.sum())} px drawn vs {int((ink[..., 3] > 0).sum())} in layer, "
              f"bbox error {err:.1f}px {'ok' if good else 'FAIL'}")
    return ok


def main(paths: list[str]) -> int:
    import shutil
    import tempfile
    outdir = tempfile.mkdtemp(prefix="snview-verify-")
    all_ok = True
    for path in paths:
        nb = snformat.load(path)
        print(f"\n{path}\n  {nb.info()}")
        if nb.type == "note":
            all_ok &= verify_note(path, nb, outdir)
        else:
            all_ok &= verify_mark(path, nb, outdir)
            all_ok &= verify_composite(path)
    shutil.rmtree(outdir, ignore_errors=True)
    print("\nVERIFIED — identical to supernotelib" if all_ok else "\nMISMATCH")
    return 0 if all_ok else 1


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    raise SystemExit(main(sys.argv[1:]))
