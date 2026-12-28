"""Timeline route — returns events + detected objects + person gallery + categorized sections.

Fix log:
  v1.1: Extended _categorize() to handle all Pass 6 interaction event types
  v1.2: Added person_gallery, persons, crop_url to response (Phase 7 ReID)
  v1.2: Added narrative event types (cycling, walking_upstairs, etc.)
  v1.2: Added /crops/{job_id}/{filename} static file serving for person thumbnails
"""
import logging
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, UploadFile, File, Form
from fastapi.responses import FileResponse

from app.repositories.inmemory import get_event_repo, get_job_repo, get_video_repo

router = APIRouter()
logger = logging.getLogger(__name__)

# ── Event category mapping ─────────────────────────────────────────────────────
_ACTIVITY_TYPES = {
    "person_entered_scene", "person_left_scene", "person_walking",
    "person_running", "person_standing", "person_sitting",
    "person_standing_up", "person_loitering", "person_reaching_up",
    # Phase 7 narrative types
    "walking", "running", "loitering", "entering_scene",
}
_LIGHTING_TYPES = {"light_turned_on", "light_turned_off"}

_INTERACTION_TYPES = {
    "person_using_phone", "person_using_laptop", "person_drinking",
    "person_reading", "person_watching_screen", "person_pocketed_object",
    "person_at_desk", "person_near_screen",
}

# Phase 7: activity types from ActivityClassifier
_ACTIVITY_CLASSIFIER_TYPES = {
    "cycling", "walking_upstairs", "walking_downstairs",
}


def _categorize(event_type: str) -> str:
    """Map event_type string to timeline category."""
    if event_type in _ACTIVITY_TYPES or event_type in _ACTIVITY_CLASSIFIER_TYPES:
        return "activity"
    if event_type in _LIGHTING_TYPES:
        return "lighting"
    if event_type in _INTERACTION_TYPES:
        return "interaction"
    # Dynamic interaction types
    if (event_type.startswith("person_picked_up_")
            or event_type.startswith("person_placed_")
            or event_type.startswith("person_pocketed_")):
        return "interaction"
    if event_type.startswith("person_near_"):
        return "interaction"
    if event_type.startswith("vehicle_"):
        return "vehicle"
    return "other"


def _make_crop_url(crop_path: str | None, job_id: str) -> str | None:
    """Convert absolute crop path to a frontend-accessible full URL."""
    if not crop_path:
        return None
    try:
        p = Path(crop_path)
        # Return full URL so the frontend doesn't double-prefix it
        return f"http://localhost:8000/api/v1/timeline/crops/{job_id}/{p.name}"
    except Exception:
        return None


def _enrich_event(evt: dict, job_id: str, person_gallery: dict | None = None) -> dict:
    """Add frontend-friendly fields to an event dict."""
    evidence = evt.get("evidence") or {}

    # Person label from evidence
    person_label = evidence.get("person_label")
    crop_path    = evidence.get("crop_path")
    description  = evidence.get("description")
    face_visible = False
    if person_gallery and person_label in person_gallery:
        entry = person_gallery[person_label]
        face_visible = bool(entry.get("face_visible", False))
        if not face_visible:
            crop_path = None
    elif crop_path:
        face_visible = True

    # Prefer narrative description over raw event_type
    display_name = description or evt.get("event_type", "")

    return {
        **evt,
        "person_label": person_label,
        "face_visible": face_visible,
        "crop_url":     _make_crop_url(crop_path, job_id or "") if face_visible else None,
        "display_name": display_name,
        "direction":    evidence.get("direction") or evidence.get("entry_direction"),
    }


@router.get("/")
async def timeline_root():
    return {"detail": "Provide a video_id: GET /timeline/{video_id}"}


