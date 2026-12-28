"""Unit tests for upgraded Face Quality Gate, Multi-Modal ReID, and Track Filtering."""

from types import SimpleNamespace

import numpy as np

from app.utils.crop_extractor import _is_valid_person_observation, _passes_track_quality_gate
from app.utils.face_quality import FaceQualityAssessor
from app.utils.person_reid import (
    AppearanceEmbedder,
    CompositeEmbedding,
    PersonGallery,
    compute_composite_similarity,
)


def _make_person_crop(upper_bgr: tuple[int, int, int], lower_bgr: tuple[int, int, int]) -> np.ndarray:
    """Create a synthetic 160x80 person crop with distinct upper and lower clothing colors."""
    img = np.full((160, 80, 3), 120, dtype=np.uint8)  # neutral gray background
    # Head (dark hair block)
    img[6:28, 26:54] = (30, 25, 20)
    # Upper torso (shirt)
    img[28:82, 16:64] = upper_bgr
    # Lower torso & legs (pants)
    img[82:154, 18:62] = lower_bgr
    return img


def _make_obs(frame: int, ts_ms: float, x1: float, y1: float, x2: float, y2: float, conf: float = 0.85):
    bbox = SimpleNamespace(
        x1=x1, y1=y1, x2=x2, y2=y2,
        cx=(x1 + x2) / 2.0, cy=(y1 + y2) / 2.0,
    )
    return SimpleNamespace(
        frame_number=frame,
        timestamp_ms=ts_ms,
        bbox=bbox,
        detection_confidence=conf,
    )


def test_face_quality_rejects_hair_only_and_tiny_crops():
    assessor = FaceQualityAssessor(quality_threshold=0.55)

    # Dark hair-only texture patch
    hair = np.full((160, 80, 3), (22, 18, 16), dtype=np.uint8)
    rng = np.random.default_rng(42)
    noise = rng.integers(0, 18, size=hair.shape, dtype=np.uint8)
    hair = np.clip(hair.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    res_hair = assessor.assess(hair)
    assert res_hair.face_visible is False
    assert res_hair.quality_score < 0.55

    # Tiny sliver
    tiny = np.full((30, 20, 3), 128, dtype=np.uint8)
    res_tiny = assessor.assess(tiny)
    assert res_tiny.face_visible is False
    assert res_tiny.reason == "crop_too_small"


def test_color_descriptor_distinguishes_outfits():
    embedder = AppearanceEmbedder()
    # Force histogram path deterministically for unit test speed if needed
    person_a_1 = _make_person_crop((20, 30, 210), (40, 40, 40))    # red shirt, dark pants
    person_a_2 = _make_person_crop((25, 35, 200), (45, 45, 45))    # slightly shifted lighting
    person_b = _make_person_crop((210, 80, 20), (160, 160, 160))   # blue shirt, light pants

    ca1 = embedder.compute_composite(person_a_1)
    ca2 = embedder.compute_composite(person_a_2)
    cb = embedder.compute_composite(person_b)

    same_sim = compute_composite_similarity(ca1, ca2)
    diff_sim = compute_composite_similarity(ca1, cb)
    assert same_sim > diff_sim + 0.18


def test_face_embedding_fusion_boosts_matching_identity():
    d = np.ones(64, dtype=np.float32) / np.sqrt(64)
    c_same = np.ones(256, dtype=np.float32) / np.sqrt(256)
    f1 = np.zeros(128, dtype=np.float32)
    f1[0] = 1.0
    f2 = np.zeros(128, dtype=np.float32)
    f2[1] = 1.0

    q = CompositeEmbedding(deep=d, color=c_same, face=f1)
    same_face = CompositeEmbedding(deep=d, color=c_same, face=f1)
    diff_face = CompositeEmbedding(deep=d, color=c_same, face=f2)

    assert compute_composite_similarity(q, same_face) > compute_composite_similarity(q, diff_face) + 0.45


def test_gallery_consolidate_preserves_best_face_and_relabels_unidentified():
    embedder = AppearanceEmbedder()
    embedder._mode = "histogram"  # fast deterministic test mode
    gallery = PersonGallery(embedder=embedder, similarity_threshold=0.70)

    red = _make_person_crop((20, 30, 210), (40, 40, 40))
    blue = _make_person_crop((210, 80, 20), (170, 170, 170))

    # Track 1 (0-1s): no face visible
    l1 = gallery.match_or_register(red, track_id=1, timestamp_ms=0.0, last_timestamp_ms=1000.0, observation_count=5)
    gallery.set_crop_path(l1, None, face_visible=False, face_quality=0.0, face_reason="low_skin_ratio")

    # Track 2 (5-6s): same outfit, later verified face! Force separate entry with lower merge test
    comp_red = embedder.compute_composite(red)
    l2 = gallery.match_or_register(
        red, track_id=2, timestamp_ms=5000.0, last_timestamp_ms=6000.0,
        observation_count=6, composite=comp_red,
    )
    gallery.set_crop_path(l2, "/tmp/portrait_t2.jpg", face_visible=True, face_quality=0.84, face_reason="ok")

    # Track 3 (0-5s): different outfit, simultaneous, no face
    l3 = gallery.match_or_register(blue, track_id=3, timestamp_ms=0.0, last_timestamp_ms=5000.0, observation_count=8)
    gallery.set_crop_path(l3, "/tmp/should_be_blocked.jpg", face_visible=False, face_quality=0.0, face_reason="no_face_detected")

    gallery.consolidate_gallery(threshold=0.64)
    final_map = gallery.relabel_by_identification()

    entries = gallery.all_entries()
    assert len(entries) == 2

    # Track 1 & 2 share the identified Person 1 entry with verified portrait
    assert final_map[1] == final_map[2] == "Person 1"
    p1 = entries["Person 1"]
    assert p1.identified is True
    assert p1.face_visible is True
    assert p1.best_crop_path == "/tmp/portrait_t2.jpg"

    # Track 3 is Unidentified Person 1 with NO photo exposed
    assert final_map[3] == "Unidentified Person 1"
    u1 = entries["Unidentified Person 1"]
    assert u1.identified is False
    assert u1.face_visible is False
    assert u1.best_crop_path is None


def test_track_quality_gate_filters_short_and_hair_only_tracks():
    # Good upright full-body track (>= 5 obs, >= 350ms)
    good = SimpleNamespace(
        observations=[
            _make_obs(1, 0, 0.2, 0.2, 0.35, 0.75, 0.82),
            _make_obs(2, 100, 0.21, 0.2, 0.36, 0.75, 0.85),
            _make_obs(3, 200, 0.22, 0.2, 0.37, 0.75, 0.80),
            _make_obs(4, 300, 0.23, 0.2, 0.38, 0.75, 0.84),
            _make_obs(5, 420, 0.24, 0.2, 0.39, 0.75, 0.83),
        ]
    )
    assert _passes_track_quality_gate(good) is True

    # Short 3-frame / 80ms phantom track (matches real false positive!)
    short = SimpleNamespace(
        observations=[
            _make_obs(1, 0, 0.2, 0.2, 0.35, 0.75, 0.80),
            _make_obs(2, 40, 0.2, 0.2, 0.35, 0.75, 0.80),
            _make_obs(3, 80, 0.2, 0.2, 0.35, 0.75, 0.80),
        ]
    )
    assert _passes_track_quality_gate(short) is False

    # Flat horizontal low-confidence sliver (hair-only edge artifact)
    sliver_obs = _make_obs(1, 0, 0.2, 0.0, 0.35, 0.06, 0.42)
    assert _is_valid_person_observation(sliver_obs) is False
