"""
Crop Extractor & Multi-Frame ReID Orchestrator — v2.

For each confirmed, quality-verified person track:
  1. Filters out tiny, ultra-short, or flat hair-only edge slivers so phantom
     detections do not inflate the detected person count.
  2. Samples up to `MAX_REID_SAMPLES` high-quality observations across the
     track and computes a quality-weighted multi-modal `CompositeEmbedding`
     (MobileNetV3-Small 256×128 + center-weighted HSV/LAB body zones).
  3. Separately scans up to `MAX_FACE_SCAN_FRAMES` observations using the
     strict `FaceQualityAssessor` (YuNet + landmarks when available, or
     dual-cascade Haar + eye-pair + skin-tone + sharpness + exposure gates).
  4. Saves a clean head-and-shoulders portrait JPEG ONLY when a clear face
     exceeds the quality threshold. Otherwise marks the entry as unidentified
     with `best_crop_path = None` so no hair-only or back-of-head photo is
     ever shown on the dashboard.
  5. Consolidates fragmented tracks and relabels cleanly:
       - Verified face visible → "Person 1", "Person 2", ...
       - No verified face      → "Unidentified Person 1", ...
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

from app.utils.face_quality import (
    FACE_QUALITY_THRESHOLD,
    FaceAssessment,
    FaceQualityAssessor,
)
from app.utils.person_reid import (
    CONSOLIDATE_THRESHOLD,
    CompositeEmbedding,
    aggregate_composites,
)

logger = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────────
MIN_CROP_WIDTH         = 36     # pixels — rejects distant/tiny slivers
MIN_CROP_HEIGHT        = 72     # pixels — rejects partial head/hair-only strips
MIN_BBOX_AREA_RATIO    = 0.004  # at least 0.4% of frame area
MIN_TRACK_OBSERVATIONS = 5      # reject short 1-4 frame flicker/phantom tracks
MIN_TRACK_DURATION_MS  = 350.0  # reject < 0.35s phantom detections
CROP_QUALITY           = 93     # JPEG quality
PERSON_CLASSES         = {"person", "man", "woman", "child", "baby"}
MAX_REID_SAMPLES       = 7      # top observations fused per track for ReID
MAX_FACE_SCAN_FRAMES   = 30     # observations scanned for a clear frontal face


def extract_person_crop(
    frame_bgr: np.ndarray,
    bbox_x1: float,
    bbox_y1: float,
    bbox_x2: float,
    bbox_y2: float,
) -> Optional[np.ndarray]:
    """
    Extract a person crop from a frame using normalised [0, 1] bbox coords.

    Returns cropped BGR numpy array, or None if smaller than minimum size.
    """
    h, w = frame_bgr.shape[:2]

    px1 = max(0, int(bbox_x1 * w))
    py1 = max(0, int(bbox_y1 * h))
    px2 = min(w, int(bbox_x2 * w))
    py2 = min(h, int(bbox_y2 * h))

    cw = px2 - px1
    ch = py2 - py1

    if cw < MIN_CROP_WIDTH or ch < MIN_CROP_HEIGHT:
        return None

    return frame_bgr[py1:py2, px1:px2].copy()


def _is_valid_person_observation(obs) -> bool:
    """Reject tiny or flat horizontal (e.g. hair-only at frame edge) boxes."""
    bw = max(0.0, float(obs.bbox.x2 - obs.bbox.x1))
    bh = max(0.0, float(obs.bbox.y2 - obs.bbox.y1))
    area = bw * bh
    if area < MIN_BBOX_AREA_RATIO:
        return False
    # Flat horizontal boxes with weak confidence are almost always partial heads/artifacts
    aspect_h_over_w = bh / max(bw, 1e-5)
    if aspect_h_over_w < 0.70 and float(obs.detection_confidence) < 0.60:
        return False
    return True


def _obs_reid_weight(obs) -> float:
    """Score an observation for ReID embedding aggregation (full, sharp, confident)."""
    bw = max(0.0, float(obs.bbox.x2 - obs.bbox.x1))
    bh = max(0.0, float(obs.bbox.y2 - obs.bbox.y1))
    area = bw * bh
    conf = max(0.1, float(obs.detection_confidence))
    # Prefer upright full-body aspect ratio (~1.6 to 3.2)
    aspect = bh / max(bw, 1e-5)
    aspect_bonus = 1.0 if 1.3 <= aspect <= 3.5 else 0.65
    # Slight penalty if clipped tightly to the frame edges
    edge_clipped = (
        obs.bbox.x1 <= 0.01 or obs.bbox.x2 >= 0.99
        or obs.bbox.y1 <= 0.01 or obs.bbox.y2 >= 0.99
    )
    edge_factor = 0.75 if edge_clipped else 1.0
    size_factor = min(1.5, max(0.4, area / 0.04))
    return conf * aspect_bonus * edge_factor * size_factor


def _passes_track_quality_gate(track) -> bool:
    """
    Filter out phantom/flicker/hair-only tracks before registering identities.
    """
    obs_list = getattr(track, "observations", None) or []
    if len(obs_list) < MIN_TRACK_OBSERVATIONS:
        return False
    duration_ms = float(obs_list[-1].timestamp_ms - obs_list[0].timestamp_ms)
    if duration_ms < MIN_TRACK_DURATION_MS:
        return False
    valid_obs = [o for o in obs_list if _is_valid_person_observation(o)]
    if len(valid_obs) < max(3, MIN_TRACK_OBSERVATIONS - 2):
        return False
    avg_conf = sum(float(o.detection_confidence) for o in valid_obs) / len(valid_obs)
    if avg_conf < 0.35:
        return False
    return True


def load_frame(frame_path: str) -> Optional[np.ndarray]:
    """Load a frame image from disk. Returns None on failure."""
    try:
        img = cv2.imread(str(frame_path))
        if img is None:
            logger.debug("[CropExtractor] Failed to load frame: %s", frame_path)
        return img
    except Exception as exc:  # noqa: BLE001
        logger.debug("[CropExtractor] Error loading %s: %s", frame_path, exc)
        return None


def extract_and_save_crops(
    frame_paths: dict[int, str],
    all_tracks: list,
    output_dir: str,
    embedder,
    gallery,
    face_quality_threshold: float = FACE_QUALITY_THRESHOLD,
) -> dict[int, str]:
    """
    Process all confirmed quality-verified person tracks: extract multi-frame
    ReID embeddings, evaluate strict face visibility for dashboard portraits,
    consolidate fragmented identities, and relabel identified vs unidentified.

    Returns `{track_id: final_label}` for all accepted person tracks.
    """
    crops_dir = Path(output_dir) / "crops"
    crops_dir.mkdir(parents=True, exist_ok=True)

    track_to_label: dict[int, str] = {}
    frame_cache: dict[int, Optional[np.ndarray]] = {}
    face_assessor = FaceQualityAssessor(quality_threshold=face_quality_threshold)
    logger.info(
        "[CropExtractor] Face assessor active: %s (threshold=%.2f, sface=%s)",
        face_assessor.active_detector,
        face_quality_threshold,
        face_assessor.has_sface,
    )

    def _get_frame(frame_num: int) -> Optional[np.ndarray]:
        if frame_num not in frame_cache:
            path = frame_paths.get(frame_num)
            frame_cache[frame_num] = load_frame(path) if path else None
        return frame_cache[frame_num]

    # Confirmed person tracks only
    candidate_tracks = [
        t for t in all_tracks
        if (t.class_name or "").lower() in PERSON_CLASSES and t.is_confirmed
    ]
    person_tracks = [t for t in candidate_tracks if _passes_track_quality_gate(t)]
    dropped = len(candidate_tracks) - len(person_tracks)
    if dropped > 0:
        logger.info(
            "[CropExtractor] Filtered out %d low-quality/short/partial person tracks",
            dropped,
        )

    logger.info(
        "[CropExtractor] Processing %d quality-verified person tracks for ReID",
        len(person_tracks),
    )

    # Track the best face embedding per gallery label across tracks
    portrait_candidates: dict[int, tuple[np.ndarray, FaceAssessment, Optional[np.ndarray]]] = {}

    for track in sorted(person_tracks, key=lambda t: t.created_timestamp_ms):
        valid_obs = [o for o in track.observations if _is_valid_person_observation(o)]
        if not valid_obs:
            continue

        # ── 1. Multi-frame ReID embedding extraction ─────────────────────────
        ranked_obs = sorted(valid_obs, key=_obs_reid_weight, reverse=True)
        selected_for_reid = ranked_obs[:MAX_REID_SAMPLES]

        reid_composites: list[CompositeEmbedding] = []
        reid_weights: list[float] = []
        primary_crop: Optional[np.ndarray] = None

        for obs in selected_for_reid:
            frame_bgr = _get_frame(obs.frame_number)
            if frame_bgr is None:
                continue
            crop = extract_person_crop(
                frame_bgr, obs.bbox.x1, obs.bbox.y1, obs.bbox.x2, obs.bbox.y2
            )
            if crop is None:
                continue
            if primary_crop is None:
                primary_crop = crop
            comp = embedder.compute_composite(crop)
            reid_composites.append(comp)
            reid_weights.append(_obs_reid_weight(obs))

        if not reid_composites or primary_crop is None:
            # Do NOT fabricate fake sequential "Person N" labels when no valid crop exists
            logger.debug(
                "[CropExtractor] Skipping track %d — no usable crops available",
                track.track_id,
            )
            continue

        # ── 2. Strict face visibility & portrait selection ───────────────────
        step = max(1, len(valid_obs) // MAX_FACE_SCAN_FRAMES)
        best_assessment: Optional[FaceAssessment] = None
        best_portrait_crop: Optional[np.ndarray] = None
        best_face_emb: Optional[np.ndarray] = None
        best_reject_reason = "no_face_detected"

        for obs in valid_obs[::step]:
            candidate_frame = _get_frame(obs.frame_number)
            if candidate_frame is None:
                continue
            # Pad slightly upward only so clipped heads stay intact without pulling in neighbors
            bh = obs.bbox.y2 - obs.bbox.y1
            candidate_crop = extract_person_crop(
                candidate_frame,
                obs.bbox.x1,
                max(0.0, obs.bbox.y1 - bh * 0.08),
                obs.bbox.x2,
                obs.bbox.y2,
            )
            if candidate_crop is None:
                continue
            assessment = face_assessor.assess(candidate_crop)
            if assessment.face_visible:
                # Weight slightly by detection confidence & strongly prefer isolated single-face crops
                crowd_penalty = 0.28 if getattr(assessment, "is_crowded", False) else 0.0
                eff_score = max(
                    0.0,
                    assessment.quality_score * (0.85 + 0.15 * min(1.0, float(obs.detection_confidence))) - crowd_penalty,
                )
                if best_assessment is None or eff_score > best_assessment.quality_score:
                    best_assessment = FaceAssessment(
                        face_visible=True,
                        quality_score=eff_score,
                        face_bbox=assessment.face_bbox,
                        reason="ok",
                        detector=assessment.detector,
                        skin_ratio=assessment.skin_ratio,
                        sharpness=assessment.sharpness,
                        eyes_confirmed=assessment.eyes_confirmed,
                        is_crowded=getattr(assessment, "is_crowded", False),
                        landmarks=assessment.landmarks,
                        raw_yunet_row=assessment.raw_yunet_row,
                    )
                    best_portrait_crop = face_assessor.crop_portrait(candidate_crop, assessment)
                    best_face_emb = face_assessor.extract_face_embedding(candidate_crop, assessment)
            elif best_assessment is None:
                best_reject_reason = assessment.reason

        # Attach best face embedding (if SFace is enabled) to track composite for stronger ReID
        track_composite = aggregate_composites(reid_composites, reid_weights)
        if best_face_emb is not None:
            track_composite.face = best_face_emb

        first_obs = track.observations[0]
        last_obs = track.observations[-1]
        entry_dir = _get_entry_direction(first_obs.bbox)

        # ── 3. Match or register in multi-exemplar gallery ───────────────────
        label = gallery.match_or_register(
            crop_bgr=primary_crop,
            track_id=track.track_id,
            timestamp_ms=first_obs.timestamp_ms,
            entry_direction=entry_dir,
            last_timestamp_ms=last_obs.timestamp_ms,
            observation_count=len(track.observations),
            track_center=(
                float(np.mean([obs.bbox.cx for obs in track.observations])),
                float(np.mean([obs.bbox.cy for obs in track.observations])),
            ),
            composite=track_composite,
        )

        # ── 4. Save verified face portrait ONLY if face threshold passed ─────
        if best_assessment is not None and best_assessment.face_visible and best_portrait_crop is not None:
            portrait_path = crops_dir / f"portrait_t{track.track_id}.jpg"
            saved = cv2.imwrite(
                str(portrait_path),
                best_portrait_crop,
                [cv2.IMWRITE_JPEG_QUALITY, CROP_QUALITY],
            )
            if saved:
                gallery.set_crop_path(
                    label,
                    str(portrait_path),
                    face_visible=True,
                    face_quality=best_assessment.quality_score,
                    face_reason="ok",
                    face_embedding=best_face_emb,
                )
                portrait_candidates[track.track_id] = (best_portrait_crop, best_assessment, best_face_emb)
                logger.info(
                    "[CropExtractor] Track %d (%s): verified face portrait saved (score=%.2f, det=%s)",
                    track.track_id, label, best_assessment.quality_score, best_assessment.detector,
                )
        else:
            gallery.set_crop_path(
                label,
                None,
                face_visible=False,
                face_quality=0.0,
                face_reason=best_reject_reason,
            )
            logger.info(
                "[CropExtractor] Track %d (%s): NO clear face (%s) — portrait withheld",
                track.track_id, label, best_reject_reason,
            )

        track_to_label[track.track_id] = label
        track.person_label = label
        track.entry_direction = entry_dir

    # Compute exit direction for processed tracks
    for track in person_tracks:
        if track.observations:
            track.exit_direction = _get_exit_direction(track.observations[-1].bbox)

    # ── 5. Post-ReID gallery consolidation ───────────────────────────────────
    merges = gallery.consolidate_gallery(threshold=CONSOLIDATE_THRESHOLD)
    if merges > 0:
        logger.info(
            "[CropExtractor] Post-ReID consolidation merged %d fragmented person identities",
            merges,
        )

    # ── 6. Final relabeling: Identified ("Person N") vs Unidentified ─────────
    final_map = gallery.relabel_by_identification()
    track_to_label = {}
    for track in person_tracks:
        lbl = final_map.get(track.track_id)
        if lbl:
            track_to_label[track.track_id] = lbl
            track.person_label = lbl

    n_identified = sum(1 for e in gallery.all_entries().values() if e.identified)
    n_unidentified = len(gallery.all_entries()) - n_identified
    logger.info(
        "[CropExtractor] ReID complete: %d total persons (%d identified w/ face, %d unidentified)",
        len(gallery.all_entries()),
        n_identified,
        n_unidentified,
    )
    return track_to_label


# ── Helpers ────────────────────────────────────────────────────────────────────

def _get_entry_direction(bbox) -> str:
    """Determine which edge of the frame a person entered from."""
    cx, cy = bbox.cx, bbox.cy
    dist = {
        "left":   cx,
        "right":  1.0 - cx,
        "top":    cy,
        "bottom": 1.0 - cy,
    }
    return min(dist, key=dist.get)


def _get_exit_direction(bbox) -> str:
    """Determine which edge of the frame a person exited to."""
    cx, cy = bbox.cx, bbox.cy
    dist = {
        "left":   cx,
        "right":  1.0 - cx,
        "top":    cy,
        "bottom": 1.0 - cy,
    }
    return min(dist, key=dist.get)
