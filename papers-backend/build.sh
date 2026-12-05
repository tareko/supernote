#!/bin/sh
# build.sh — build the Supernote document backend for GNOME Papers.
#
# Produces dist/libsndocument.so and dist/supernote.papers-backend.
# Install with ./install-system.sh (one sudo); until then you can try them with
# PPS_BACKENDS_DIR=dist, but Papers is AppArmor-confined and will refuse modules
# outside the system library paths.
#
# Needs: gcc, pkg-config, and headers for glib/gio/gmodule/gdk-pixbuf/cairo/
# json-glib (libjson-glib-dev) — plus the running Papers' libppsdocument.
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
viewer=$(CDPATH= cd -- "$here/.." && pwd)
dist="$here/dist"

# libppsdocument ships only a versioned .so in the runtime package
pps=$(ls /usr/lib/*/libppsdocument-4.0.so.6 2>/dev/null | head -1 || true)
if [ -z "$pps" ]; then
	echo "build.sh: libppsdocument-4.0.so.6 not found — is Papers installed?" >&2
	exit 1
fi

mkdir -p "$dist"

set -- $(pkg-config --cflags glib-2.0 gio-2.0 gobject-2.0 gmodule-2.0 cairo gdk-pixbuf-2.0 json-glib-1.0)
cflags="$*"

echo "==> compiling libsndocument.so"
gcc -shared -fPIC -O2 -Wall -Wextra -Wno-unused-parameter \
	-DSNVIEW_DIR="\"$viewer\"" \
	-I"$here/include" $cflags \
	-o "$dist/libsndocument.so" "$here/sndocument.c" \
	$(pkg-config --libs glib-2.0 gio-2.0 gobject-2.0 gmodule-2.0 cairo gdk-pixbuf-2.0 json-glib-1.0) \
	-l:libppsdocument-4.0.so.6

echo "==> writing descriptor"
cat >"$dist/supernote.papers-backend" <<'EOF'
[Papers Backend]
Module=sndocument
TypeDescription=Supernote notebooks and annotations
MimeType=application/x-supernote-note;application/x-supernote-mark;
EOF

echo "==> building the probe (talks to the module via Papers' factory API)"
set -- $(pkg-config --cflags glib-2.0 gio-2.0 gobject-2.0 gmodule-2.0 cairo gdk-pixbuf-2.0 json-glib-1.0)
gcc -O2 -Wall -Wextra -Wno-unused-parameter -I"$here/include" $* \
	$(pkg-config --cflags gtk4) \
	-o "$dist/papers-probe" "$here/probe.c" \
	$(pkg-config --libs glib-2.0 gio-2.0 gobject-2.0 gmodule-2.0 cairo gdk-pixbuf-2.0) \
	-l:libppsdocument-4.0.so.6

echo "==> checking the module exports what Papers looks for"
if nm -D --defined-only "$dist/libsndocument.so" | grep -q pps_backend_query_type; then
	echo "    pps_backend_query_type: present"
else
	echo "    pps_backend_query_type MISSING" >&2
	exit 1
fi

echo
echo "built: $dist/libsndocument.so"
echo "install (needs root): ./install-system.sh"
echo "then restart Papers and open a .note / .mark directly"
