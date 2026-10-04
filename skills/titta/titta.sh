#!/usr/bin/env bash
# titta.sh - grab a still from a USB webcam and print the path to the image.
#
# Usage: titta.sh [--max] [--zoom N] [--focus N|auto] [--focus-once N]
#                 [--camera NAME] [--out FILE] [--list] [--device]
#
#   --max           largest resolution the camera offers (C920: 2304x1536
#                   uncompressed, about 7 s), otherwise 1920x1080 MJPEG
#   --zoom N        crop the centre to 1/N of width and height, keeping sensor pixels
#   --focus N       manual focus 0-250, saved until "--focus auto"
#   --focus auto    back to autofocus
#   --focus-once N  manual focus for this shot only, not saved
#   --camera NAME   part of the name in "v4l2-ctl --list-devices"
#                   (default: $TITTA_CAMERA, or C920)
#   --out FILE      save here instead of the private temp directory
#   --list          list connected cameras and exit
#   --device        print the camera's /dev/videoN and exit
#
# Images go to $XDG_RUNTIME_DIR/titta (tmpfs, cleared on logout) and the 30
# newest are kept. Only the path goes to stdout, everything else to stderr.

set -euo pipefail

camera="${TITTA_CAMERA:-C920}"
max=0
zoom=""
focus=""
focus_once=""
out=""
device_only=0
focus_file="${XDG_CONFIG_HOME:-$HOME/.config}/titta/focus"
image_dir="${XDG_RUNTIME_DIR:-/tmp/titta-$UID}/titta"
keep=30

die() { echo "titta: $*" >&2; exit 1; }

list_cameras() {
    v4l2-ctl --list-devices 2>/dev/null | grep -v '^\s*/dev/media' >&2 || true
}

# The first /dev/videoN under a camera with a matching name is the capture node.
find_device() {
    v4l2-ctl --list-devices 2>/dev/null | awk -v name="$1" '
        /^[^ \t]/ { hit = index($0, name) > 0; next }
        hit && /\/dev\/video/ { gsub(/[ \t]/, ""); print; exit }'
}

# Frame sizes for one pixel format, for example sizes MJPG.
sizes() {
    v4l2-ctl -d "$device" --list-formats-ext 2>/dev/null | awk -v fmt="'$1'" '
        /\[[0-9]+\]:/ { current = $2; next }
        current == fmt && /Size: Discrete/ { print $3 }' | sort -u
}

largest() { awk -Fx '{ print $1 * $2, $0 }' | sort -n | tail -1 | cut -d' ' -f2; }

# Kernels before 5.x call the autofocus control focus_auto.
set_autofocus() {
    v4l2-ctl -d "$device" -c focus_automatic_continuous="$1" 2>/dev/null \
        || v4l2-ctl -d "$device" -c focus_auto="$1" 2>/dev/null
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --max) max=1 ;;
        --zoom) zoom="${2:?--zoom needs a number}"; shift ;;
        --focus) focus="${2:?--focus needs a number or auto}"; shift ;;
        --focus-once) focus_once="${2:?--focus-once needs a number}"; shift ;;
        --camera) camera="${2:?--camera needs a name}"; shift ;;
        --out) out="${2:?--out needs a file}"; shift ;;
        --list) list_cameras; exit 0 ;;
        --device) device_only=1 ;;
        -h|--help) awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0" >&2; exit 0 ;;
        *) die "unknown option: $1 (see --help)" ;;
    esac
    shift
done

command -v ffmpeg >/dev/null || die "ffmpeg is missing"
command -v v4l2-ctl >/dev/null || die "v4l2-ctl is missing (package v4l-utils)"

device="$(find_device "$camera")"
if [[ -z "$device" ]]; then
    echo "titta: no camera named '$camera'. Connected cameras:" >&2
    list_cameras
    exit 1
fi
if (( device_only )); then
    echo "$device"
    exit 0
fi

