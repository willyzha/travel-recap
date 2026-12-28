<p align="center">
  <img src="docs/logo.png" alt="Travel Recap Logo" width="128" />
</p>

<h1 align="center">Travel Recap</h1>

<p align="center">
  Turn a year of travel photos into a 3D globe video — right on your own computer, with no subscriptions and no cloud uploads.
</p>

<p align="center">
  <a href="https://github.com/willyzha/travel-recap/releases/latest/download/TravelRecap-windows-x86_64-setup.exe"><strong>Download for Windows</strong></a> ·
  <a href="https://github.com/willyzha/travel-recap/releases/latest/download/TravelRecap-macos-arm64.dmg"><strong>Download for macOS</strong></a> ·
  <a href="https://github.com/willyzha/travel-recap/releases/latest/download/TravelRecap-linux-x86_64.tar.gz"><strong>Download for Linux</strong></a> ·
  <a href="https://github.com/willyzha/travel-recap/releases/latest">All Releases</a>
</p>

---

## Example Output

<table>
  <tr>
    <td align="center" width="64%">
      <strong>Horizontal (16:9 — Widescreen / TV / YouTube)</strong><br /><br />
      <img src="docs/demo.webp" alt="Travel Recap 16:9 horizontal animation preview" width="520" /><br />
      <sub><a href="docs/sample-travel-recap.mp4">Download 18 fps Horizontal MP4 (6.2 MB)</a></sub>
    </td>
    <td align="center" width="36%">
      <strong>Vertical (9:16 — Reels / Stories / Phones)</strong><br /><br />
      <img src="docs/demo-vertical.webp" alt="Travel Recap 9:16 vertical animation preview" width="230" /><br />
      <sub><a href="docs/sample-travel-recap-vertical.mp4">Download 18 fps Vertical MP4 (6.4 MB)</a></sub>
    </td>
  </tr>
</table>

<p align="center">
  <sub>Both samples rendered with Travel Recap's built-in demo trips (flights, roadtrips, high-speed rail, and the slow 360° rotating Earth summary).</sub>
</p>

---

## Download & Install