@router.get("/crops/{job_id}/{filename}")
async def serve_crop(job_id: str, filename: str):
    """Serve person crop thumbnails for the frontend."""
    from app.utils.storage import get_storage_root

    # Try standard upload crops path first: storage/uploads/{job_id}/crops
    crops_dir = get_storage_root().parent / "storage" / "uploads" / job_id / "crops"
    file_path = crops_dir / filename

    if not file_path.exists():
        # Fallback to outputs root
        file_path = get_storage_root() / "crops" / job_id / filename

    if not file_path.exists():
        # Fallback to local processed dir
        file_path = get_storage_root().parent / "storage" / "processed" / job_id / "crops" / filename

    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail=f"Crop not found: {filename}")

    return FileResponse(
        path=str(file_path),
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.post("/search-person")
async def search_person_photo(
    video_id: str = Form(...),
    photo: UploadFile = File(...),
):
    """Compare a temporary reference photo with this video's multi-modal ReID gallery."""
    import cv2
    import numpy as np
    from app.utils.face_quality import FaceQualityAssessor
    from app.utils.person_reid import (
        AppearanceEmbedder,
        CompositeEmbedding,
        compute_composite_similarity,
    )

    if photo.content_type not in {"image/jpeg", "image/png", "image/webp"}:
        raise HTTPException(status_code=415, detail="Upload a JPEG, PNG, or WebP image.")
    data = await photo.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Image must be 8 MB or smaller.")
    reference = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    del data
    if reference is None or reference.shape[0] < 32 or reference.shape[1] < 16:
        raise HTTPException(status_code=400, detail="Image could not be read or is too small.")

    video_repo, jobs_repo, event_repo = get_video_repo(), get_job_repo(), get_event_repo()
    if not await video_repo.get(video_id):
        raise HTTPException(status_code=404, detail="Processed video was not found.")
    jobs = await jobs_repo.get_by_video(video_id)
    jobs = sorted(jobs, key=lambda job: (job.get("status") == "completed", job.get("created_at", "")), reverse=True)
    job = next((item for item in jobs if item.get("status") == "completed" and item.get("person_gallery")), None)
    if not job:
        raise HTTPException(status_code=404, detail="This video has no person gallery to search.")

    gallery = job.get("person_gallery") or {}
    embedder = AppearanceEmbedder()
    face_assessor = FaceQualityAssessor()
    ref_face_assessment = face_assessor.assess(reference)
    ref_face_emb = face_assessor.extract_face_embedding(reference, ref_face_assessment)
    query_comp = embedder.compute_composite(reference, face_embedding=ref_face_emb)
    query = query_comp.combined
    del reference
    if not np.linalg.norm(query):
        raise HTTPException(status_code=422, detail="No usable person appearance found in the photo.")

    def _to_vec(val):
        if val is None:
            return None
        try:
            arr = np.asarray(val, dtype=np.float32)
            return arr if arr.size > 0 and np.linalg.norm(arr) > 1e-8 else None
        except (TypeError, ValueError):
            return None

    candidates = []
    for label, entry in gallery.items():
        score = None
        if entry.get("deep_embedding") is not None or entry.get("color_embedding") is not None or entry.get("face_embedding") is not None:
            g_comp = CompositeEmbedding(
                deep=_to_vec(entry.get("deep_embedding")),
                color=_to_vec(entry.get("color_embedding")),
                face=_to_vec(entry.get("face_embedding")),
            )
            score = compute_composite_similarity(query_comp, g_comp)
        else:
            embedding = _to_vec(entry.get("embedding"))
            crop_path = entry.get("best_crop_path")
            if embedding is None and crop_path:
                crop = cv2.imread(str(crop_path))
                if crop is not None:
                    embedding = embedder.compute(crop)
            if embedding is not None and embedding.shape == query.shape:
                score = float(np.dot(query, embedding))
        if score is None:
            continue
        candidates.append((score, label, entry))
    candidates.sort(reverse=True, key=lambda item: item[0])
    if not candidates:
        raise HTTPException(status_code=422, detail="Person crops or compatible embeddings are unavailable.")

    threshold = float(os.getenv("TCE_PERSON_SEARCH_MIN_SIMILARITY", "0.66"))
    margin = float(os.getenv("TCE_PERSON_SEARCH_MIN_MARGIN", "0.04"))
    best_score, best_label, best_entry = candidates[0]
    matched = best_score >= threshold and (len(candidates) == 1 or best_score - candidates[1][0] >= margin)
    result = {"video_id": video_id, "matched": matched, "threshold": threshold,
              "score_kind": "multi-modal cosine similarity (not a probability)", "candidates": []}
    selected = candidates[:3] if not matched else candidates[:1]
    all_events = await event_repo.list_by_video(video_id)
    for score, label, entry in selected:
        person_events = [event for event in all_events
                         if (event.get("evidence") or {}).get("person_label") == label]
        person_events.sort(key=lambda event: event.get("start_ms") or event.get("timestamp_ms") or 0)
        deduplicated = []
        for event in person_events:
            start = event.get("start_ms") or event.get("timestamp_ms") or 0
            event_type = event.get("event_type") or event.get("type")
            duplicate = next((old for old in reversed(deduplicated)
                if old.get("event_type") == event_type
                and abs((old.get("start_ms") or old.get("timestamp_ms") or 0) - start) <= 1500), None)
            if duplicate is None:
                deduplicated.append(event)
        face_visible = bool(entry.get("face_visible", False))
        raw_crop = entry.get("best_crop_path") if face_visible else None
        crop_path = Path(raw_crop) if raw_crop else None
        crop_exists = bool(crop_path and crop_path.exists())
        crop_job_id = crop_path.parent.parent.name if (crop_path and crop_path.parent.name == "crops") else job["id"]
        candidate = {
            "person_label": label,
            "display_name": entry.get("display_name") or label,
            "identified": bool(entry.get("identified", face_visible)),
            "similarity": round(score, 4),
            "face_visible": face_visible and crop_exists,
            "face_quality": float(entry.get("face_quality", 0.0)),
            "face_reason": entry.get("face_reason", "no_face_detected"),
            "crop_url": _make_crop_url(str(crop_path) if (face_visible and crop_exists) else None, crop_job_id),
            "activities": [
                {**_enrich_event(event, job["id"]),
                 "clip_url": f"http://localhost:8000/api/v1/events/{event.get('id')}/clip" if event.get("id") else None}
                for event in deduplicated
            ]}
        result["candidates"].append(candidate)
    result["match"] = result["candidates"][0] if matched else None
    return result


@router.get("/{video_id}")
async def get_timeline(video_id: str):
    video_repo = get_video_repo()
    event_repo = get_event_repo()
    job_repo   = get_job_repo()

    video = await video_repo.get(video_id)
    if not video:
        raise HTTPException(status_code=404, detail=f"Video {video_id} not found")

    events  = await event_repo.list_by_video(video_id)
    jobs    = await job_repo.get_by_video(video_id)

    jobs_sorted = sorted(
        jobs,
        key=lambda j: (0 if j.get("status") == "completed" else 1, j.get("created_at", "")),
    )
    latest_job = jobs_sorted[0] if jobs_sorted else None
    job_id = latest_job["id"] if latest_job else ""

    # ── Person gallery ────────────────────────────────────────────────────────
    # Built by s05 ReID pass, stored in job record under "person_gallery"
    person_gallery: dict = {}
    if latest_job:
        person_gallery = latest_job.get("person_gallery") or {}

    # ── Enrich events with person labels and face-gated crop URLs ─────────────
    enriched_events = [_enrich_event(evt, job_id, person_gallery) for evt in events]

    # ── Categorize enriched events ────────────────────────────────────────────
    events_by_category: dict[str, list] = {
        "activity": [], "lighting": [], "interaction": [],
        "vehicle": [], "other": [],
    }
    for evt in enriched_events:
        cat = _categorize(evt.get("event_type") or evt.get("type") or "")
        events_by_category[cat].append(evt)

    # ── Pull detected objects from job record ─────────────────────────────────
    detected_objects = []
    if latest_job:
        detected_objects = latest_job.get("detected_objects", [])

    # Build persons list for UI — strictly suppress portrait URL when no verified face
    persons: list[dict] = []
    for label, entry in sorted(
        person_gallery.items(),
        key=lambda kv: (0 if kv[1].get("face_visible") else 1, kv[1].get("first_seen_ms", 0), kv[0]),
    ):
        face_visible = bool(entry.get("face_visible", False))
        identified = bool(entry.get("identified", face_visible)) and face_visible
        raw_crop_path = entry.get("best_crop_path") if face_visible else None
        display_name = entry.get("display_name") or (label if identified else "Unidentified Person")
        persons.append({
            "person_label":      label,
            "display_name":      display_name,
            "identified":        identified,
            "face_visible":      face_visible,
            "face_quality":      float(entry.get("face_quality", 0.0)),
            "face_reason":       entry.get("face_reason", "no_face_detected"),
            "description":       entry.get("description"),
            "first_seen_ms":     entry.get("first_seen_ms", 0),
            "last_seen_ms":      entry.get("last_seen_ms", 0),
            "observation_count": entry.get("observation_count", 0),
            "entry_direction":   entry.get("entry_direction"),
            # NEVER return a hair-only or non-face portrait URL to the dashboard
            "crop_url":          _make_crop_url(raw_crop_path, job_id) if face_visible else None,
            "context_url":       _make_crop_url(entry.get("context_path"), job_id),
            "track_ids":         entry.get("track_ids", []),
        })

    identified_count = sum(1 for p in persons if p["identified"])
    unidentified_count = len(persons) - identified_count

    # ── Video metadata ─────────────────────────────────────────────────────────
    video_meta = video.get("metadata") or {}
    if latest_job and not video_meta:
        video_meta = latest_job.get("video_metadata") or {}

    duration_seconds = (
        video_meta.get("duration_seconds")
        or video_meta.get("duration_s")
        or (video.get("duration_seconds") if isinstance(video, dict) else None)
        or 0
    )

    category_counts   = {k: len(v) for k, v in events_by_category.items()}
    total_meaningful  = sum(len(v) for k, v in events_by_category.items() if k != "other")

    return {
        "video_id":           video_id,
        "filename":           video.get("filename"),
        "metadata":           video_meta,
        "duration_seconds":   duration_seconds,
        "job_status":         latest_job["status"] if latest_job else None,
        "job_id":             job_id,
        "detected_objects":   detected_objects,
        "events":             enriched_events,
        "event_count":        len(enriched_events),
        "meaningful_events":  total_meaningful,
        "events_by_category": category_counts,
        "activity_events":    events_by_category["activity"],
        "lighting_events":    events_by_category["lighting"],
        "interaction_events": events_by_category["interaction"],
        "vehicle_events":     events_by_category["vehicle"],
        # Phase 7: Person identity data
        "persons":              persons,
        "person_gallery":       person_gallery,
        "unique_persons":       len(persons),
        "identified_persons":   identified_count,
        "unidentified_persons": unidentified_count,
        "summary":              latest_job.get("summary") if latest_job else None,
    }
