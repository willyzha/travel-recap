#!/usr/bin/env bash
# Offload Stage 3 (MapLibre 3D Globe + FFmpeg NVENC) to remote GPU container via SSH + tsp.
# Keeps .env / credentials strictly local — syncs only core/ renderer code, data/trip_data.json,
# assets/photos/, and optional AUDIO_PATH.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

REMOTE_HOST="${GPU_WORKER_HOST:-gpu-worker}"
REMOTE_DIR="/work/travel-rewind-2026"
REMOTE_PYTHON="/opt/gpu-venv/bin/python3"
TS_SOCK="/work/.tsp.sock"

if [[ -f ".env" ]]; then
  YEAR="$(grep -E '^YEAR=' .env | tail -n1 | cut -d= -f2- || echo 2026)"
  OUTPUT_RESOLUTION="$(grep -E '^OUTPUT_RESOLUTION=' .env | tail -n1 | cut -d= -f2- || echo 1080x1920)"
  FPS="$(grep -E '^FPS=' .env | tail -n1 | cut -d= -f2- || echo 30)"
  DURATION_SEC="$(grep -E '^DURATION_SEC=' .env | tail -n1 | cut -d= -f2- || echo 45)"
  INTRO_SEC="$(grep -E '^INTRO_SEC=' .env | tail -n1 | cut -d= -f2- || echo 2.5)"
  OUTRO_SEC="$(grep -E '^OUTRO_SEC=' .env | tail -n1 | cut -d= -f2- || echo 14.0)"
  SHOW_PHOTOS="$(grep -E '^SHOW_PHOTOS=' .env | tail -n1 | cut -d= -f2- || echo true)"
  THEME="$(grep -E '^THEME=' .env | tail -n1 | cut -d= -f2- || echo editorial)"
  UNITS="$(grep -E '^UNITS=' .env | tail -n1 | cut -d= -f2- || echo km)"
  BASEMAP="$(grep -E '^BASEMAP=' .env | tail -n1 | cut -d= -f2- || echo sentinel)"
  AUDIO_PATH="$(grep -E '^AUDIO_PATH=' .env | tail -n1 | cut -d= -f2- || true)"
else
  YEAR="2026"
  OUTPUT_RESOLUTION="1080x1920"
  FPS="30"
  DURATION_SEC="45"
  INTRO_SEC="2.5"
  OUTRO_SEC="14.0"
  SHOW_PHOTOS="true"
  THEME="editorial"
  UNITS="km"
  BASEMAP="sentinel"
  AUDIO_PATH=""
fi

EXTRA_ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --year) YEAR="$2"; shift 2 ;;
    --resolution) OUTPUT_RESOLUTION="$2"; EXTRA_ARGS+=("$1" "$2"); shift 2 ;;
    --fps) FPS="$2"; EXTRA_ARGS+=("$1" "$2"); shift 2 ;;
    --duration) DURATION_SEC="$2"; EXTRA_ARGS+=("$1" "$2"); shift 2 ;;
    --outro) OUTRO_SEC="$2"; EXTRA_ARGS+=("$1" "$2"); shift 2 ;;
    --theme) THEME="$2"; shift 2 ;;
    --units) UNITS="$2"; shift 2 ;;
    --basemap) BASEMAP="$2"; shift 2 ;;
    --no-photos) SHOW_PHOTOS="false"; shift ;;
    *) EXTRA_ARGS+=("$1"); shift ;;
  esac
done

OUT_SUFFIX=""
if [[ "${SHOW_PHOTOS,,}" == "false" || "${SHOW_PHOTOS}" == "0" ]]; then
  OUT_SUFFIX="-map-only"
fi
OUT_FILENAME="travel-recap-${YEAR}-${OUTPUT_RESOLUTION}-${THEME}${OUT_SUFFIX}.mp4"
REMOTE_OUT="${REMOTE_DIR}/output/${OUT_FILENAME}"

if [[ ! -f "data/trip_data.json" ]]; then
  echo "Error: data/trip_data.json not found. Run Stage 1 first." >&2
  exit 1
fi

echo "[Remote GPU] Syncing Stage 3 files & assets to ${REMOTE_HOST}:${REMOTE_DIR} (excluding .env & .venv)..."
ssh "$REMOTE_HOST" "mkdir -p ${REMOTE_DIR}/{core,data,assets/photos,output}"

rsync -az --delete \
  --include='/core/' \
  --include='/core/__init__.py' \
  --include='/core/config.py' \
  --include='/core/models.py' \
  --include='/core/render_video.py' \
  --include='/core/renderer/' \
  --include='/core/renderer/**' \
  --include='/data/' \
  --include='/data/trip_data.json' \
  --include='/assets/' \
  --include='/assets/photos/' \
  --include='/assets/photos/**' \
  --exclude='*' \
  ./ "${REMOTE_HOST}:${REMOTE_DIR}/"

REMOTE_AUDIO_ENV=""
if [[ -n "$AUDIO_PATH" && -f "$AUDIO_PATH" ]]; then
  AUDIO_BASE="$(basename "$AUDIO_PATH")"
  rsync -az "$AUDIO_PATH" "${REMOTE_HOST}:${REMOTE_DIR}/assets/${AUDIO_BASE}"
  REMOTE_AUDIO_ENV="AUDIO_PATH=${REMOTE_DIR}/assets/${AUDIO_BASE}"
fi

echo "[Remote GPU] Submitting NVENC render job via tsp on ${REMOTE_HOST}..."
JOB_ID="$(ssh "$REMOTE_HOST" "TS_SOCKET=${TS_SOCK} tsp env PYTHONPATH=${REMOTE_DIR} USE_NVENC=true YEAR=${YEAR} OUTPUT_RESOLUTION=${OUTPUT_RESOLUTION} FPS=${FPS} DURATION_SEC=${DURATION_SEC} INTRO_SEC=${INTRO_SEC} OUTRO_SEC=${OUTRO_SEC} THEME=${THEME} UNITS=${UNITS} BASEMAP=${BASEMAP} ${REMOTE_AUDIO_ENV} ${REMOTE_PYTHON} -m core.render_video --nvenc --workers 1 --theme ${THEME} --units ${UNITS} --basemap ${BASEMAP} --output ${REMOTE_OUT} ${EXTRA_ARGS[*]:-}")"

echo "[Remote GPU] Queued tsp job #${JOB_ID}. Streaming output..."
ssh "$REMOTE_HOST" "TS_SOCKET=${TS_SOCK} tsp -c ${JOB_ID}"

JOB_RC="$(ssh "$REMOTE_HOST" "TS_SOCKET=${TS_SOCK} tsp -i ${JOB_ID} | awk '/Exit status:/ {print \$NF}'")"
if [[ "${JOB_RC}" != "0" ]]; then
  echo "[Remote GPU] Render job #${JOB_ID} failed with exit status ${JOB_RC}!" >&2
  exit 1
fi

mkdir -p ./output
echo "[Remote GPU] Syncing finished MP4 back to ./output/${OUT_FILENAME}..."
rsync -az --progress "${REMOTE_HOST}:${REMOTE_OUT}" "./output/${OUT_FILENAME}"
echo "[Remote GPU] Done! Saved ./output/${OUT_FILENAME}"
