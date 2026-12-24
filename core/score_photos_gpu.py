#!/usr/bin/env python3
"""Stage B: GPU-Accelerated Finalist Photo Quality Ranker (LAION Aesthetic V2 + OpenCLIP + YOLOv8 + OpenCV).

Designed to run on gpu-worker (NVIDIA Quadro P1000) ONLY on the ~12-15 moment-deduped
shortlist finalists per destination stop (typically ~100-180 thumbnails total, ~5-12s on GPU).
"""

from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, ImageOps
import torch
import torch.nn as nn
import open_clip
from ultralytics import YOLO


class AestheticMLP(nn.Module):
    """Official LAION Improved Aesthetic Predictor V2 head (768 -> 1024 -> 128 -> 64 -> 16 -> 1)."""

    def __init__(self, input_size: int = 768) -> None:
        super().__init__()
        self.layers = nn.Sequential(
            nn.Linear(input_size, 1024),
            nn.Dropout(0.2),
            nn.Linear(1024, 128),
            nn.Dropout(0.2),
            nn.Linear(128, 64),
            nn.Dropout(0.1),
            nn.Linear(64, 16),
            nn.Linear(16, 1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.layers(x)


POSITIVE_QUALITY_PROMPTS = [
    "a stunning wide postcard travel photograph of an iconic landmark, scenic mountain, ocean coast, or city skyline",
    "a crisp, well-composed, vibrant outdoor travel photograph with great lighting and clear scenery",
]

NEGATIVE_BLOCKED_PROMPTS = [
    "a candid photo where a person's head, hat, shoulder, or hand blocks the foreground",
    "an unflattering close-up selfie or zoomed-in face wearing bulky winter goggles",
]

NEGATIVE_CLUTTER_PROMPTS = [
    "a close-up photograph of food on a plate, meal, coffee cup, or snacks on a table",
    "a document, receipt, store sign, price tag, menu, screenshot, or messy indoor clutter",
]


def compute_cv_metrics(img_path: Path) -> Dict[str, float]:
    """Compute sharpness (Laplacian variance), exposure balance, and paper-flatness via OpenCV."""
    try:
        with Image.open(img_path) as pil_im:
            pil_rgb = ImageOps.exif_transpose(pil_im).convert("RGB")
            w, h = pil_rgb.size
            arr = np.array(pil_rgb)
    except Exception:
        return {"sharpness": 0.0, "exposure_penalty": 10.0, "paper_flag": 0.0, "aspect": 1.0}

    # Resize consistently for resolution-invariant sharpness measurement
    scale = 640.0 / max(w, h, 1)
    if scale < 1.0:
        arr_small = cv2.resize(arr, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
    else:
        arr_small = arr

    sh, sw = arr_small.shape[:2]
    # Central 70% crop focuses sharpness on the main subject rather than bokeh edges
    y0, y1 = int(sh * 0.15), int(sh * 0.85)
    x0, x1 = int(sw * 0.15), int(sw * 0.85)
    center_gray = cv2.cvtColor(arr_small[y0:y1, x0:x1], cv2.COLOR_RGB2GRAY)
    lap_var = float(cv2.Laplacian(center_gray, cv2.CV_64F).var())
    # Log-normalize sharpness into ~[0, 10]
    sharpness_norm = min(10.0, max(0.0, (math.log1p(lap_var) - 3.2) * 2.2))

    hsv = cv2.cvtColor(arr_small, cv2.COLOR_RGB2HSV)
    s_ch = hsv[:, :, 1].astype(np.float32)
    v_ch = hsv[:, :, 2].astype(np.float32)
    mean_v = float(v_ch.mean())
    std_v = float(v_ch.std())
    bright_flat = float(((s_ch < 32) & (v_ch > 180)).mean())
    low_sat = float((s_ch < 28).mean())
    paper_flag = 1.0 if (bright_flat > 0.68 and low_sat > 0.82) else 0.0

    exposure_penalty = 0.0
    if mean_v < 35.0:
        exposure_penalty += (35.0 - mean_v) * 0.35  # Very dark / underexposed
    elif mean_v > 230.0:
        exposure_penalty += (mean_v - 230.0) * 0.5  # Blown out white
    if std_v < 24.0:
        exposure_penalty += (24.0 - std_v) * 0.3  # Flat / low contrast

    return {
        "sharpness": round(sharpness_norm, 2),
        "exposure_penalty": round(exposure_penalty, 2),
        "paper_flag": paper_flag,
        "aspect": round(w / max(1, h), 3),
    }


def run_yolo_person_detection(
    yolo_model: YOLO,
    image_paths: List[Path],
    device: str,
) -> Dict[str, Dict[str, Any]]:
    """Detect full-body people (including distant figures, backs of heads, and skiers in goggles)."""
    results_map: Dict[str, Dict[str, Any]] = {}
    batch_size = 16
    for i in range(0, len(image_paths), batch_size):
        batch = image_paths[i : i + batch_size]
        preds = yolo_model.predict(
            source=[str(p) for p in batch],
            classes=[0],  # COCO class 0 = person
            conf=0.25,
            imgsz=640,
            device=device,
            verbose=False,
        )
        for p, pred in zip(batch, preds):
            boxes = pred.boxes
            count = 0
            total_area = 0.0
            max_area = 0.0
            edge_blocked = False
            if boxes is not None and len(boxes) > 0:
                xyxyn = boxes.xyxyn.detach().cpu().numpy()
                confs = boxes.conf.detach().cpu().numpy()
                for (x1, y1, x2, y2), conf in zip(xyxyn, confs):
                    w = max(0.0, float(x2 - x1))
                    h = max(0.0, float(y2 - y1))
                    area = w * h
                    # Ignore microscopic 2px false positives in huge crowds unless high confidence
                    if area < 0.0008 and conf < 0.45:
                        continue
                    count += 1
                    total_area += area
                    if area > max_area:
                        max_area = area
                    # Flag a large foreground person clipped on the left/right edge (blocking scenery)
                    touches_side = (x1 < 0.025 or x2 > 0.975)
                    touches_bottom = (y2 > 0.94)
                    if area >= 0.14 and touches_side and touches_bottom:
                        edge_blocked = True

            results_map[p.stem] = {
                "yolo_person_count": count,
                "yolo_person_area": round(min(1.0, total_area), 4),
                "yolo_max_person_area": round(max_area, 4),
                "yolo_edge_blocked": edge_blocked,
            }
    return results_map


def run_clip_and_aesthetic(
    image_paths: List[Path],
    aesthetic_weights_path: Path,
    device: str,
) -> Dict[str, Dict[str, float]]:
    """Compute LAION Aesthetic V2 score (1-10) + zero-shot travel framing quality delta on GPU."""
    model, _, preprocess = open_clip.create_model_and_transforms("ViT-L-14", pretrained="openai")
    model = model.to(device).eval()
    tokenizer = open_clip.get_tokenizer("ViT-L-14")

    mlp = AestheticMLP(768)
    state = torch.load(str(aesthetic_weights_path), map_location=device, weights_only=True)
    mlp.load_state_dict(state)
    mlp = mlp.to(device).eval()

    with torch.no_grad():
        def _encode_texts(texts: List[str]) -> torch.Tensor:
            toks = tokenizer(texts).to(device)
            feats = model.encode_text(toks)
            return feats / feats.norm(dim=-1, keepdim=True)

        pos_feats = _encode_texts(POSITIVE_QUALITY_PROMPTS)
        neg_blk_feats = _encode_texts(NEGATIVE_BLOCKED_PROMPTS)
        neg_clt_feats = _encode_texts(NEGATIVE_CLUTTER_PROMPTS)

    scores: Dict[str, Dict[str, float]] = {}
    batch_size = 16
    for i in range(0, len(image_paths), batch_size):
        batch_paths = image_paths[i : i + batch_size]
        tensors = []
        valid_ids = []
        for p in batch_paths:
            try:
                with Image.open(p) as im:
                    im_rgb = ImageOps.exif_transpose(im).convert("RGB")
                    tensors.append(preprocess(im_rgb))
                    valid_ids.append(p.stem)
            except Exception:
                continue
        if not tensors:
            continue

        batch_tensor = torch.stack(tensors).to(device)
        with torch.no_grad():
            img_feats = model.encode_image(batch_tensor)
            img_feats = img_feats / img_feats.norm(dim=-1, keepdim=True)
            aes = mlp(img_feats.float()).squeeze(-1).detach().cpu().numpy()

            pos_sim = (img_feats @ pos_feats.T).max(dim=-1).values.detach().cpu().numpy()
            blk_sim = (img_feats @ neg_blk_feats.T).max(dim=-1).values.detach().cpu().numpy()
            clt_sim = (img_feats @ neg_clt_feats.T).max(dim=-1).values.detach().cpu().numpy()

        for aid, a_val, p_s, b_s, c_s in zip(valid_ids, aes, pos_sim, blk_sim, clt_sim):
            scores[aid] = {
                "aesthetic": round(float(a_val), 3),
                "clip_pos_sim": round(float(p_s), 4),
                "clip_blocked_sim": round(float(b_s), 4),
                "clip_clutter_sim": round(float(c_s), 4),
                "clip_quality_delta": round(float(p_s - max(b_s, c_s)), 4),
            }

    return scores


def score_candidates_manifest(
    manifest_path: Path,
    candidates_dir: Path,
    models_dir: Path,
    output_path: Path,
) -> Dict[str, Any]:
    t0 = time.monotonic()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    mode = str(manifest.get("people_mode") or "any").lower()
    stops = manifest.get("stops") or []

    # Collect unique image paths across all stops
    id_to_path: Dict[str, Path] = {}
    for st in stops:
        for cand in st.get("candidates") or []:
            aid = str(cand["id"])
            p = candidates_dir / f"{aid}.jpg"
            if p.exists():
                id_to_path[aid] = p

    unique_paths = list(id_to_path.values())
    device = "cuda" if torch.cuda.is_available() else "cpu"
    print(
        f"[GPU Ranker] Scoring {len(unique_paths)} unique finalists across {len(stops)} stops "
        f"on {device} ({torch.cuda.get_device_name(0) if device == 'cuda' else 'CPU'}) [mode={mode}]...",
        flush=True,
    )

    if not unique_paths:
        result = {"people_mode": mode, "stops": []}
        output_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
        return result

    # 1. OpenCV sharpness & exposure
    cv_scores = {p.stem: compute_cv_metrics(p) for p in unique_paths}

    # 2. YOLOv8n full-body person detection
    yolo_weights = models_dir / "yolov8n.pt"
    yolo_model = YOLO(str(yolo_weights) if yolo_weights.exists() else "yolov8n.pt")
    yolo_scores = run_yolo_person_detection(yolo_model, unique_paths, device=device)

    # 3. OpenCLIP ViT-L-14 + LAION Aesthetic V2 MLP
    aes_weights = models_dir / "sac+logos+ava1-l14-linearMSE.pth"
    if not aes_weights.exists():
        raise FileNotFoundError(f"Missing LAION Aesthetic V2 weights at {aes_weights}")
    clip_scores = run_clip_and_aesthetic(unique_paths, aes_weights, device=device)

    # 4. Combine signals per stop & rank finalists
    ranked_stops: List[Dict[str, Any]] = []
    for st in stops:
        cands = st.get("candidates") or []
        scored_list: List[Dict[str, Any]] = []

        for c in cands:
            aid = str(c["id"])
            if aid not in clip_scores:
                continue
            cs = clip_scores[aid]
            ys = yolo_scores.get(aid, {"yolo_person_count": 0, "yolo_person_area": 0.0, "yolo_max_person_area": 0.0, "yolo_edge_blocked": False})
            cv = cv_scores.get(aid, {"sharpness": 5.0, "exposure_penalty": 0.0, "paper_flag": 0.0, "aspect": 1.33})

            immich_ppl = int(c.get("immich_people_count") or 0)
            has_me = bool(c.get("has_me", False))
            is_fav = bool(c.get("is_favorite", False))
            burst_size = int(c.get("burst_size") or 1)
            immich_clip_rank = c.get("immich_clip_rank")

            aesthetic = cs["aesthetic"]
            clip_delta = cs["clip_quality_delta"]
            blocked_sim = cs["clip_blocked_sim"]
            clutter_sim = cs["clip_clutter_sim"]
            pos_sim = cs["clip_pos_sim"]

            yolo_cnt = int(ys["yolo_person_count"])
            yolo_area = float(ys["yolo_person_area"])
            edge_blocked = bool(ys["yolo_edge_blocked"])

            # Core photographic quality score
            score = aesthetic * 13.0
            score += clip_delta * 135.0
            score += cv["sharpness"] * 1.1
            score -= cv["exposure_penalty"]
            if cv["paper_flag"] > 0.5:
                score -= 45.0

            # Penalize blocked foregrounds & food/clutter strongly
            if edge_blocked:
                score -= 22.0
            if blocked_sim > pos_sim:
                score -= (blocked_sim - pos_sim) * 90.0
            if clutter_sim > pos_sim:
                score -= (clutter_sim - pos_sim) * 110.0

            # Behavioral & curation signals
            score += min(9.0, math.log2(max(1, burst_size)) * 2.8)
            if immich_clip_rank is not None:
                score += max(0.0, 9.0 - float(immich_clip_rank) * 0.45)
            if cv["aspect"] >= 1.15:
                score += 4.5  # Landscape framing fits 4:3 card cleanly
            if is_fav:
                score += 6.0 if mode == "no_people" else 14.0

            # Mode-specific hard/soft scoring
            strict_match = True
            if mode == "no_people":
                total_ppl = max(yolo_cnt, immich_ppl)
                if total_ppl > 0:
                    strict_match = False
                    # Strong penalty proportional to person count & area so truly empty scenes always win
                    score -= (75.0 + total_ppl * 15.0 + yolo_area * 60.0)
            elif mode == "me":
                if not has_me:
                    strict_match = False
                    score -= 80.0
                elif yolo_cnt >= 1 and not edge_blocked:
                    score += 8.0
            else:
                # "any" mode: lightly boost photos with Willy when well-framed
                if has_me and not edge_blocked:
                    score += 4.5

            tags: List[str] = [f"aes {aesthetic:.1f}"]
            if is_fav:
                tags.append("★")
            if yolo_cnt == 0 and immich_ppl == 0:
                tags.append("0 ppl")
            else:
                tags.append(f"{max(yolo_cnt, immich_ppl)} ppl")
            if has_me:
                tags.append("me")
            if edge_blocked:
                tags.append("edge-crop")
            if burst_size >= 4:
                tags.append(f"burst×{burst_size}")

            scored_list.append(
                {
                    "id": aid,
                    "final_score": round(score, 2),
                    "strict_match": strict_match,
                    "aesthetic": aesthetic,
                    "clip_quality_delta": clip_delta,
                    "sharpness": cv["sharpness"],
                    "yolo_person_count": yolo_cnt,
                    "yolo_person_area": yolo_area,
                    "yolo_edge_blocked": edge_blocked,
                    "immich_people_count": immich_ppl,
                    "has_me": has_me,
                    "is_favorite": is_fav,
                    "burst_size": burst_size,
                    "reason": ", ".join(tags),
                }
            )

        # Sort strict matches first, then highest combined GPU quality score
        scored_list.sort(key=lambda x: (x["strict_match"], x["final_score"]), reverse=True)
        ranked_stops.append(
            {
                "index": st["index"],
                "label": st["label"],
                "strict_match_found": any(x["strict_match"] for x in scored_list),
                "ranked": scored_list,
            }
        )

    elapsed = time.monotonic() - t0
    print(f"[GPU Ranker] Completed scoring {len(unique_paths)} finalists in {elapsed:.1f}s.", flush=True)

    result = {
        "people_mode": mode,
        "device": device,
        "elapsed_sec": round(elapsed, 2),
        "stops": ranked_stops,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Stage B GPU finalist photo quality ranker.")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--candidates-dir", type=Path, required=True)
    parser.add_argument("--models-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    score_candidates_manifest(args.manifest, args.candidates_dir, args.models_dir, args.output)
