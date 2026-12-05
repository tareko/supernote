#!/usr/bin/env python3
"""snview-gtk.py — native GTK desktop viewer for Supernote `.note` / `.mark` files.

    snview-gtk.py                     # empty window, use File → Open
    snview-gtk.py MyNotes.note        # open one file
    snview-gtk.py *.note *.mark       # several: they appear in the file list

This is a thin desktop shell over `snview.py` (which does the decoding and the
PDF compositing); GTK only draws the decoded page.  Keys: ←/→ pages, i ink,
l highlights, f fit width, +/- zoom, Ctrl+O open, Ctrl+S save page as PNG.
"""

from __future__ import annotations

import argparse
import os
import sys

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import snformat  # noqa: E402
import snview  # noqa: E402

ZOOM_MODES = ("Fit width", "Fit page", "100%", "200%")


def pixbuf_from_png(data: bytes) -> GdkPixbuf.Pixbuf:
    loader = GdkPixbuf.PixbufLoader()
    loader.write(data)
    loader.close()
    return loader.get_pixbuf()


class Viewer(Gtk.Window):
    def __init__(self, docs: list[snview.Document], index: int = 0):
        super().__init__(title="Supernote Viewer")
        self.set_default_size(1000, 980)
        self.set_border_width(0)
        self.docs = docs
        self.doc_index = index
        self.page = 0
        self.show_ink = True
        self.show_hl = True
        self.zoom = "Fit width"
        self._raw_pb: GdkPixbuf.Pixbuf | None = None
        self._png: bytes | None = None

        icon = os.path.join(HERE, "icon.svg")
        if os.path.exists(icon):
            try:
                self.set_icon_from_file(icon)
            except GLib.Error:
                pass

        header = Gtk.HeaderBar()
        header.set_show_close_button(True)
        header.set_title("Supernote Viewer")
        header.set_subtitle("")
        self.set_titlebar(header)
        self.header = header

        open_btn = Gtk.Button.new_from_icon_name("document-open-symbolic", Gtk.IconSize.BUTTON)
        open_btn.set_tooltip_text("Open a .note / .mark / .pdf (Ctrl+O)")
        open_btn.connect("clicked", self.on_open)
        header.pack_start(open_btn)

        self.prev_btn = Gtk.Button.new_from_icon_name("go-previous-symbolic", Gtk.IconSize.BUTTON)
        self.next_btn = Gtk.Button.new_from_icon_name("go-next-symbolic", Gtk.IconSize.BUTTON)
        self.prev_btn.connect("clicked", lambda *_: self.turn(-1))
        self.next_btn.connect("clicked", lambda *_: self.turn(+1))
        header.pack_start(self.prev_btn)
        header.pack_start(self.next_btn)

        self.page_lbl = Gtk.Label()
        header.set_custom_title(self.page_lbl)

        self.ink_toggle = Gtk.ToggleButton.new_with_label("Ink")
        self.hl_toggle = Gtk.ToggleButton.new_with_label("Highlights")
        self.ink_toggle.set_active(True)
        self.hl_toggle.set_active(True)
        self.ink_toggle.connect("toggled", self.on_toggle)
        self.hl_toggle.connect("toggled", self.on_toggle)
        header.pack_start(self.ink_toggle)
        header.pack_start(self.hl_toggle)

        self.zoom_combo = Gtk.ComboBoxText()
        for mode in ZOOM_MODES:
            self.zoom_combo.append_text(mode)
        self.zoom_combo.set_active(0)
        self.zoom_combo.connect("changed", self.on_zoom)
        header.pack_end(self.zoom_combo)

        self.save_btn = Gtk.Button.new_from_icon_name("document-save-symbolic", Gtk.IconSize.BUTTON)
        self.save_btn.set_tooltip_text("Save this page as PNG (Ctrl+S)")
        self.save_btn.connect("clicked", self.on_save)
        header.pack_end(self.save_btn)

        # file switcher (only useful with several documents)
        self.stack = Gtk.Stack()
        self.scroller = Gtk.ScrolledWindow()
        self.scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.image = Gtk.Image()
        self.scroller.add(self.image)
        self.stack.add_named(self.scroller, "page")

        self.placeholder = Gtk.Label()
        self.placeholder.set_markup("<span size='large'>No document open</span>\n\n"
                                   "Open a <b>.note</b>, <b>.mark</b> or annotated <b>.pdf</b>.")
        self.stack.add_named(self.placeholder, "empty")

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        if len(docs) > 1:
            switcher = Gtk.ComboBoxText()
            for d in docs:
                switcher.append_text(d.name)
            switcher.set_active(index)
            switcher.connect("changed", self.on_switch_doc)
            outer.pack_start(switcher, False, False, 4)
        outer.pack_start(self.stack, True, True, 0)

        self.status = Gtk.Label(label="")
        self.status.set_xalign(0.0)
        self.status.set_margin_start(8)
        self.status.set_margin_end(8)
        self.status.set_margin_top(4)
        self.status.set_margin_bottom(4)
        outer.pack_start(self.status, False, False, 0)
        self.add(outer)

        self.connect("key-press-event", self.on_key)
        self.scroller.connect("size-allocate", lambda *_: self.rescale())
        self.connect("destroy", self.on_destroy)
        self.show_all()
        self._sync_toggles()

        if self.docs:
            self.show_page(0)
        else:
            self.stack.set_visible_child_name("empty")

    def on_destroy(self, *_args) -> None:
        if Gtk.main_level() > 0:            # not when built by --self-test
            Gtk.main_quit()

    # -- state helpers ---------------------------------------------------

    @property
    def doc(self) -> snview.Document | None:
        return self.docs[self.doc_index] if self.docs else None

    def _sync_toggles(self) -> None:
        if not self.doc:
            for w in (self.prev_btn, self.next_btn, self.save_btn, self.ink_toggle, self.hl_toggle,
                      self.zoom_combo):
                w.set_sensitive(False)
            self.page_lbl.set_text("")
            self.header.set_subtitle("")
            self.status.set_text("")
            return
        for w in (self.prev_btn, self.next_btn, self.save_btn, self.ink_toggle, self.hl_toggle,
                  self.zoom_combo):
            w.set_sensitive(True)
        doc = self.doc
        self.ink_toggle.set_sensitive(doc.nb is not None and doc.nb.type == "mark")
        self.hl_toggle.set_sensitive(bool(doc.nb is not None and doc.nb.annotations))
        kinds = {"notebook": "notebook", "annotated-pdf": "PDF + markup",
                 "marks": "ink only", "pdf": "PDF"}
        bits = [kinds.get(doc.kind, doc.kind), f"{doc.page_count} pages"]
        if doc.nb is not None and doc.nb.annotations:
            bits.append(f"{sum(len(v) for v in doc.nb.annotations.values())} highlights")
        self.header.set_subtitle(" · ".join(bits))

    # -- rendering -------------------------------------------------------

    def show_page(self, page: int) -> None:
        doc = self.doc
        if doc is None or not doc.page_count:
            return
        self.page = max(0, min(doc.page_count - 1, page))
        window = self.get_window()
        if window is not None:
            window.set_cursor(Gdk.Cursor.new_from_name(self.get_display(), "wait"))
            while Gtk.events_pending():
                Gtk.main_iteration_do(False)
        try:
            image = doc.page_image(self.page, show_hl=self.show_hl, show_ink=self.show_ink)
        except Exception as exc:                     # noqa: BLE001
            self.status.set_text(f"cannot render page {self.page + 1}: {exc}")
            return
        finally:
            if window is not None:
                window.set_cursor(None)

        self._png = snformat.png_bytes(image)
        self._raw_pb = pixbuf_from_png(self._png)
        self.stack.set_visible_child_name("page")
        self.page_lbl.set_text(f"page {self.page + 1} / {doc.page_count}")
        self.status.set_text(f"{doc.name}"
                             + (f"  ·  annotating {os.path.basename(doc.pdf_path)}" if doc.pdf_path else ""))
        self.rescale()

    def rescale(self) -> None:
        if self._raw_pb is None:
            return
        avail_w = max(200, self.scroller.get_allocated_width() - 24)
        avail_h = max(200, self.scroller.get_allocated_height() - 24)
        pw, ph = self._raw_pb.get_width(), self._raw_pb.get_height()
        if self.zoom == "Fit width":
            w, h = avail_w, int(pw and ph * avail_w / pw)
        elif self.zoom == "Fit page":
            factor = min(avail_w / pw, avail_h / ph)
            w, h = int(pw * factor), int(ph * factor)
        elif self.zoom == "100%":
            w, h = pw, ph
        else:
            w, h = pw * 2, ph * 2
        w, h = max(1, int(w)), max(1, int(h))
        if (w, h) == (pw, ph):
            self.image.set_from_pixbuf(self._raw_pb)
        elif w > 3 * pw:
            self.image.set_from_pixbuf(self._raw_pb)     # avoid absurd upscales
        else:
            self.image.set_from_pixbuf(
                self._raw_pb.scale_simple(w, h, GdkPixbuf.InterpType.BILINEAR))

    def turn(self, delta: int) -> None:
        doc = self.doc
        if doc is None:
            return
        target = self.page + delta
        if 0 <= target < doc.page_count:
            self.show_page(target)

    # -- signal handlers -------------------------------------------------

    def on_toggle(self, *_args) -> None:
        self.show_ink = self.ink_toggle.get_active()
        self.show_hl = self.hl_toggle.get_active()
        self.show_page(self.page)

    def on_zoom(self, *_args) -> None:
        self.zoom = self.zoom_combo.get_active_text() or "Fit width"
        self.rescale()

    def on_switch_doc(self, combo) -> None:
        self.doc_index = max(0, combo.get_active())
        self.page = 0
        self._sync_toggles()
        self.show_page(0)

    def on_key(self, _widget, event) -> bool:
        key = Gdk.keyval_name(event.keyval) or ""
        ctrl = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        if ctrl and key.lower() == "o":
            self.on_open()
            return True
        if ctrl and key.lower() == "s":
            self.on_save()
            return True
        if key in ("Right", "Page_Down", "space"):
            self.turn(+1)
            return True
        if key in ("Left", "Page_Up"):
            self.turn(-1)
            return True
        if key == "Home":
            self.show_page(0)
            return True
        if key == "End":
            self.show_page(self.doc.page_count - 1 if self.doc else 0)
            return True
        if key == "i":
            self.ink_toggle.set_active(not self.ink_toggle.get_active())
            return True
        if key == "l":
            self.hl_toggle.set_active(not self.hl_toggle.get_active())
            return True
        if key == "f":
            self.zoom_combo.set_active(0)
            return True
        if key in ("plus", "equal"):
            self.zoom_combo.set_active(3)
            return True
        if key == "minus":
            self.zoom_combo.set_active(2)
            return True
        return False

    def on_open(self, *_args) -> None:
        dialog = Gtk.FileChooserDialog(title="Open Supernote file", parent=self,
                                       action=Gtk.FileChooserAction.OPEN)
        dialog.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                           Gtk.STOCK_OPEN, Gtk.ResponseType.OK)
        filters = {"Supernote files": ("*.note", "*.mark", "*.pdf"),
                   "Notebooks (*.note)": ("*.note",),
                   "Annotation layers (*.mark)": ("*.mark",),
                   "All files": ("*",)}
        for name, patterns in filters.items():
            f = Gtk.FileFilter()
            f.set_name(name)
            for pat in patterns:
                f.add_pattern(pat)
            dialog.add_filter(f)
        if dialog.run() == Gtk.ResponseType.OK:
            path = dialog.get_filename()
            dialog.destroy()
            try:
                doc = snview.open_document(path)
            except SystemExit as exc:                 # open_document raises SystemExit
                self.status.set_text(str(exc))
                return
            except Exception as exc:                  # noqa: BLE001
                self.status.set_text(f"cannot open {path}: {exc}")
                return
            self.docs.append(doc)
            self.doc_index = len(self.docs) - 1
            self.page = 0
            self._sync_toggles()
            self.show_page(0)
        else:
            dialog.destroy()

    def on_save(self, *_args) -> None:
        if not self._png or not self.doc:
            return
        dialog = Gtk.FileChooserDialog(title="Save page as PNG", parent=self,
                                       action=Gtk.FileChooserAction.SAVE)
        dialog.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                           Gtk.STOCK_SAVE, Gtk.ResponseType.OK)
        dialog.set_current_name(f"{os.path.splitext(self.doc.name)[0]}"
                                f"-page{self.page + 1:02d}.png")
        if dialog.run() == Gtk.ResponseType.OK:
            path = dialog.get_filename()
            with open(path, "wb") as fh:
                fh.write(self._png)
            self.status.set_text(f"saved {path}")
        dialog.destroy()


