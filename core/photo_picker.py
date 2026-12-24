"""Optional Stage C: Fast 1-Click Local Photo Picker Web UI (`./run.sh --pick-photos`)."""

from __future__ import annotations

import functools
import http.server
import json
import shutil
import socketserver
from pathlib import Path
from typing import Any, Dict, List

from core.config import Config, PROJECT_ROOT

PICKER_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Travel Recap — Photo Picker</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: #0c0d10; color: #fbf7ef; font-family: system-ui, sans-serif; padding: 28px 36px 96px; }
  header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 28px; gap: 16px; flex-wrap: wrap; }
  h1 { font-size: 26px; font-weight: 800; }
  .sub { color: #a8a29e; font-size: 14px; margin-top: 4px; }
  .btn { background: #e8844c; color: #111318; border: none; border-radius: 999px; padding: 12px 26px; font-size: 15px; font-weight: 800; cursor: pointer; }
  .stop { background: #16181d; border: 1px solid rgba(251,247,239,0.12); border-radius: 16px; padding: 20px; margin-bottom: 24px; }
  .stop-head { display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 14px; }
  .stop-title { font-size: 20px; font-weight: 800; }
  .stop-date { color: #a8a29e; font-size: 14px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 14px; }
  .card { position: relative; border-radius: 12px; overflow: hidden; border: 3px solid transparent; background: #22252d; cursor: pointer; }
  .card.selected { border-color: #e8844c; }
  .card img { width: 100%; aspect-ratio: 4/3; object-fit: cover; display: block; }
  .card-info { padding: 8px 10px; font-size: 12px; color: #d6d3d1; display: flex; justify-content: space-between; gap: 6px; }
  .rank { position: absolute; top: 8px; left: 8px; background: rgba(12,13,16,0.85); color: #fbf7ef; font-weight: 700; font-size: 12px; padding: 3px 9px; border-radius: 999px; }
  .selected .rank { background: #e8844c; color: #111318; }
  #toast { position: fixed; bottom: 24px; right: 24px; background: #49b88e; color: #052e16; padding: 14px 22px; border-radius: 12px; font-weight: 800; display: none; }
</style>
</head>
<body>
  <header>
    <div>
      <h1>Travel Recap — Photo Picker</h1>
      <div class="sub">Top ranked finalists per stop (#1 is pre-selected). Click any photo to override, then Save.</div>
    </div>
    <button class="btn" id="btn-save">Save Selections</button>
  </header>
  <main id="list"></main>
  <div id="toast">Saved!</div>
<script>
let state = { stops: [], selected: {} };
async function load() {
  const res = await fetch('/api/picker-data');
  const data = await res.json();
  state.stops = data.stops || [];
  const main = document.getElementById('list');
  main.innerHTML = '';
  for (const st of state.stops) {
    state.selected[st.index] = st.current_hero_id || (st.candidates[0] && st.candidates[0].id) || '';
    const sec = document.createElement('section');
    sec.className = 'stop';
    sec.innerHTML = `<div class="stop-head"><div class="stop-title">#${st.index + 1} ${st.label}</div><div class="stop-date">${st.start_date}</div></div><div class="grid"></div>`;
    const grid = sec.querySelector('.grid');
    st.candidates.forEach((c, idx) => {
      const card = document.createElement('div');
      card.className = 'card' + (c.id === state.selected[st.index] ? ' selected' : '');
      card.dataset.aid = c.id;
      card.innerHTML = `<span class="rank">#${idx + 1} · ${c.final_score.toFixed(0)}</span><img src="/assets/candidates/${c.id}.jpg" loading="lazy" /><div class="card-info"><span>${c.reason}</span><span>${c.id.slice(0, 8)}</span></div>`;
      card.onclick = () => {
        state.selected[st.index] = c.id;
        grid.querySelectorAll('.card').forEach(el => el.classList.toggle('selected', el.dataset.aid === c.id));
      };
      grid.appendChild(card);
    });
    main.appendChild(sec);
  }
}
document.getElementById('btn-save').onclick = async () => {
  const res = await fetch('/api/save', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ selected: state.selected }) });
  if (res.ok) { const t = document.getElementById('toast'); t.style.display = 'block'; setTimeout(() => t.style.display = 'none', 3500); }
};
load();
</script>
</body>
</html>
"""


def run_photo_picker(config: Config, itinerary_path: Path, port: int = 8766) -> None:
    scores_path = config.data_dir / "candidate_scores.json"
    if not scores_path.exists():
        raise FileNotFoundError(f"Missing {scores_path}. Run with --preview-photos first.")

    trip_data = json.loads(config.trip_data_path.read_text(encoding="utf-8"))
    scores_doc = json.loads(scores_path.read_text(encoding="utf-8"))
    scores_by_idx = {int(s["index"]): s for s in (scores_doc.get("stops") or [])}

    picker_stops: List[Dict[str, Any]] = []
    for st in trip_data.get("stops") or []:
        if st.get("skip_photo"):
            continue
        idx = int(st["index"])
        ranked = (scores_by_idx.get(idx) or {}).get("ranked") or []
        if not ranked:
            continue
        picker_stops.append(
            {
                "index": idx,
                "label": st["label"],
                "start_date": st["start_date"][:10],
                "current_hero_id": st.get("hero_photo_id") or "",
                "candidates": ranked[:6],
            }
        )

    candidates_dir = config.candidates_dir
    serve_root = config.work_dir or PROJECT_ROOT

    class PickerHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path in {"/", "/index.html"}:
                body = PICKER_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/picker-data":
                body = json.dumps({"stops": picker_stops}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            super().do_GET()

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/api/save":
                self.send_error(404)
                return
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            selected: Dict[str, str] = payload.get("selected") or {}
            itin_doc = json.loads(itinerary_path.read_text(encoding="utf-8")) if itinerary_path.exists() else None
            for st in trip_data.get("stops") or []:
                idx_str = str(st["index"])
                if idx_str not in selected:
                    continue
                chosen_id = str(selected[idx_str]).strip()
                if not chosen_id:
                    continue
                st["hero_photo_id"] = chosen_id
                st["hero_photo_reason"] = "picked by user"
                src = candidates_dir / f"{chosen_id}.jpg"
                dst_name = f"{st['index']:02d}_{chosen_id}.jpg"
                dst = config.photos_dir / dst_name
                if src.exists():
                    for old in config.photos_dir.glob(f"{st['index']:02d}_*.jpg"):
                        old.unlink(missing_ok=True)
                    shutil.copy2(src, dst)
                    st["hero_photo_path"] = f"assets/photos/{dst_name}"
                if itin_doc and st["index"] < len(itin_doc.get("stops") or []):
                    itin_doc["stops"][st["index"]]["photo_id"] = chosen_id

            config.trip_data_path.write_text(json.dumps(trip_data, indent=2), encoding="utf-8")
            if itin_doc is not None:
                itinerary_path.write_text(json.dumps(itin_doc, indent=2) + "\n", encoding="utf-8")
            resp = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    handler = functools.partial(PickerHandler, directory=str(serve_root))
    socketserver.TCPServer.allow_reuse_address = True
    with http.server.ThreadingHTTPServer(("127.0.0.1", port), handler) as httpd:
        print(f"[Picker] Open http://127.0.0.1:{port}/ in your browser to review/override photos.")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n[Picker] Closed.")
