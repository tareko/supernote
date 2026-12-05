# snview — a local viewer for Supernote `.note` and `.mark` files

Ratta/Supernote keeps notebooks and PDF annotations in undocumented binary containers
(`MyNotes.note`, `Paper.pdf.mark`). This repository holds a small, dependency-light
viewer that decodes them on your machine:

* **`.note`** — notebooks: every page, all layers, the paper template, the handwriting.
* **`.mark`** — the annotation layer of a PDF: the ink bitmaps **and** the highlight
  rectangles, composited onto the PDF page they belong to (the sibling file whose
  name is the `.mark` name minus `.mark`). Pages are laid out exactly as the tablet
  laid them out — PDF fitted to the device width, centred, with its margins — so
  handwriting in a margin is not lost.
* **`.pdf`** — if `<name>.pdf.mark` exists next to it, the markup is drawn on top.

Nothing is uploaded anywhere; the server binds to `127.0.0.1` only.

## Prebuilt packages

Ubuntu 26.04 (amd64, built against Papers 50.2) `.deb` files are attached to the
[latest release](https://github.com/tareko/supernote/releases/latest):

```sh
sudo apt install ./supernote-common_*.deb ./snview_*.deb ./supernote-papers-backend_*.deb
```

Restart Papers afterwards; `.note`/`.mark` files then open in it directly.  For any
other distribution or Papers version, build from source instead — `papers-backend/build.sh`
plus `papers-backend/install-system.sh`, or `dpkg-buildpackage -us -uc -b` with the
packaging in `debian/`.

## Quick start

```sh
git clone https://github.com/tareko/supernote.git
cd supernote

python3 snview.py MY.note                # notebook
python3 snview.py MY.pdf.mark            # annotated PDF
python3 snview.py MY.note MY.pdf.mark    # several at once
```

It prints `snview: serving 2 document(s) at http://127.0.0.1:8765/` and opens the
browser (`--port` to move it; listing a `.pdf` and its `.pdf.mark` together shows one
document, not two). Keys: `←/→` page, `i` toggle ink, `l` toggle highlights, `f` fit width.
There is a page rail with thumbnails, a PNG button per page, and `--export DIR`
to dump every page as PNG without starting a server:

```sh
python3 snview.py --export out/ MY.note "MY.pdf.mark"
```

## As a Linux desktop app

There is a native GTK window — no browser needed:

```sh
./install-desktop.sh          # launcher + app-menu entry + .note/.mark file association
snview MyNotes.note           # or double-click a .note / .mark in your file manager
```

`install-desktop.sh` writes only inside `$HOME` (`~/.local/bin/snview`,
`~/.local/share/applications/snview.desktop`, `~/.local/share/mime/packages/supernote.xml`),
registers the MIME types `application/x-supernote-note` / `-mark`, makes the viewer the
default handler for both, and needs no root. `./install-desktop.sh uninstall` removes it.
`snview` with no arguments opens an empty window with *File → Open*.

`snview-gtk.py` is the window itself: header bar with prev/next, page counter, Ink and
Highlights toggles, zoom (fit width / fit page / 100% / 200%), PNG save, Ctrl+O / Ctrl+S,
`self-test` mode (`--self-test FILE`) that renders a page off-screen and checks the result.
It reuses `snview.py` for decoding, so there is one decoder, two front ends.

The launcher prefers GTK and falls back to `snview.py --window`, which opens a
chromeless Chrome/Chromium `--app=` window on a free port and stops the server when the
window closes — useful on machines without PyGObject.

Other Linux routes, if you prefer not to use this viewer:

```sh
supernote-tool convert -t pdf MyNotes.note out.pdf   # then any PDF viewer
supernote_fuse MyNotes.note /mnt/note                # browse pages as PNGs (needs python-fuse)
```

## Requirements

* python3 + numpy (that's all for `.note`)
* for `.mark`/`.pdf` pages: `pdftoppm` (poppler-utils) **or** `mutool` (mupdf-tools)
  to rasterise the PDF page; `mutool` also supplies page sizes. Missing tools produce a
  clear error rather than a blank page.
* `Pillow` is only needed if a notebook page uses a custom PNG paper template.
* for the desktop app: GTK 3 through PyGObject (`python3-gi`), normally already present;
  without it the launcher uses the browser window instead.

No browser-side PDF library, no Node, no network.

## Files

| file | what it is |
| --- | --- |
| `snformat.py` | container parser + `RATTA_RLE` decoder, numpy only, ~600 lines |
| `snview.py` | rendering/compositing, CLI, PNG export and the local HTTP server |
| `snview-gtk.py` | the native GTK window (desktop app) |
| `snview` | launcher: GTK window, or browser app-mode as a fallback |
| `snview-pdf` | convert to a lossless PDF and open it in Papers/Evince |
| `snview-thumbnail` | freedesktop thumbnailer shim for file managers |
| `install-desktop.sh` | installs/removes the launcher, menu entry and MIME association |
| `static/` | the UI (`index.html`, `app.js`, `style.css`) |
| `verify.py` | proof script: compares this decoder against the reference implementation |

## GNOME integration: Papers / Evince document backends

Both GNOME viewers take **document backends** — the plugin mechanism that supplies
PDF, DjVu, TIFF, comics, XPS. It is a real, working extension point:

| | Papers 50 (your PDF viewer) | Evince 49 |
| --- | --- | --- |
| backend dir | `/usr/lib/$(multiarch)/papers/6/backends/` | `/usr/lib/$(multiarch)/evince/6/backends/` |
| descriptor | `*.papers-backend`, `[Papers Backend] Module=sndocument MimeType=…` | `*.evince-backend` |
| module | shared object exporting **one** symbol, `pps_backend_query_type()` → GType | `ev_backend_query_type()` |
| loader | `g_module_open(dir/module, 0)` then `g_module_symbol(..., "pps_backend_query_type")` | same pattern |
| user-level override | **yes** — `PPS_BACKENDS_DIR` replaces the directory | **yes** — `EV_BACKENDS_DIR` |

`papers-backend/` is such a backend for `.note`/`.mark`, implemented natively in
C — the container parser, the `RATTA_RLE` decoder and the highlight metadata are all in
`sndocument.c`, and a `.mark`'s PDF page is rasterised by loading Papers' own PDF backend
module and using its `PpsDocument`.  **No subprocesses**: this matters because the
AppArmor profile blocks exec and denies user-owned `*.py*` (see below), so a backend that
shells out to `snview.py` could never run inside Papers.

```sh
cd papers-backend
./build.sh             # -> dist/libsndocument.so + descriptor + papers-probe
./install-system.sh    # the install path: one sudo, into the dir the profile allows
```

There is no user-space install: the profile grants no `m` on `$HOME` or `/tmp`, the
`abstractions/python` grant is not included, and unprivileged user namespaces are
blocked (`kernel.apparmor_restrict_unprivileged_userns=1`), so `sudo` is required.

Verified with `dist/papers-probe` (which drives the module through libppsdocument's own
API — `pps_document_load`, `pps_document_render`, `pps_document_get_thumbnail`, …):

| check | notebook | annotated PDF |
| --- | --- | --- |
| pages / page size | 5, 595.09 × 793.46 pt | 9, 595.09 × 793.46 pt |
| render at native size | 1920×2560, **pixel-identical to `snformat.py`** (0 differing px) | 1920×2560, dark fraction 0.066 vs 0.066 |
| geometry | — | transform recovered from the 64 highlight rects; best alignment offset (0,0) |
| all pages render | 5/5, worst 8 ms | 9/9, worst 52 ms |
| thumbnail (scale 0.3) | 179×239 px | 179×239 px |

The `.mark` residual against the Python pipeline (mean |Δ| ≈ 3.9 grey levels at native
size, dropping to 1.7 after a 1.5 px blur) is antialiasing: Papers' own PDF renderer
draws the text slightly differently from `pdftoppm`.  That is the correct trade — the PDF
layer then looks exactly like Papers' normal PDF view.

Two things stop Papers from using it, both outside the plugin system:

1. **AppArmor.** Ubuntu ships `/etc/apparmor.d/usr.bin.papers`; it grants
   `owner @{HOME}/** rw` but no `m`, so mapping a module executable from `$HOME` is
   denied. The kernel audit log proves it, for our module *and* for a copy of Ubuntu's
   own `libpdfdocument.so`:

   ```
   apparmor="DENIED" operation="file_mmap" profile="/usr/bin/papers"
     name=".../papers-backend/dist/libsndocument.so" requested_mask="m" denied_mask="m"
   ```

   The grant that lets the built-in backends load is in `abstractions/base`:
   `/{usr/,}lib/@{multiarch}/**.so* mr,` — i.e. only system library paths.
   `install-system.sh` installs there (`sudo`, one line); `--print` shows the commands,
   `--user-local` prints the AppArmor rule needed to keep it in `$HOME`.

2. **No subprocesses.** The profile grants no exec permissions beyond a short list
   (`papers-previewer`, browsers, `gzip`, …) and `abstractions/ubuntu-helpers` contains
   `audit deny owner /**/*.py* r`, so a backend that shells out to `snview.py` cannot
   work inside Papers even after the module is installed. A Papers backend therefore
   has to decode the container **in process**: `snview.py` is the specification to port
   (container parsing + `RATTA_RLE` in C, and for `.mark` the PDF page rasterised
   in-process — either via poppler, which Papers already maps, or by loading the system
   PDF backend module, which the profile allows).

Evince has the same kind of AppArmor profile (`/etc/apparmor.d/usr.bin.evince`), so it
is not a way around this either.

### Options, ranked (researched)

| route | profile changes | root | hardening |
| --- | --- | --- | --- |
| **native C backend in the system backend dir** | none — `abstractions/base` already grants `/{usr/,}lib/@{multiarch}/**.so* mr` | one `install` | unchanged (most durable) |
| native C backend in a user dir + `PPS_BACKENDS_DIR` | one rule in `/etc/apparmor.d/local/usr.bin.papers` (shipped empty, included by the profile) | one edit + `apparmor_parser -r` | unchanged; Ubuntu precedent: `usr.bin.firefox` grants `owner @{HOME}/.{firefox,mozilla}/plugins/** rm` |
| Python-helper backend | several rules (python3 exec, stdlib, numpy's `.so`, helper path) and the helper `.py` must be **root-owned** because `audit deny owner /**/*.py* r` cannot be overridden | edit + reload + install helper | weaker: Papers would run Python inside its own profile |
| `aa-complain usr.bin.papers` | disables the profile | one command | hardened sandbox lost |

The profile ships in the `papers` package and ends with `include <local/usr.bin.papers>`,
so `/etc/apparmor.d/local/usr.bin.papers` is the sanctioned place for site overrides and
survives package upgrades.  Note that a *deny* rule always wins over an allow rule, which
is why the Python route needs root-owned helper files rather than an extra allow.

So the plan that needs no AppArmor surgery at all is: **decode in-process in C**, install
the module into `/usr/lib/$(multiarch)/papers/6/backends/`, done.  (`/usr/local/lib` is
*not* covered by the `**.so*` grant — the module must go under `/usr/lib/<multiarch>`.)

What works *today* without root: `snview` (native GTK window), `snview-pdf` (lossless
PDF → Papers), and the web viewer.

## How it was verified

`verify.py` renders every page twice — once with this code, once with
[supernotelib](https://github.com/jya-dev/supernote-tool), the community reference
parser — and requires a pixel-for-pixel match. Then it checks the composite geometry
against the file itself:

```sh
python3 -m venv /tmp/snref && /tmp/snref/bin/pip install -e /tmp/supernote-tool
SNREF=/tmp/snref/bin/python python3 verify.py MYFILE.note [MYFILE.pdf.mark ...]
```

Results on the four files used during development (`VERIFIED`).  The fixtures
themselves are personal files and are not in this repository — run the same command on
your own:

| file | pages | decode | geometry |
| --- | --- | --- | --- |
| notebook (N5, 1920×2560) | 5 | every page **identical** to the reference | — |
| annotated PDF (letter) | 6 ink layers + 9 PDF pages | ink layers **identical** | rect-pair fit error < 1 px, ink painted at **0.0 px** error |
| letter-size `.mark` fixture | 6 ink layers | ink layers **identical** | recovered 3.1377 px/pt with `dy=+36.6 px`; ink at **0.0 px** |
| 2-page notebook fixture | 2 | **identical** | — |

Two kinds of check are deliberately separated:

* **Geometry (a hard gate).** The `.mark` stores every highlight rectangle twice — in
  PDF points and in device pixels — so the viewer *fits* the transform instead of
  guessing, and the fit residual is required to stay under 3 px. Ink placement is then
  compared against the ink layer's own bounding box: it must match within 2 px, and it
  matches at 0.0 px because pages are composited in the device's pixel space.
* **Appearance (informational).** The probe "do the highlight boxes land on printed
  text?" is printed, not gated. Those rectangles are muPDF *glyph boxes*, a little
  taller than the ink (font ascent/descent), and on dense two-column papers any offset
  within a line still lands on text, so the probe cannot discriminate there. On the A4
  paper in our test files it peaks exactly at offset 0. Both available rasterisers
  (poppler and mupdf) agree to within 0.001, so this is a property of the stored boxes,
  not of the renderer.

## Format notes (what the viewer relies on)

```
"note"/"mark" + "SN_FILE_VER_20260016"        magic + version
u32 len + payload                             blocks; payload is <KEY:VALUE>… metadata
u32 at EOF                                    address of the footer
footer: PAGE1..PAGEn -> page block addresses   (1-based; gaps mean unedited pages)
page block: LAYERSEQ + MAINLAYER/LAYER1..3/BGLAYER -> layer block addresses
layer block: LAYERTYPE, LAYERPROTOCOL, LAYERBITMAP -> bitmap block address
bitmap: RATTA_RLE = (colour code, run length) pairs, 0x80 length flag = long run,
        0xff length = 16384 px run; 0x62 = background/transparent
```

A `.mark` file is the same container with `LAYERTYPE:MARK` ink layers, plus header key
`HIGHLIGHTINFO` pointing at a length-prefixed block of base64 JSON:

```json
{"0": [{"annotationType": 0, "colorType": 0,
        "mupdfRectList": [{"x0":447,"y0":366,"x1":553,"y1":374}],   // PDF points
        "rnRectList":   [{"left":1442,"top":1180,"right":1784,"bottom":1206}], // device px
        "page": 0, "time": 1796149439982}]}
```

The two rect lists describe the same rectangles in the two coordinate systems, so
`pdf_transform()` recovers the exact scale and offset per page instead of guessing —
on the A4 paper in our test files that is 3.2247 px/pt with a sub-pixel offset.
`PAGE<n>` is the PDF page number (1-based): the sample mark skips 3 and 4, which is
only possible if the numbering follows the PDF rather than the edit order.

Only Manta-era files (`APPLY_EQUIPMENT:N5`, 1920×2560) are exercised here; older
X-series files (`SN_ASA_COMPRESS`, 1404×1872) are implemented but untested.

## Packaging and sharing

There is **no extension repository** for GNOME document viewers: backends are compiled
into the app by meson (`libdocument/backend/meson.build` loops over the backend list and
`subdir()`s each one), and the out-of-tree loader (`PPS_BACKENDS_DIR`) is undocumented
internal plumbing.  So publishing means your own repo plus distro packaging:

```sh
git init && git add viewer && git commit -m "Supernote viewer + Papers backend"
git remote add origin git@github.com:tareko/supernote.git && git push -u origin main
```

What to put in the repo, and what to expect:

* **Sources, not just a `.so`.** The module is ABI-coupled: it links
  `libppsdocument-4.0.so.6` and uses `PpsDocument`'s vtable, so it must be rebuilt
  against the user's Papers (`./build.sh` does that; headers are vendored per version —
  the ones here are 50.2).  Prebuilt binaries only make sense per distro release.
* **Channels that work:** GitHub + `build.sh`/`install-system.sh` (works everywhere
  Papers is distro-packaged); an Ubuntu PPA on Launchpad for `apt install`; AUR
  PKGBUILD, Fedora COPR, Nixpkgs for source builds.
* **Flathub users cannot use it.** Papers is on Flathub as `org.gnome.Papers`, and a
  sandboxed app cannot load a host `libsndocument.so`; Papers declares no Flatpak
  extension point for backends.  Point those users at the standalone viewer, or the
  `snview-pdf` route (PDF opens in their Papers).
* **The upstream path** is a merge request adding an optional in-tree backend behind a
  meson option (`-Dbackend_supernote=true`).  That is the only way it reaches distros
  and Flathub automatically.  The format is reverse-engineered and Ratta's, so this is
  worth trying but not worth counting on.
* **Licensing:** the backend links `libppsdocument` (GPL-2.0-or-later), so
  `papers-backend/` is GPL-2.0-or-later — see `papers-backend/LICENSE`, which also
  covers the vendored headers.  The Python viewer files here are a separate work and
  can carry its own licence; the file-format knowledge came from
  [supernote-tool](https://github.com/jya-dev/supernote-tool) (Apache-2.0), so keep that
  attribution.
* **Trademark:** say "unofficial, not affiliated with or endorsed by Ratta/Supernote",
  and don't ship their logo.

## Uninstalling

The two halves are independent — removing one leaves the other working.

**The viewer (no root).**

```sh
./install-desktop.sh uninstall
```

removes `~/.local/bin/snview`, `snview-pdf`, `snview-thumbnail`, the menu entry, the
thumbnailer and the MIME registration, then refreshes the desktop and MIME databases.
Your files are untouched.  Converted PDFs stay in `~/.cache/snview-papers/`; clear them
with `rm -rf ~/.cache/snview*`.

**The Papers backend (root).**

```sh
sudo ./papers-backend/install-system.sh uninstall
```

removes `libsndocument.so`, its descriptor and `/usr/share/mime/packages/supernote.xml`.
Restart Papers afterwards; `.note`/`.mark` then have no viewer again (the MIME types
disappear, so GIO treats them as plain files).

**Keeping the backend and dropping the viewer.**  This works, but keep the MIME
registration — it is what makes GIO hand the file to Papers.  `install-system.sh`
installs it system-wide, so only people who removed the backend *and* never installed
it system-wide need the viewer's copy.  Point the file types at Papers with:

```sh
xdg-mime default org.gnome.Papers.desktop application/x-supernote-note
xdg-mime default org.gnome.Papers.desktop application/x-supernote-mark
```

Nothing else is installed: no daemon, no service, no files outside
`~/.local/bin`, `~/.local/share` and `~/.cache`.

## Known limits

* Read-only: no editing and no stroke extraction — layers also carry `TOTALPATH`
  vector data, which is ignored; only the bitmap is decoded.
* Pages are shown in the device's pixel space (1920×2560) at e-ink resolution. A page
  printed at 1200 dpi will not be crisper than the tablet showed it.
* `.mark` needs `pdftoppm` or `mutool`; the PDF is not embedded, so a `.mark` copied
  without its PDF shows ink on blank paper.
* Highlight tints per `colorType` are guessed (the files here only use `0`), and
  underline/strikethrough are drawn as bands since only their boxes are stored.
* Only Manta-era files (`APPLY_EQUIPMENT:N5`, 1920×2560) are exercised here; the older
  X-series `SN_ASA_COMPRESS` path (1404×1872) is implemented but untested.
* Page 5 of `MY.note` is a ruled page holding one small mark — that is
  what the file contains, not a decode failure.
