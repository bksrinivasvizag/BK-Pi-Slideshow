#!/bin/sh
set -eu
: "${NAS_MOUNT:?Set NAS_MOUNT to the mounted share}"
: "${NAS_IMAGES:?Set NAS_IMAGES to an image folder on that share}"
mountpoint -q -- "$NAS_MOUNT" || { echo 'NAS offline; local slideshow retained.'; exit 0; }
root=$(realpath -e -- "$NAS_MOUNT")
src=$(realpath -e -- "$NAS_IMAGES")
case "$src/" in "$root/"*) ;; *) echo 'Image folder must be inside the mounted share.' >&2; exit 1;; esac
dest=/var/lib/pi-zero-slideshow/images
mkdir -p "$dest"
rsync -rt --exclude='*/' --include='*.[jJ][pP][gG]' --include='*.[jJ][pP][eE][gG]' --include='*.[pP][nN][gG]' --exclude='*' -- "$src/" "$dest/"
