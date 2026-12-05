#!/usr/bin/env bash
# install-desktop.sh — make snview a proper Linux desktop app.
#
#   ./install-desktop.sh              install (or refresh) the app
#   ./install-desktop.sh uninstall    remove it again
#
# Installs, all inside your home directory:
#   ~/.local/bin/snview                                launcher (GTK window, or browser app-mode)
#   ~/.local/share/applications/snview.desktop         app menu entry + "Open with" handler
#   ~/.local/share/mime/packages/supernote.xml         application/x-supernote-note / -mark types
#
# Nothing outside $HOME is touched and no root is needed.
set -euo pipefail

here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
bindir="$HOME/.local/bin"
appdir="$HOME/.local/share/applications"
mimedir="$HOME/.local/share/mime/packages"
entry="$appdir/snview.desktop"
mimefile="$mimedir/supernote.xml"
launcher="$bindir/snview"

# icon: a real file keeps the menu entry independent of icon theme coverage
icon="$here/icon.svg"

write_entry() {
	mkdir -p "$appdir"
	cat >"$entry" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=Supernote Viewer
GenericName=E-ink notebook viewer
Comment=View Supernote .note notebooks and .mark-annotated PDFs
Exec=$launcher %F
Icon=$icon
Terminal=false
Categories=Office;Viewer;
MimeType=application/x-supernote-note;application/x-supernote-mark;
Keywords=supernote;note;mark;notebook;eink;ratta;
Actions=openaspdf;
StartupNotify=true
StartupWMClass=snview-gtk.py

[Desktop Action openaspdf]
Name=Open as PDF in Papers
Exec=$bindir/snview-pdf %f
EOF
}

thumbnailer="$HOME/.local/share/thumbnailers/snview.thumbnailer"

write_thumbnailer() {
	mkdir -p "$HOME/.local/share/thumbnailers"
	cat >"$thumbnailer" <<EOF
[Thumbnailer Entry]
Version=1.0
TryExec=$bindir/snview-thumbnail
Exec=$bindir/snview-thumbnail %i %o %s
MimeType=application/x-supernote-note;application/x-supernote-mark;
EOF
}

write_mime() {
	mkdir -p "$mimedir"
	cat >"$mimefile" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<mime-info xmlns="http://www.freedesktop.org/standards/shared-mime-info">
  <mime-type type="application/x-supernote-note">
    <comment>Supernote notebook</comment>
    <comment xml:lang="en">Supernote notebook</comment>
    <glob pattern="*.note" weight="60"/>
    <icon name="x-office-document"/>
  </mime-type>
  <mime-type type="application/x-supernote-mark">
    <comment>Supernote PDF annotation layer</comment>
    <comment xml:lang="en">Supernote PDF annotation layer</comment>
    <glob pattern="*.mark" weight="60"/>
    <icon name="x-office-document"/>
  </mime-type>
</mime-info>
EOF
}

refresh_caches() {
	command -v update-mime-database >/dev/null && update-mime-database "$HOME/.local/share/mime" 2>/dev/null || true
	command -v update-desktop-database >/dev/null && update-desktop-database "$appdir" 2>/dev/null || true
}

install_app() {
	chmod +x "$here/snview" "$here/snview-pdf" "$here/snview-thumbnail" \
		"$here/snview.py" "$here/snview-gtk.py" 2>/dev/null || true
	mkdir -p "$bindir"
	ln -sfn "$here/snview" "$launcher"
	ln -sfn "$here/snview-pdf" "$bindir/snview-pdf"
	ln -sfn "$here/snview-thumbnail" "$bindir/snview-thumbnail"
	write_entry
	write_mime
	write_thumbnailer
	refresh_caches
	# make snview the default handler for the two Supernote types
	if command -v xdg-mime >/dev/null; then
		xdg-mime default snview.desktop application/x-supernote-note 2>/dev/null || true
		xdg-mime default snview.desktop application/x-supernote-mark 2>/dev/null || true
	fi
	echo "installed:"
	echo "  launcher  $launcher -> $here/snview"
	echo "  menu      $entry"
	echo "  mime      $mimefile"
	echo "  thumbs    $thumbnailer"
	echo
	echo "Try it:  snview ~/workspace/supernote/20261202_Outline.note"
	echo "In Papers:  snview-pdf ~/workspace/supernote/'healthcare under siege in Gaza.pdf.mark'"
	echo "Double-clicking a .note/.mark file should now open the viewer."
	echo
	echo "After installing the Papers backend (sudo, see papers-backend/), Papers itself"
	echo "handles .note/.mark, so you can make it the default handler:"
	echo "  xdg-mime default org.gnome.Papers.desktop application/x-supernote-note"
	echo "  xdg-mime default org.gnome.Papers.desktop application/x-supernote-mark"
	echo "Remove with: $0 uninstall"
}

uninstall_app() {
	rm -f "$entry" "$mimefile" "$thumbnailer" \
		"$bindir/snview-pdf" "$bindir/snview-thumbnail" "$launcher"
	refresh_caches
	echo "removed launcher, menu entry and mime type."
}

case "${1:-install}" in
	install) install_app ;;
	uninstall) uninstall_app ;;
	-h|--help) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//' ;;
	*) echo "usage: $0 [install|uninstall]" >&2; exit 2 ;;
esac
