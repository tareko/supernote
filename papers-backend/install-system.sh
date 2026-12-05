#!/bin/sh
# install-system.sh — install the Supernote backend where Papers may load it.
#
# Papers is AppArmor-confined on Ubuntu: the profile (/etc/apparmor.d/usr.bin.papers)
# grants "owner @{HOME}/** rw" but no "m", so a backend module in your home or in
# /tmp is refused ("file_mmap ... denied_mask=m" in the audit log).  abstractions/base
# does grant
#     /{usr/,}lib/@{multiarch}/**.so*   mr,
# so a module installed under /usr/lib/<multiarch>/papers/<abi>/backends/ loads
# exactly like the built-in PDF/TIFF/DjVu backends — no env var, no launcher, and
# no profile change.  The backend decodes in process, so the profile's exec/.py
# restrictions do not matter.
#
# Usage:
#   ./install-system.sh              install into the system backends dir (needs sudo)
#   ./install-system.sh --print      only show the commands, change nothing
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
dist="$here/dist"

if [ ! -f "$dist/libsndocument.so" ]; then
	echo "==> building first"
	"$here/build.sh" >/dev/null
fi

backends=$(ls -d /usr/lib/*/papers/*/backends 2>/dev/null | head -1)
if [ -z "$backends" ]; then
	echo "install-system.sh: no papers backend directory found (is Papers installed?)" >&2
	exit 1
fi

mode=${1:-install}

case "$mode" in
--print)
	cat <<EOF
sudo install -m 755 "$dist/libsndocument.so" "$backends/libsndocument.so"
sudo install -m 644 "$dist/supernote.papers-backend" "$backends/supernote.papers-backend"
# then restart Papers and open a .note / .mark directly
EOF
	;;
install)
	if ! command -v sudo >/dev/null 2>&1; then
		echo "install-system.sh: no sudo on PATH; run these commands as root:" >&2
		exec "$0" --print >&2
	fi
	if ! sudo -n true 2>/dev/null; then
		echo "==> sudo will ask for your password (installing into $backends)"
	fi
	set -x
	sudo install -m 755 "$dist/libsndocument.so" "$backends/libsndocument.so"
	sudo install -m 644 "$dist/supernote.papers-backend" "$backends/supernote.papers-backend"
	set +x
	echo
	echo "installed.  Papers scans that directory at startup, so restart it and open a"
	echo "Supernote file directly:"
	echo "    papers \"$(cd "$here/../.." && pwd)/20261202_Outline.note\""
	echo "    papers \"$(cd "$here/../.." && pwd)/healthcare under siege in Gaza.pdf.mark\""
	echo "remove with:  sudo rm $backends/libsndocument.so $backends/supernote.papers-backend"
	;;
*)
	echo "usage: $0 [install|--print]" >&2
	exit 2
	;;
esac
