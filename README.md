# titta

*titta* is Swedish for "look".

A [Claude Code](https://claude.com/claude-code) skill that gives Claude eyes
on your workbench. Point a USB webcam at the bench, type `/titta` and a live
preview opens in your browser. Frame the shot, press **Take photo**, and
Claude looks at the photo and answers: is the wiring right, which pin is
GPIO10, what is that component, does the solder joint look good.

Code you can always read. Hardware on a breadboard Claude cannot see, and
describing it in text is slow and lossy. The camera closes that gap.

## What it does

- **`/titta [what to look for]`** opens a local page with the live feed.
  Scroll to zoom towards the pointer (up to 4x), drag to pan, double-click to
  zoom in, set autofocus or manual focus, then press **Take photo** (or
  Space). Claude gets exactly the crop you saw, at the camera's full
  resolution, picked from the sharpest frame of the last half second.
- **Max resolution** retakes the photo at the camera's largest still size
  (2304x1536 on a C920) and crops it to the same area. Use it when the board
  lies still and you need to read small print.
- **Quick shots** without the preview: Claude runs `titta.sh` directly for
  follow-ups like "is the LED lit now?".
- Claude is told to treat what it sees as a clue, not a measurement: pin
  labels and wire colours that matter get confirmed with a multimeter before
  anything is powered up.

## Requirements

- Linux with V4L2 (any UVC webcam). Tested with a Logitech C920 on Ubuntu.
- `ffmpeg`, `v4l2-ctl` (package `v4l-utils`) and Python 3.8 or newer, no
  Python packages needed.
- The live preview needs a camera with an MJPEG mode, which almost every UVC
  webcam has. `titta.sh` works without one.
- A browser, opened with `xdg-open`.

## Install

```bash
git clone https://github.com/AntonSatt/titta.git
ln -s "$PWD/titta/skills/titta" ~/.claude/skills/titta
```

The skill expects to live at `~/.claude/skills/titta`. A symlink keeps it
updated with `git pull`.

If your camera is not a C920, set its name (any part of what
`v4l2-ctl --list-devices` shows) in your shell:

```bash
export TITTA_CAMERA="Integrated"
```

## Usage

In Claude Code:

```text
/titta
/titta is the data wire on GPIO3?
```

From a terminal:

```bash
~/.claude/skills/titta/titta.sh --list               # connected cameras
~/.claude/skills/titta/titta.sh                      # one photo, prints the path
~/.claude/skills/titta/titta.sh --max --zoom 2       # full resolution, centre crop
~/.claude/skills/titta/titta-live.py --question "the solder joints"
```

`titta.sh --help` lists every option.

## Privacy

- The preview server only listens on `127.0.0.1` and every request needs a
  random token, so other pages in your browser cannot reach it.
- Photos are written to `$XDG_RUNTIME_DIR/titta` (a tmpfs, cleared on
  logout) and only the 30 newest are kept.
- The skill tells Claude to take photos only when you ask or are working at
  the bench with it, never in the background, and to not describe people or
  the room if the camera points the wrong way.
- Photos you take are sent to Claude like any other image in the
  conversation.

## Notes on the C920

Things learned the hard way, handled by the scripts:

- **Its digital zoom barely zooms at 1080p**, about 1.2x, because it can only
  crop the margin the sensor has beyond 1920 pixels. titta zooms in software
  instead and crops the full-resolution frame.
- **Autofocus turns itself off after manual focus.** Once `focus_absolute`
  has been set, the `uvcvideo` driver restores it whenever a stream starts
  and the camera then disables autofocus. titta turns autofocus back on once
  frames are flowing.
- **2304x1536 has a taller field than 1080p.** Same width, 120 pixels more
  above and below. Crops from the 16:9 preview are mapped onto the centred
  16:9 band of the max-resolution still.
- **Zoom does not create detail.** For small parts, distance is what helps:
  15-20 cm from the camera beats any zoom.

## License

MIT, see [LICENSE](LICENSE).