def self_test(files: list[str]) -> int:
    """Build the window off-screen and render a page — proves the GTK path works."""
    docs = [snview.open_document(f) for f in files]
    viewer = Viewer(docs)
    if not docs:
        return 1
    doc = docs[0]
    viewer.show_page(0)
    pb = viewer._raw_pb
    expected = (doc.nb.width, doc.nb.height) if doc.nb else None
    ok = pb is not None and len(viewer._png or b"") > 1000
    if expected:
        ok = ok and (pb.get_width(), pb.get_height()) == expected
    print(f"GTK self-test: {len(docs)} doc(s), page 1 {pb.get_width()}x{pb.get_height()} "
          f"pixbuf, {len(viewer._png or b'')}B PNG -> {'ok' if ok else 'FAIL'}")
    # ink/highlight toggles and page turns
    if doc.nb is not None and doc.nb.type == "mark":
        viewer.ink_toggle.set_active(False)
        viewer.hl_toggle.set_active(False)
        without = viewer._png
        viewer.ink_toggle.set_active(True)
        viewer.hl_toggle.set_active(True)
        differ = without != viewer._png
        print(f"  ink/highlight toggles change the image: {differ}")
        ok = ok and differ
    if doc.page_count > 1:
        viewer.turn(+1)
        print(f"  page turn: now page {viewer.page + 1}")
    viewer.destroy()
    return 0 if ok else 1


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="snview-gtk",
                                 description="Native GTK viewer for Supernote .note/.mark files")
    ap.add_argument("files", nargs="*", help=".note / .mark / .pdf files")
    ap.add_argument("--self-test", action="store_true",
                    help="render page 1, check the pixbuf and exit (no window)")
    args = ap.parse_args(argv)

    docs = []
    for path in args.files:
        try:
            docs.append(snview.open_document(path))
        except SystemExit as exc:
            print(f"skipping {path}: {exc}", file=sys.stderr)

    if args.self_test:
        return self_test([d.path for d in docs])

    Viewer(docs)
    Gtk.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
