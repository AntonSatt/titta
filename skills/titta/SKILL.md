---
name: titta
description: Take a photo with the bench camera (a USB webcam above the workbench) and look at what the user is building - wiring, solder joints, boards, cables, displays. Use when the user types /titta or asks you to look at, check or see something on the bench, and when a hardware problem they are working on needs eyes.
argument-hint: "[what to look for]"
allowed-tools: Bash(~/.claude/skills/titta/titta-live.py:*), Bash(~/.claude/skills/titta/titta.sh:*), Read
---

# Titta - the bench camera

The user wants you to look for: $ARGUMENTS

If nothing is written above, do not ask: look at whatever the conversation
is about, or briefly describe what is on the bench. Answer in the user's
language.

## Take the photo: live preview (default)

The user sees the live feed in the browser, frames it with zoom, pan and
focus, and presses **Take photo** when it looks right. Run with
`run_in_background`:

```bash
~/.claude/skills/titta/titta-live.py --question "SHORT: WHAT YOU WANT TO SEE"
```

1. Say briefly that the preview is open and that they press Take photo (or
   Space) when it looks good. Then end your turn and wait.
2. When the process finishes: exit 0 means the last line of its output is
   the image path, read it with Read. Exit 2 means the user cancelled, exit
   3 that no photo was taken within 15 minutes. Do not take a new photo on
   your own initiative then.
3. If the user asks in the chat for you to take the photo while the page is
   open: read the address from the process output (`.../?t=TOKEN`) and run
   `curl -s -X POST -H "X-Token: TOKEN" -d '{}' http://127.0.0.1:PORT/take`.

The zoom on the page is done in software, up to 4x (the C920's own zoom only
reaches about 1.2x at 1080p). Take photo saves exactly the crop the user
sees, at the camera's resolution, from the sharpest frame of the last half
second. With max resolution ticked the photo is retaken with
`titta.sh --max` (about 7 s) and cropped to the same area. A curl to `/take`
uses the page's current crop. Focus always starts on autofocus, and manual
focus set on the page is not saved.

Zoom does not create detail. If the object is small in the frame (a board
on a desk half a metre away), distance is what helps: ask the user to hold
it 15-20 cm from the camera or move the camera closer.

## Take the photo directly, without preview

For a new photo with the same framing right after ("check again", "is it
lit now?"), or when the user asks for a quick shot:

```bash
~/.claude/skills/titta/titta.sh
```

The last line is the path. Tell the user briefly every time you take a photo.

| Option | When |
|---|---|
| `--max` | You need detail: the camera's largest resolution (C920: 2304x1536 instead of 1920x1080), about 7 s instead of 3 s |
| `--zoom 2` | The centre of the frame at sensor resolution (2 = half the width) |
| `--focus 150` | The photo is blurry despite autofocus. 0-250 in steps of 5, higher is usually closer on the C920. Saved until `--focus auto` |
| `--focus-once 150` | Same, for this photo only |
| `--camera Integrated` | Another camera than the default (works for both scripts) |
| `--list` | Show the connected cameras |

Read scales large images down, so small details (pin labels, solder joints)
show best with `--max --zoom 2`, or by cropping an area out of a saved
photo:

```bash
ffmpeg -loglevel error -i PHOTO.jpg -vf "crop=800:600:1200:400" -q:v 2 CROP.jpg
```

(`crop=width:height:x:y` in pixels from the top left corner.)

## Answer

1. Answer what the user asked, based on what you actually see, and give the
   next concrete step.
2. If the photo is too blurry, dark or badly angled to tell: say so and ask
   for something precise ("tilt the camera down towards the left half of
   the breadboard", "more light from the side, the solder is glaring").
   Do not guess.
3. What you see is a clue, not a measurement. Pin labels, wire colours and
   solder joints that decide something should be confirmed with a
   multimeter or a pin test before the user powers anything up.
4. If the camera points at the room or the user instead of the bench: say it
   needs to be re-aimed, and do not describe people or the room.

## Privacy

- Only take photos when the user asked for it or is working at the bench
  with you in this conversation. Never in the background or in a loop
  unless they asked for it.
- The preview only listens on 127.0.0.1 and requires a random token.
- Photos are kept in `$XDG_RUNTIME_DIR/titta`, which is cleared on logout.
  Never copy them into a repository, or anywhere else, unless the user asks.