Grab the [**latest release**](https://github.com/willyzha/travel-recap/releases/latest) for your computer — no Python or extra tools required:

| Platform | Download | Setup Notes |
|---|---|---|
| **Windows (x64)** | [**TravelRecap-windows-x86_64-setup.exe**](https://github.com/willyzha/travel-recap/releases/latest/download/TravelRecap-windows-x86_64-setup.exe) | Standard installer — or download the [**portable `.zip`**](https://github.com/willyzha/travel-recap/releases/latest/download/TravelRecap-windows-x86_64.zip). If Windows SmartScreen appears, click **More info → Run anyway**. |
| **macOS (Apple Silicon)** | [**TravelRecap-macos-arm64.dmg**](https://github.com/willyzha/travel-recap/releases/latest/download/TravelRecap-macos-arm64.dmg) | Drag **TravelRecap** to Applications. On first launch (macOS 15+), open **System Settings → Privacy & Security → Open Anyway** *(or run `xattr -cr /Applications/TravelRecap.app` in Terminal)*. |
| **Linux (x64)** | [**TravelRecap-linux-x86_64.tar.gz**](https://github.com/willyzha/travel-recap/releases/latest/download/TravelRecap-linux-x86_64.tar.gz) | Extract the archive and run `./TravelRecap`. |

---

## How to Use It

Travel Recap walks you through three quick steps:

### 1. Choose Your Photos & Style
- **Local Photo Folder:** Click **Browse…** and pick any folder of photos on your computer (supports `JPG`, `PNG`, `WEBP`, and iPhone `HEIC`). Travel Recap reads the GPS location and date straight from your photos.
- **Immich Server:** Switch to the **Immich Server** tab, enter your server URL, and sign in with your email & password (or an API key). Only lightweight map coordinates and thumbnails are fetched — original files are never downloaded.
- **Just want to try it?** Pick the **Demo Trips** tab to see a full run without connecting any photos.
- Pick your **Year**, **Title**, **Style**, **Units** (`km` or `mi`), **Aspect Ratio** (`9:16 Vertical` for Reels/Stories or `16:9 Horizontal` for TV/YouTube), and click **Scan Trips →**.

> **Tip — Fine-tuning in Advanced Options:**
> Open **Advanced Options** if you want to adjust how trips are grouped:
> - **Trip Detail Preset:** Switch between **Major Trips** (default — focuses on flights & longer roadtrips), **Balanced** (includes weekend trips), or **Detailed** (includes day trips).
> - **Secondary Home Base / Frequent Hub:** Split your time between two cities? Add your second city here so its suburbs stay grouped cleanly.
> - **Photo Subject Filter:** Choose between any photo, scenic landscape-only photos, or photos with a specific person (Immich).
> - **Satellite Imagery:** Defaults to uniform **Sentinel-2 Cloudless** imagery (no ocean mosaic seams or zoom shading shifts), with **ESRI World Imagery (Classic)** still selectable here.
> - Every advanced option has its own **↺ Reset** button if you want to go back to defaults.

### 2. Review & Refine Your Stops
Auto-detection gets you ~90% of the way there, and Step 2 lets you polish the final 10%:
- **Rename stops** — e.g., change a nearby town name to a National Park or landmark.
- **Switch transit mode** — change any leg between **Flight**, **Roadtrip**, or **Train**.
- **Insert, reorder, or remove stops** — click **+ Add Stop** (or `+` on any row) to insert a missing city with offline search, use `▲` / `▼` to reorder, or `×` to remove a stop.
- **Change or upload photos** — click any stop's thumbnail (or **Change**) to pick a different photo from that trip, upload a custom photo from your computer, or skip the photo for that stop.

### 3. Generate & Save Your Video
- Click **Generate Video →** to render your MP4 (uses your computer's GPU for the 3D globe automatically when available, and you can click **Cancel Render** anytime).
- Once finished, preview your video right inside the app, click **Show in Folder** or **Download MP4** to save it, or optionally click **Save Copy to My Immich** if you signed in with Immich.

---

## Visual Styles & Modes

Choose between **Documentary Editorial** (serif typography, subtle film grain, print-style photo cards) and **Ultra-Minimal Apple** (modern geometric sans, borderless photos) — with either **Highlight Photos** or **Map-Only** locations, ending on a split-screen summary with a slow 360° rotating globe showing every path you took.

![Travel Recap Themes Preview — Documentary Editorial and Ultra-Minimal Apple in Map-Only and Photo Modes](docs/preview.jpg)

---

## Privacy First

- **Runs 100% locally:** Your photos, GPS history, and videos never get uploaded to any third-party service.
- **Offline city naming:** City names are resolved locally on your computer with zero external geocoding API calls.
- **No accidental uploads:** Finished videos are saved straight to your chosen folder (or browser download). Immich upload only happens if you explicitly click it.

---

## Self-Hosting & Command Line (Advanced)

<details>
<summary><strong>Run as a Self-Hosted Web App (Docker)</strong></summary>

Host Travel Recap on your home server so anyone in your family can generate their own recap from a browser (supports NVIDIA GPU `h264_nvenc` or CPU encoding):

```bash
cd web
docker compose up -d
```

Then open `http://localhost:8080`.

</details>

<details>
<summary><strong>Run from the Command Line (Python)</strong></summary>

```bash
uv venv .venv
uv pip install --python .venv/bin/python -r requirements.txt

# Preview detected trips from a local photo folder
./run.sh --folder ~/Pictures/2026 --year 2026 --auto-home --dry-run

# Render a vertical 30 fps MP4 to ./output/
./run.sh --folder ~/Pictures/2026 --year 2026 --auto-home --theme editorial --units km

# Render a map-only cut (no photos) in miles
./run.sh --folder ~/Pictures/2026 --year 2026 --no-photos --theme apple --units mi --duration 35
```

Common flags: `--source local|immich|demo`, `--year`, `--title`, `--theme editorial|apple`, `--units km|mi`, `--basemap sentinel|esri`, `--no-photos`, `--resolution 1080x1920|1920x1080`, `--fps 30|60`, `--duration`, `--itinerary <file.json>`, `--output <path>`.

Run the test suite with `.venv/bin/pytest -v`.

</details>

---

## Credits & License

- Satellite imagery: [Sentinel-2 Cloudless 2024](https://s2maps.eu) by EOX IT Services GmbH (CC BY 4.0) & Esri World Imagery
- 3D Globe rendering: [MapLibre GL JS](https://maplibre.org) · Offline geocoding: GeoNames · Overland routing: OSRM

MIT — see [LICENSE](LICENSE).