valid_focus() { [[ "$1" =~ ^[0-9]+$ ]] && (( 10#$1 <= 250 )); }

# A saved manual focus applies until it is cleared with "--focus auto".
if [[ "$focus" == "auto" ]]; then
    rm -f "$focus_file"
elif [[ -n "$focus" ]]; then
    valid_focus "$focus" || die "--focus must be 0-250 or auto"
    mkdir -p "$(dirname "$focus_file")"
    echo "$((10#$focus))" > "$focus_file"
fi
focus_value=""
if [[ -n "$focus_once" ]]; then
    valid_focus "$focus_once" || die "--focus-once must be 0-250"
    focus_value=$((10#$focus_once))
elif [[ -f "$focus_file" ]]; then
    focus_value="$(<"$focus_file")"
fi
if [[ -n "$focus_value" ]]; then
    # Two calls: focus_absolute is locked while autofocus is on.
    { set_autofocus 0 && v4l2-ctl -d "$device" -c focus_absolute="$focus_value"; } 2>/dev/null \
        || echo "titta: the camera does not take manual focus, carrying on" >&2
    focus_info="manual $focus_value"
else
    focus_info="auto"
fi

# Pick a mode: 1920x1080 MJPEG if there is one, the largest size with --max.
mjpeg_sizes="$(sizes MJPG)"
warmup=2.5
if (( max )); then
    # Largest area wins, MJPEG before YUYV at the same size since it is faster.
    read -r _ _ size pixfmt < <({ sizes MJPG | sed 's/$/ MJPG/'; sizes YUYV | sed 's/$/ YUYV/'; } \
        | awk '{ split($1, d, "x"); print d[1] * d[2], ($2 == "MJPG"), $1, $2 }' \
        | sort -n -k1,1 -k2,2 | tail -1) || true
    [[ -n "${size:-}" ]] || die "could not read the camera's resolutions"
    if [[ "$pixfmt" == "YUYV" ]]; then
        # Uncompressed full resolution is slow (C920: 2 fps), give exposure 3 s.
        format=(-input_format yuyv422 -video_size "$size")
        warmup=3
    else
        format=(-input_format mjpeg -video_size "$size")
    fi
elif grep -qx 1920x1080 <<<"$mjpeg_sizes"; then
    format=(-input_format mjpeg -video_size 1920x1080)
elif [[ -n "$mjpeg_sizes" ]]; then
    format=(-input_format mjpeg -video_size "$(largest <<<"$mjpeg_sizes")")
else
    format=()
fi

filter=()
if [[ -n "$zoom" ]]; then
    [[ "$zoom" =~ ^[0-9]+([.][0-9]+)?$ ]] || die "--zoom must be a number, for example 2"
    filter=(-vf "crop=trunc(iw/$zoom/2)*2:trunc(ih/$zoom/2)*2")
fi

if [[ -z "$out" ]]; then
    mkdir -p -m 700 "$image_dir"
    out="$image_dir/titta-$(date +%Y%m%d-%H%M%S-%3N).jpg"
fi

if [[ "$focus_info" == "auto" ]]; then
    # uvcvideo restores a previously set focus_absolute when the stream starts,
    # and the C920 then turns autofocus off. Turn it back on once frames flow.
    ( sleep 0.7; set_autofocus 1 || true ) >/dev/null 2>&1 &
fi

if ! log="$(timeout 20 ffmpeg -hide_banner -loglevel error -y -f v4l2 "${format[@]}" \
        -i "$device" -ss "$warmup" -frames:v 1 "${filter[@]}" -q:v 2 "$out" 2>&1)"; then
    if grep -qi 'busy' <<<"$log"; then
        die "camera $device is in use by another program, close it and try again"
    fi
    die "ffmpeg failed: $log"
fi
wait || true
[[ -s "$out" ]] || die "no image was written to $out"

# Keep the newest images in the temp directory.
if [[ "$out" == "$image_dir"/* ]]; then
    ls -1t "$image_dir"/titta-*.jpg 2>/dev/null | tail -n +$((keep + 1)) | xargs -r rm -f --
fi

echo "titta: $camera ($device), focus $focus_info${zoom:+, zoom $zoom}" >&2
echo "$out"
