# syncslide_for_OBS

SyncSlide for OBS is a lightweight desktop tool that creates a live-updating slideshow for OBS using a Browser Source.

## Features

- Auto-updating slideshow
- Images (jpg, png, webp), animated GIFs and videos (mp4, mov, m4v, webm, ogv)
- Videos and GIFs can play to the end (short clips repeat until the slide duration is reached)
- Optional video muting
- Multi-folder playlist
- Shuffle mode with a fixed order, "Reshuffle now" and an optional on-screen counter (e.g. `5/120`)
- Adjustable slide duration
- Adjustable fade duration
- Contain / cover fit mode
- Local Browser Source URL for OBS

## Shuffle mode

Shuffle mode shuffles the full list once and then keeps that order: every file is shown once per loop, and the next loop repeats the same order. The order is saved by the app, so it survives restarts, and the slideshow remembers its place across OBS refreshes.

- **New files** are slotted in at random spots in the part of the current loop that hasn't been shown yet, and keep that spot in later loops.
- **Show new files next** (optional) plays new files right away; when the loop later reaches their spot, they are skipped so nothing repeats.
- **Reshuffle now** makes a new order and starts a fresh loop.
- **Shuffle counter** shows the position in the current loop, e.g. `5/120`.

## Local development

```bash
pip install -r requirements.txt
python syncslide_obs_app.py
```

## GitHub Actions builds

This repo includes GitHub Actions workflows for:

- Windows EXE
- macOS APP + DMG

You can run them from the Actions tab or create a version tag like `v1.0.0`.

## OBS usage

1. Start the app
2. Add your image folders
3. Click Start
4. In OBS, add a Browser Source using:

```text
http://127.0.0.1:3210
```
