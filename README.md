# Travel Recap

Turn a year of geotagged photos into a cinematic 60 fps **3D globe travel recap video** — completely locally, with **zero paid APIs** and **zero cloud uploads**.

![Travel Recap Themes Preview — Documentary Editorial and Ultra-Minimal Apple in Map-Only and Photo Modes](docs/preview.jpg)

Works with **any local photo folder** (JPG, PNG, WEBP, iPhone HEIC EXIF) or an optional self-hosted **Immich** server, and ships as a monorepo with:
- **`core/`** — Provider-agnostic clustering, offline GeoNames city resolution, automatic **Flight / Roadtrip / High-Speed Rail** detection, MapLibre GL JS v5 3D globe renderer (`editorial` and `apple` themes), and headless Playwright + FFmpeg encoder (`libx264` or NVIDIA `h264_nvenc`).
- **`web/`** — Container-hosted FastAPI web app (`Docker` / Unraid friendly) with a 3-step self-service UI, Immich sign-in or local folder scan, interactive stop editor, serialized GPU queue, and direct **MP4 download**.
- **`desktop/`** — Standalone desktop launcher (`pywebview`) wrapping the same UI with native OS **Photo Folder** and **Output Folder** pickers.

---

## Highlights
- **100% Photo-Source Agnostic:** Point it at a local directory of photos (`--folder ~/Pictures/2026`), connect to Immich (`--source immich`), or test immediately with `--demo`.
- **Local MP4 Output by Default:** Saves directly to `./output/` (CLI), your chosen folder (Desktop), or a browser download (Web). Uploading to Immich is strictly opt-in (`--upload`).
- **Offline International City Naming:** Powered by GeoNames (`geonamescache` + `reverse_geocoder`) — automatically resolves recognizable global cities without external geocoding APIs.
- **3 Transit Modes:** Elevated flight arcs, winding overland highway roadtrips (OSRM), and smoothed emerald **high-speed rail** corridors (auto-detected from 145–380 km/h GPS corridor kinematics).
- **2 Human-Edited Visual Themes:**
  - `--theme editorial` *(default)* — `Playfair Display` + `DM Sans`, warm film grade & subtle grain, archival print photo frames, ivory/terracotta/sage cartography.
  - `--theme apple` — `Plus Jakarta Sans`, natural satellite tone, borderless cinema photo frames, crisp monochrome cartography.
- **Map-Only Mode (`--no-photos`):** Exclude all photos and animate travelling locations only.
- **Metric & Imperial (`--units km|mi`):** Toggle seamlessly between kilometres and miles.

---

## Quick Start

### 1. CLI (Local Photo Folder — No Immich Required)
```bash
uv venv .venv
uv pip install --python .venv/bin/python -r requirements.txt

# Preview detected itinerary from a local photo folder
./run.sh --folder ~/Pictures/2026 --year 2026 --auto-home --dry-run

# Render a 60 fps 9:16 Documentary Editorial MP4 to ./output/
./run.sh --folder ~/Pictures/2026 --year 2026 --auto-home --theme editorial --units km

# Map-only (no photos), Apple theme, in miles
./run.sh --folder ~/Pictures/2026 --year 2026 --no-photos --theme apple --units mi --duration 35

# Try instantly with synthetic demo data
./run.sh --demo --dry-run
```

### 2. Container-Hosted Web App (Docker / Family Self-Service)
```bash
cd web
docker compose up --build
# Open http://localhost:8080
```
Or run locally without Docker:
```bash
.venv/bin/uvicorn web.app:app --host 0.0.0.0 --port 8080
```

### 3. Standalone Desktop App
```bash
uv pip install --python .venv/bin/python -e ".[desktop]"
.venv/bin/python desktop/app.py
```
Pick any local photo folder + output folder, review stops, and generate your MP4 locally.

---

## Useful CLI Flags
- `--source local|immich|demo` / `--folder <path>` — Select photo source.
- `--year 2025` / `--title "2025, Mapped"` — Override target year and title text.
- `--theme editorial|apple` — Choose Documentary Editorial or Ultra-Minimal Apple theme.
- `--units km|mi` — Switch distance units between kilometres and miles.
- `--no-photos` — Exclude all photos and highlight travelling locations only.
- `--auto-home` — Auto-detect your home base city from photo density.
- `--resolution 1080x1920|1920x1080` / `--duration 40` / `--fps 60` — Output video specs.
- `--itinerary data/itinerary.json` / `--export-itinerary data/itinerary.json` — Hand-edit stop names, dates, or modes (`flight`, `roadtrip`, `train`).
- `--output <file-or-dir>` — Write the MP4 to a custom file path or folder.
- `--remote-gpu` — Offload Stage 3 rendering to a remote NVIDIA GPU container via `ssh` + `tsp` (`h264_nvenc`).
- `--upload` — Opt-in: upload the finished MP4 to Immich after saving locally.

---

## Monorepo Structure
```text
travel-recap/
├── core/                 # Providers (local_folder, immich, demo), clustering, MapLibre v5 renderer, Playwright+FFmpeg encoder
├── web/                  # FastAPI server, 3-step self-service UI, serialized job queue, Dockerfile & docker-compose.yml
├── desktop/              # pywebview native desktop launcher & PyInstaller build script
├── tests/                # Pytest suite (clustering, local EXIF provider, FastAPI web API)
├── .github/workflows/    # CI tests, Docker ghcr.io publishing, desktop release builds
├── main.py / run.sh      # CLI entrypoint
└── remote_render.sh      # Remote GPU worker offload helper
```

## Development & Tests
```bash
.venv/bin/pytest -v
```

## License
MIT — see [LICENSE](LICENSE).
