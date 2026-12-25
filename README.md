<p align="center">
  <img src="docs/logo.png" alt="Travel Recap Logo" width="128" />
</p>

<h1 align="center">Travel Recap</h1>

<p align="center">
  Turn a year of travel photos into a smooth 3D globe video — right on your own computer or home server, with no subscriptions and no cloud uploads.
</p>

![Travel Recap Themes Preview — Documentary Editorial and Ultra-Minimal Apple in Map-Only and Photo Modes](docs/preview.jpg)

## What It Does

- **Works with your photos as they are** — Point it at any local folder of photos (JPG, PNG, WEBP, iPhone HEIC) or sign in to a self-hosted [Immich](https://immich.app) server.
- **Builds your year automatically** — Reads GPS locations and dates from your photos to group trips in chronological order, filter out everyday local photos, and name cities worldwide offline.
- **Distinct flights, roadtrips, and trains** — Draws curved arcs for flights, follows real highways for roadtrips, and tracks high-speed rail corridors across the globe.
- **Two visual styles** — Choose between **Documentary Editorial** (serif headlines, warm film grain, print-style photo frames) and **Ultra-Minimal Apple** (clean geometric sans, borderless photos).
- **Photos or map-only** — Showcase a highlight photo at each destination, or turn photos off to render a clean globe-and-locations video.
- **Edit before you render** — Rename stops (e.g., turning a nearby town into a National Park), switch any leg between flight, roadtrip, or train, hide individual photos, and toggle between **km** and **miles**.
- **Private by default** — Everything runs locally and saves an MP4 straight to your computer (or downloads in your browser). Nothing is uploaded unless you explicitly choose to save a copy back to Immich.

---

## Get Started

### Desktop App (macOS, Windows, Linux)
Download the latest installer from the [**Releases**](https://github.com/willyzha/travel-recap/releases/latest) page:
- **macOS (Apple Silicon):** `TravelRecap-macos-arm64.dmg` — drag to Applications *(first launch: Right-Click → Open)*
- **Windows:** `TravelRecap-windows-x86_64-setup.exe` *(or portable `.zip`)*
- **Linux:** `TravelRecap-linux-x86_64.tar.gz`

Open the app, pick your photo folder and output folder, review your stops, and export your MP4.

### Self-Hosted Web App (Docker)
Run a browser interface for yourself or your family:

```bash
cd web
docker compose up -d
```

Then open `http://localhost:8080`. Supports both NVIDIA GPU acceleration (`h264_nvenc`) and CPU encoding.

### Command Line
```bash
uv venv .venv
uv pip install --python .venv/bin/python -r requirements.txt

# Preview your detected trips from a local photo folder
./run.sh --folder ~/Pictures/2026 --year 2026 --auto-home --dry-run

# Render a vertical 60 fps MP4 to ./output/
./run.sh --folder ~/Pictures/2026 --year 2026 --auto-home --theme editorial --units km

# Render a map-only cut (no photos) in miles
./run.sh --folder ~/Pictures/2026 --year 2026 --no-photos --theme apple --units mi --duration 35
```

Common flags: `--source local|immich|demo`, `--year`, `--title`, `--theme editorial|apple`, `--units km|mi`, `--no-photos`, `--resolution 1080x1920|1920x1080`, `--duration`, `--itinerary <file.json>`, `--output <path>`.

---

## Project Layout & Tests

- `core/` — Clustering, offline geocoding, MapLibre 3D globe scene, and video encoder
- `web/` — FastAPI web app, browser UI, and Docker setup
- `desktop/` — Native desktop wrapper and installer build scripts

Run the test suite with:
```bash
.venv/bin/pytest -v
```

## License
MIT — see [LICENSE](LICENSE).
