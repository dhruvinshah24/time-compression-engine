"""
Person Re-Identification (ReID) Engine — Phase 7 v2 (Multi-Modal).

Provides persistent, high-accuracy person identity across video frames with
explicit separation between:
  - **Identified** persons (verified face visible above quality threshold)
  - **Unidentified** persons (tracked reliably by body appearance, but no
    clear face was ever seen — portrait photo is withheld from the dashboard)

Key upgrades over v1:
  1. **Multi-modal composite embeddings**:
       - Deep backbone features (MobileNetV3-Small at 256×128, GPU-accelerated)
       - Part-based center-weighted HSV + LAB color descriptor across 4 semantic
         body zones (head, upper torso, lower torso, legs) — LAB is far more
         robust to indoor lighting shifts than HSV alone.
       - Optional 128-dim SFace deep face embedding when YuNet + SFace ONNX
         models are present.
  2. **Multi-frame track embedding aggregation**:
       - Tracks aggregate quality-weighted embeddings across multiple good
         observations instead of relying on a single potentially blurry crop.
  3. **Multi-exemplar gallery matching (prevents identity drift)**:
       - Each gallery entry keeps up to `MAX_EXEMPLARS` diverse unit vectors.
       - Similarity blends centroid cosine + best exemplar cosine, with a
         clothing-color mismatch penalty so two people wearing different
         outfits do not falsely merge.
  4. **Temporal non-overlap invariant & fixed consolidation**:
       - Simultaneous distinct tracks cannot collapse into one person.
       - Merging preserves the highest-quality verified face portrait,
         face embedding, and exemplars.

Backwards-compatible public API: `AppearanceEmbedder`, `GalleryEntry`,
`PersonGallery`, `SIMILARITY_THRESHOLD`, `OVERLAP_REID_THRESHOLD`.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

logger = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────────
SIMILARITY_THRESHOLD   = 0.56   # Fused cosine threshold for reconnecting fragmented tracks
SIMILARITY_MARGIN      = 0.03   # Require clear separation from runner-up candidate
OVERLAP_REID_THRESHOLD = 0.88   # Strict bar if tracks overlap even briefly in time
MAX_ALLOWABLE_OVERLAP_MS = 250.0  # Simultaneous distinct people (>0.25s overlap) never merge
CONSOLIDATE_THRESHOLD  = 0.64   # Post-pass gallery merge threshold
MAX_EXEMPLARS          = 8      # Max diverse appearance exemplars kept per person
MAX_GALLERY_AGE_MS     = 300_000

# Official OpenCV Zoo SFace cosine thresholds
SFACE_SAME_THRESHOLD   = 0.363
SFACE_VETO_THRESHOLD   = 0.260  # Hard veto: definitely different people!

_MODELS_DIR            = Path(__file__).resolve().parent.parent / "models"
YOUTU_REID_MODEL_NAME  = "person_reid_youtu_2021nov.onnx"

EMBEDDING_DIM_YOUTU    = 768    # Tencent Youtu ReID embedding dimension
EMBEDDING_DIM_DEEP     = 576    # MobileNetV3-Small fallback dimension
# 4 body zones × (HSV: 16+8+8 = 32, LAB: 8+12+12 = 32) = 256 dims
EMBEDDING_DIM_COLOR    = 256
# Legacy constant preserved for imports
EMBEDDING_DIM_HIST     = EMBEDDING_DIM_COLOR

# Hard mismatch floor: if clothing color similarity is low, strongly penalize fusion
# (ImageNet MobileNetV3 silhouette features alone often score ~0.85-0.95 for different people!)
COLOR_MISMATCH_FLOOR   = 0.68
COLOR_MISMATCH_PENALTY = 0.45


def _l2_normalize(vec: np.ndarray) -> np.ndarray:
    vec = np.asarray(vec, dtype=np.float32).flatten()
    norm = float(np.linalg.norm(vec))
    if norm < 1e-8:
        return np.zeros_like(vec, dtype=np.float32)
    return vec / norm


def _cosine(a: Optional[np.ndarray], b: Optional[np.ndarray]) -> float:
    if a is None or b is None or a.shape != b.shape or a.size == 0:
        return 0.0
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na < 1e-8 or nb < 1e-8:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


@dataclass
class CompositeEmbedding:
    """Multi-modal representation of a person appearance."""
    deep: Optional[np.ndarray] = None    # L2-norm deep backbone vector (576-d)
    color: Optional[np.ndarray] = None   # L2-norm HSV+LAB body-zone vector (256-d)
    face: Optional[np.ndarray] = None    # L2-norm SFace vector (128-d), optional

    @property
    def combined(self) -> np.ndarray:
        """Single L2-normalised vector for legacy/serialised compatibility."""
        parts: list[np.ndarray] = []
        if self.deep is not None and np.linalg.norm(self.deep) > 1e-8:
            parts.append(self.deep * 0.78)
        if self.color is not None and np.linalg.norm(self.color) > 1e-8:
            parts.append(self.color * 0.62)
        if not parts:
            return np.zeros(EMBEDDING_DIM_COLOR, dtype=np.float32)
        return _l2_normalize(np.concatenate(parts))


def aggregate_composites(
    embeddings: list[CompositeEmbedding],
    weights: Optional[list[float]] = None,
) -> CompositeEmbedding:
    """Compute a quality-weighted average CompositeEmbedding across frames."""
    if not embeddings:
        return CompositeEmbedding()

    w = np.asarray(weights if weights and len(weights) == len(embeddings) else [1.0] * len(embeddings), dtype=np.float32)
    w = np.maximum(w, 1e-4)

    def _avg(attr: str) -> Optional[np.ndarray]:
        vecs = []
        w_sub = []
        for emb, wi in zip(embeddings, w):
            v = getattr(emb, attr)
            if v is not None and np.linalg.norm(v) > 1e-8:
                vecs.append(v)
                w_sub.append(wi)
        if not vecs:
            return None
        ws = np.asarray(w_sub, dtype=np.float32)
        ws /= ws.sum()
        stacked = np.stack(vecs, axis=0)
        return _l2_normalize((stacked * ws[:, None]).sum(axis=0))

    return CompositeEmbedding(
        deep=_avg("deep"),
        color=_avg("color"),
        face=_avg("face"),
    )


def compute_composite_similarity(q: CompositeEmbedding, g: CompositeEmbedding) -> float:
    """
    Compute fused similarity score in [0, 1]-like range between two persons.

    Uses:
      - Face embedding (strongest signal) when available on both sides
      - Deep appearance features (shape, clothing texture, hair/silhouette)
      - Part-based HSV+LAB clothing colors (with mismatch penalty)
    """
    has_deep = q.deep is not None and g.deep is not None and q.deep.shape == g.deep.shape and np.linalg.norm(q.deep) > 1e-8 and np.linalg.norm(g.deep) > 1e-8
    has_color = q.color is not None and g.color is not None and q.color.shape == g.color.shape and np.linalg.norm(q.color) > 1e-8 and np.linalg.norm(g.color) > 1e-8
    has_face = q.face is not None and g.face is not None and q.face.shape == g.face.shape and np.linalg.norm(q.face) > 1e-8 and np.linalg.norm(g.face) > 1e-8

    deep_sim = max(0.0, _cosine(q.deep, g.deep)) if has_deep else 0.0
    color_sim = max(0.0, _cosine(q.color, g.color)) if has_color else 0.0
    raw_face_sim = _cosine(q.face, g.face) if has_face else 0.0
    face_sim = max(0.0, raw_face_sim)

    # SFace face-identity boost & smart veto:
    #   - Strong SFace match (>= 0.363) → always same person!
    #   - Low SFace (< 0.260) → hard veto UNLESS Youtu ReID body embedding is strongly
    #     matching (deep_sim >= 0.58), which handles profile-vs-frontal view changes
    #     of the exact same person (e.g. turning head while walking).
    if has_face:
        if raw_face_sim >= SFACE_SAME_THRESHOLD:
            face_boost = 0.76 + 0.23 * min(1.0, (raw_face_sim - SFACE_SAME_THRESHOLD) / 0.34)
            return float(max(0.0, min(1.0, face_boost)))
        if raw_face_sim < SFACE_VETO_THRESHOLD:
            is_strong_youtu_body = has_deep and q.deep.shape[0] == EMBEDDING_DIM_YOUTU and deep_sim >= 0.58
            if not is_strong_youtu_body:
                return float(max(0.0, min(0.18, raw_face_sim * 0.5)))
            # Strong body match across viewpoint change → blend Youtu + color, don't let profile veto!
            return float(max(0.0, min(1.0, 0.70 * deep_sim + 0.30 * color_sim)))

    if has_face and has_deep and has_color:
        score = 0.55 * face_sim + 0.27 * deep_sim + 0.18 * color_sim
    elif has_face and has_color:
        score = 0.65 * face_sim + 0.35 * color_sim
    elif has_deep and has_color:
        # When real Youtu ReID (768-d) is active, trust it slightly more than ImageNet MobileNetV3
        is_youtu = q.deep.shape[0] == EMBEDDING_DIM_YOUTU
        score = (0.65 * deep_sim + 0.35 * color_sim) if is_youtu else (0.42 * deep_sim + 0.58 * color_sim)
    elif has_deep:
        score = deep_sim
    elif has_color:
        score = color_sim
    elif has_face:
        score = face_sim
    else:
        return 0.0

    # Penalize clear clothing color mismatch when both have reliable body color
    if has_color and not has_face and color_sim < COLOR_MISMATCH_FLOOR:
        score -= COLOR_MISMATCH_PENALTY * (1.0 - color_sim / COLOR_MISMATCH_FLOOR)

    return float(max(0.0, min(1.0, score)))


# ── Appearance Embedder ────────────────────────────────────────────────────────

class AppearanceEmbedder:
    """
    Computes multi-modal appearance descriptors from a person crop (BGR numpy).

    Uses GPU-accelerated MobileNetV3-Small (256×128 input) + center-weighted
    4-zone HSV/LAB clothing descriptor. Falls back seamlessly to HSV/LAB
    histogram-only mode if torch/torchvision is unavailable.
    """

    def __init__(self) -> None:
        self._mode: str = "histogram"
        self._youtu_net = None
        self._model = None
        self._transform = None
        self._device = None
        if not self._try_load_youtu_reid():
            self._try_load_deep_model()

    def _try_load_youtu_reid(self) -> bool:
        """Load official Tencent Youtu deep Person ReID ONNX model if present."""
        env_path = os.getenv("TCE_YOUTU_REID_MODEL_PATH")
        model_path = Path(env_path) if env_path else (_MODELS_DIR / YOUTU_REID_MODEL_NAME)
        if not model_path.is_file():
            return False
        try:
            net = cv2.dnn.readNetFromONNX(str(model_path))
            net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
            net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
            self._youtu_net = net
            self._mode = "deep+color"
            logger.info(
                "[ReID] Loaded Tencent Youtu deep Person ReID model (768-d): %s",
                model_path,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("[ReID] Failed to load Youtu ReID ONNX (%s) — trying MobileNetV3", exc)
            return False

    def _try_load_deep_model(self) -> None:
        """Attempt to load MobileNetV3-Small from torchvision."""
        try:
            import torch
            import torchvision.models as tvm
            import torchvision.transforms as T

            device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
            weights = tvm.MobileNet_V3_Small_Weights.DEFAULT
            backbone = tvm.mobilenet_v3_small(weights=weights)
            # Drop classifier → keep pooled feature map
            self._model = torch.nn.Sequential(*list(backbone.children())[:-1])
            self._model.to(device).eval()

            self._transform = T.Compose([
                T.ToPILImage(),
                # Standard Person ReID 2:1 aspect ratio (twice the resolution of v1)
                T.Resize((256, 128)),
                T.ToTensor(),
                T.Normalize(
                    mean=[0.485, 0.456, 0.406],
                    std=[0.229, 0.224, 0.225],
                ),
            ])
            self._device = device
            self._mode = "deep+color"
            logger.info(
                "[ReID] Multi-modal appearance embedder ready on %s (MobileNetV3-Small 256×128 + HSV/LAB body zones)",
                device,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[ReID] Deep model unavailable (%s) — using HSV/LAB body-zone descriptor only",
                exc,
            )
            self._mode = "histogram"

    @property
    def mode(self) -> str:
        """Return 'deep+color' or 'histogram'."""
        return self._mode

    def compute_composite(
        self,
        crop_bgr: np.ndarray,
        face_embedding: Optional[np.ndarray] = None,
    ) -> CompositeEmbedding:
        """Compute separated deep, color (HSV+LAB), and optional face vectors."""
        if crop_bgr is None or crop_bgr.size == 0 or crop_bgr.ndim != 3:
            return CompositeEmbedding(face=face_embedding)
        h, w = crop_bgr.shape[:2]
        if h < 24 or w < 12:
            return CompositeEmbedding(face=face_embedding)

        color_vec = self._compute_part_color_descriptor(crop_bgr)
        deep_vec = self._compute_deep(crop_bgr) if self._mode == "deep+color" else None
        norm_face = _l2_normalize(face_embedding) if face_embedding is not None else None
        return CompositeEmbedding(deep=deep_vec, color=color_vec, face=norm_face)

    def compute(self, crop_bgr: np.ndarray) -> np.ndarray:
        """
        Compute and L2-normalise a single combined appearance vector.

        Preserved for backwards compatibility (e.g., callers expecting 1-D array).
        """
        comp = self.compute_composite(crop_bgr)
        if comp.deep is None and comp.color is None:
            dim = (EMBEDDING_DIM_DEEP + EMBEDDING_DIM_COLOR) if self._mode == "deep+color" else EMBEDDING_DIM_COLOR
            return np.zeros(dim, dtype=np.float32)
        return comp.combined

    def _compute_deep(self, crop_bgr: np.ndarray) -> Optional[np.ndarray]:
        """Extract Youtu ReID (768-d) or MobileNetV3 (576-d) deep person embedding."""
        if self._youtu_net is not None:
            try:
                rgb = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2RGB)
                resized = cv2.resize(rgb, (128, 256), interpolation=cv2.INTER_LINEAR).astype(np.float32) / 255.0
                mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
                std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
                norm = (resized - mean) / std
                blob = np.transpose(norm, (2, 0, 1))[None, ...]  # NCHW
                self._youtu_net.setInput(blob)
                feat = self._youtu_net.forward()
                return _l2_normalize(feat.flatten().astype(np.float32))
            except Exception as exc:  # noqa: BLE001
                logger.debug("[ReID] Youtu ReID inference failed: %s", exc)
                return None

        import torch

        try:
            rgb = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2RGB)
            tensor = self._transform(rgb).unsqueeze(0).to(self._device)
            with torch.no_grad():
                feat = self._model(tensor)
            vec = feat.squeeze().cpu().numpy().astype(np.float32)
            return _l2_normalize(vec)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[ReID] Deep feature extraction failed: %s", exc)
            return None

    def _compute_part_color_descriptor(self, crop_bgr: np.ndarray) -> np.ndarray:
        """
        Center-weighted 4-zone HSV + LAB clothing descriptor (256 dims).

        Body zones:
          0: Head / hair / neck   ( 0% – 16%)  weight 0.70
          1: Upper torso / shirt  (16% – 48%)  weight 1.25  (most discriminative!)
          2: Lower torso / hips   (48% – 70%)  weight 1.00
          3: Legs / shoes         (70% – 100%) weight 0.90

        A horizontal Gaussian mask suppresses outer background pixels so the
        descriptor focuses on the foreground person instead of the wall/floor.
        """
        # Standardize to consistent size and focus on inner 70% width to drop background walls
        h0, w0 = crop_bgr.shape[:2]
        mx = int(round(w0 * 0.15))
        fg_crop = crop_bgr[:, mx:w0 - mx] if (w0 - 2 * mx) >= 12 else crop_bgr
        norm_img = cv2.resize(fg_crop, (64, 128), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(norm_img, cv2.COLOR_BGR2HSV)
        lab = cv2.cvtColor(norm_img, cv2.COLOR_BGR2LAB)

        h, w = norm_img.shape[:2]
        # Horizontal Gaussian foreground weight (suppresses outer edges)
        xs = np.linspace(-1.0, 1.0, w, dtype=np.float32)
        gauss_x = np.exp(-2.8 * xs * xs)  # tightly weighted on person torso centerline
        spatial_weight = np.repeat(gauss_x[None, :], h, axis=0)

        zones = [
            (0.00, 0.16, 0.45),   # head / hair (lower weight — people share dark hair)
            (0.16, 0.50, 1.50),   # upper torso (shirt/jacket — most discriminative)
            (0.50, 0.72, 1.15),   # lower torso / waist
            (0.72, 1.00, 1.05),   # legs / trousers / shoes
        ]

        features: list[np.ndarray] = []
        for y0_r, y1_r, z_weight in zones:
            y0 = int(round(y0_r * h))
            y1 = max(y0 + 1, int(round(y1_r * h)))
            hsv_z = hsv[y0:y1, :]
            lab_z = lab[y0:y1, :]
            w_z = spatial_weight[y0:y1, :]

            # HSV weighted histograms: 16 + 8 + 8 = 32 dims
            for ch, bins, max_val in ((0, 16, 180.0), (1, 8, 256.0), (2, 8, 256.0)):
                hist, _ = np.histogram(hsv_z[:, :, ch], bins=bins, range=(0.0, max_val), weights=w_z)
                hist = hist.astype(np.float32)
                s = float(hist.sum())
                features.append((hist / (s + 1e-8)) * z_weight)

            # LAB weighted histograms: 8 + 12 + 12 = 32 dims (lighting-robust chrominance!)
            for ch, bins, max_val in ((0, 8, 256.0), (1, 12, 256.0), (2, 12, 256.0)):
                hist, _ = np.histogram(lab_z[:, :, ch], bins=bins, range=(0.0, max_val), weights=w_z)
                hist = hist.astype(np.float32)
                s = float(hist.sum())
                features.append((hist / (s + 1e-8)) * z_weight)

        return _l2_normalize(np.concatenate(features))


# ── Gallery Entry ──────────────────────────────────────────────────────────────

@dataclass
class GalleryEntry:
    """Stores all identity information known about one tracked person."""
    person_label: str                                # "Person 1", "Unidentified Person 1", …
    embedding: np.ndarray                            # combined L2-norm centroid (backwards compat)
    composite: Optional[CompositeEmbedding] = None   # separated deep + color + face centroid
    exemplars: list[CompositeEmbedding] = field(default_factory=list)
    first_seen_ms: float = 0.0
    last_seen_ms: float = 0.0
    observation_count: int = 0
    best_crop_path: Optional[str] = None             # ONLY set when face_visible is True
    face_visible: bool = False
    face_quality: float = 0.0
    face_reason: str = "no_face_detected"
    identified: bool = False
    display_name: str = ""
    entry_direction: Optional[str] = None
    track_ids: list[int] = field(default_factory=list)


# ── Person Gallery ─────────────────────────────────────────────────────────────

class PersonGallery:
    """
    Maintains a gallery of tracked persons using multi-modal, multi-exemplar
    identity matching with strict temporal non-overlap invariants.

    Thread-safety: single-threaded within one pipeline run.
    """

    def __init__(
        self,
        embedder: AppearanceEmbedder,
        similarity_threshold: float = SIMILARITY_THRESHOLD,
    ) -> None:
        self._embedder = embedder
        self._threshold = similarity_threshold
        self._margin = SIMILARITY_MARGIN
        self._entries: dict[str, GalleryEntry] = {}
        self._track_to_label: dict[int, str] = {}
        self._track_intervals: dict[int, tuple[float, float]] = {}
        self._track_centers: dict[int, tuple[float, float]] = {}
        self._next_id: int = 1

    # ── Public API ──────────────────────────────────────────────────────────

    def match_or_register(
        self,
        crop_bgr: np.ndarray,
        track_id: int,
        timestamp_ms: float = 0.0,
        entry_direction: Optional[str] = None,
        last_timestamp_ms: Optional[float] = None,
        observation_count: int = 1,
        track_center: tuple[float, float] | None = None,
        composite: Optional[CompositeEmbedding] = None,
    ) -> str:
        """
        Match a track against existing gallery entries or register a new person.

        If `composite` is provided (e.g. from multi-frame track aggregation),
        it is used directly instead of computing from a single crop.
        """
        end_ts = last_timestamp_ms if last_timestamp_ms is not None else timestamp_ms
        add_obs = max(1, observation_count)

        # Already assigned → refresh timestamps only
        if track_id in self._track_to_label:
            label = self._track_to_label[track_id]
            if label in self._entries:
                entry = self._entries[label]
                entry.first_seen_ms = min(entry.first_seen_ms, timestamp_ms)
                entry.last_seen_ms = max(entry.last_seen_ms, end_ts)
            return label

        self._track_intervals[track_id] = (timestamp_ms, end_ts)
        if track_center is not None:
            self._track_centers[track_id] = track_center

        query_comp = composite if composite is not None else self._embedder.compute_composite(crop_bgr)

        best_label, best_sim = self._find_best_match(
            query_comp,
            start_ms=timestamp_ms,
            end_ms=end_ts,
            track_center=track_center,
        )

        if best_label is not None and best_sim >= self._threshold:
            label = best_label
            entry = self._entries[label]
            self._merge_embedding_into_entry(entry, query_comp, weight=float(min(add_obs, 15)))
            entry.first_seen_ms = min(entry.first_seen_ms, timestamp_ms)
            entry.last_seen_ms = max(entry.last_seen_ms, end_ts)
            entry.observation_count += add_obs
            if track_id not in entry.track_ids:
                entry.track_ids.append(track_id)
            logger.debug(
                "[ReID] Track %d re-identified as %s (fused_sim=%.3f)",
                track_id, label, best_sim,
            )
        else:
            label = f"Person {self._next_id}"
            self._next_id += 1
            self._entries[label] = GalleryEntry(
                person_label=label,
                embedding=query_comp.combined,
                composite=query_comp,
                exemplars=[query_comp],
                first_seen_ms=timestamp_ms,
                last_seen_ms=end_ts,
                observation_count=add_obs,
                entry_direction=entry_direction,
                track_ids=[track_id],
                display_name=label,
            )
            logger.info(
                "[ReID] New person registered: %s (track %d, best_sim=%.3f)",
                label, track_id, best_sim or 0.0,
            )

        self._track_to_label[track_id] = label
        return label

    def set_crop_path(
        self,
        person_label: str,
        crop_path: str | None,
        face_visible: bool = False,
        face_quality: float = 0.0,
        face_reason: str = "no_face_detected",
        face_embedding: Optional[np.ndarray] = None,
    ) -> None:
        """
        Store a verified face portrait if and only if `face_visible` is True
        and its quality score improves upon any prior portrait for this person.
        """
        if person_label not in self._entries:
            return
        entry = self._entries[person_label]
        if face_visible and crop_path and face_quality >= entry.face_quality:
            entry.best_crop_path = crop_path
            entry.face_visible = True
            entry.identified = True
            entry.face_quality = float(face_quality)
            entry.face_reason = "ok"
            if face_embedding is not None:
                norm_f = _l2_normalize(face_embedding)
                if entry.composite is None:
                    entry.composite = CompositeEmbedding(face=norm_f)
                else:
                    entry.composite.face = norm_f
        elif not entry.face_visible:
            # Never leak a non-face / hair-only crop path
            entry.best_crop_path = None
            entry.face_visible = False
            entry.identified = False
            entry.face_reason = face_reason

    def get_label(self, track_id: int) -> Optional[str]:
        """Look up an already-assigned person label."""
        return self._track_to_label.get(track_id)

    def all_entries(self) -> dict[str, GalleryEntry]:
        """Return a shallow copy of the gallery."""
        return dict(self._entries)

    def relabel_by_identification(self) -> dict[int, str]:
        """
        Assign clean final labels sorted chronologically:
          - Verified face visible → "Person 1", "Person 2", ... (identified=True)
          - No verified face      → "Unidentified Person 1", ... (identified=False, best_crop_path=None)

        Returns refreshed `{track_id: final_label}` mapping.
        """
        entries = sorted(
            self._entries.values(),
            key=lambda e: (0 if e.face_visible else 1, e.first_seen_ms, e.person_label),
        )
        new_entries: dict[str, GalleryEntry] = {}
        new_track_map: dict[int, str] = {}
        id_idx = 1
        unid_idx = 1

        for entry in entries:
            if entry.face_visible and entry.best_crop_path:
                final_label = f"Person {id_idx}"
                id_idx += 1
                entry.identified = True
                entry.display_name = final_label
            else:
                final_label = f"Unidentified Person {unid_idx}"
                unid_idx += 1
                entry.identified = False
                entry.face_visible = False
                entry.best_crop_path = None
                entry.display_name = final_label

            entry.person_label = final_label
            new_entries[final_label] = entry
            for tid in entry.track_ids:
                new_track_map[tid] = final_label

        self._entries = new_entries
        self._track_to_label = new_track_map
        return dict(new_track_map)

    def to_dict(self) -> dict:
        """Serialisable summary for pipeline metadata and timeline API."""
        out = {}
        for label, entry in self._entries.items():
            comp = entry.composite or CompositeEmbedding()
            out[label] = {
                "person_label": entry.person_label,
                "display_name": entry.display_name or entry.person_label,
                "identified": bool(entry.identified and entry.face_visible),
                "first_seen_ms": entry.first_seen_ms,
                "last_seen_ms": entry.last_seen_ms,
                "observation_count": entry.observation_count,
                # Strictly suppress crop path unless a verified face is visible
                "best_crop_path": entry.best_crop_path if entry.face_visible else None,
                "face_visible": bool(entry.face_visible),
                "face_quality": round(float(entry.face_quality), 4),
                "face_reason": entry.face_reason,
                "entry_direction": entry.entry_direction,
                "track_ids": list(entry.track_ids),
                "embedding": entry.embedding.astype(float).tolist(),
                "deep_embedding": comp.deep.astype(float).tolist() if comp.deep is not None else None,
                "color_embedding": comp.color.astype(float).tolist() if comp.color is not None else None,
                "face_embedding": comp.face.astype(float).tolist() if comp.face is not None else None,
            }
        return out

    def consolidate_gallery(self, threshold: float = CONSOLIDATE_THRESHOLD) -> int:
        """
        Merge fragmented gallery entries representing the same person using
        multi-modal fused similarity while enforcing temporal non-overlap.

        Also preserves the highest-quality verified face portrait & face
        embedding when merging `e2` into `e1`.
        """
        labels = list(self._entries.keys())
        merged_count = 0
        to_delete: set[str] = set()

        for i in range(len(labels)):
            l1 = labels[i]
            if l1 in to_delete or l1 not in self._entries:
                continue
            e1 = self._entries[l1]

            for j in range(i + 1, len(labels)):
                l2 = labels[j]
                if l2 in to_delete or l2 not in self._entries:
                    continue
                e2 = self._entries[l2]

                sim = self._entry_pair_similarity(e1, e2)
                if sim < threshold:
                    continue

                if self._entries_overlap(e1, e2, sim):
                    continue

                # Merge e2 into e1 (weighted by observation count)
                w1 = float(max(1, e1.observation_count))
                w2 = float(max(1, e2.observation_count))
                c1 = e1.composite or CompositeEmbedding()
                c2 = e2.composite or CompositeEmbedding()
                merged_comp = aggregate_composites([c1, c2], [w1, w2])
                e1.composite = merged_comp
                e1.embedding = merged_comp.combined

                # Keep diverse exemplars up to MAX_EXEMPLARS
                for ex in e2.exemplars:
                    self._add_exemplar(e1, ex)

                # Preserve the best verified face portrait! (Fixes v1 bug.)
                if e2.face_visible and e2.best_crop_path and (
                    not e1.face_visible or e2.face_quality > e1.face_quality
                ):
                    e1.best_crop_path = e2.best_crop_path
                    e1.face_visible = True
                    e1.identified = True
                    e1.face_quality = e2.face_quality
                    e1.face_reason = e2.face_reason

                e1.first_seen_ms = min(e1.first_seen_ms, e2.first_seen_ms)
                e1.last_seen_ms = max(e1.last_seen_ms, e2.last_seen_ms)
                e1.observation_count += e2.observation_count
                for tid in e2.track_ids:
                    if tid not in e1.track_ids:
                        e1.track_ids.append(tid)
                    self._track_to_label[tid] = l1
                to_delete.add(l2)
                merged_count += 1
                logger.info(
                    "[ReID] Consolidated %s into %s (fused_sim=%.3f)", l2, l1, sim
                )

        for lbl in to_delete:
            del self._entries[lbl]

        return merged_count

    # ── Internal Helpers ────────────────────────────────────────────────────

    def _entry_pair_similarity(self, e1: GalleryEntry, e2: GalleryEntry) -> float:
        c1 = e1.composite or CompositeEmbedding()
        c2 = e2.composite or CompositeEmbedding()
        centroid_sim = compute_composite_similarity(c1, c2)
        best_ex_sim = centroid_sim
        for ex1 in (e1.exemplars or [c1]):
            for ex2 in (e2.exemplars or [c2]):
                s = compute_composite_similarity(ex1, ex2)
                if s > best_ex_sim:
                    best_ex_sim = s
        return 0.50 * centroid_sim + 0.50 * best_ex_sim

    def _score_query_against_entry(self, query: CompositeEmbedding, entry: GalleryEntry) -> float:
        centroid_comp = entry.composite or CompositeEmbedding()
        centroid_sim = compute_composite_similarity(query, centroid_comp)
        if not entry.exemplars:
            return centroid_sim
        max_ex_sim = max(compute_composite_similarity(query, ex) for ex in entry.exemplars)
        # Blend centroid stability with exemplar view-point flexibility
        return 0.45 * centroid_sim + 0.55 * max_ex_sim

    def _merge_embedding_into_entry(
        self, entry: GalleryEntry, new_comp: CompositeEmbedding, weight: float = 1.0
    ) -> None:
        old_comp = entry.composite or CompositeEmbedding()
        old_w = float(max(1, min(entry.observation_count, 50)))
        merged = aggregate_composites([old_comp, new_comp], [old_w, weight])
        entry.composite = merged
        entry.embedding = merged.combined
        self._add_exemplar(entry, new_comp)

    @staticmethod
    def _add_exemplar(entry: GalleryEntry, candidate: CompositeEmbedding) -> None:
        if len(entry.exemplars) < MAX_EXEMPLARS:
            entry.exemplars.append(candidate)
            return
        # Only replace an existing exemplar if candidate adds viewpoint diversity
        min_sim = min(compute_composite_similarity(candidate, ex) for ex in entry.exemplars)
        if min_sim < 0.88:
            # Replace the most redundant (oldest middle) exemplar, keeping slot 0
            entry.exemplars.pop(1)
            entry.exemplars.append(candidate)

    def _entries_overlap(self, e1: GalleryEntry, e2: GalleryEntry, sim: float) -> bool:
        for tid1 in e1.track_ids:
            t1 = self._track_intervals.get(tid1)
            if not t1:
                continue
            for tid2 in e2.track_ids:
                t2 = self._track_intervals.get(tid2)
                if not t2:
                    continue
                overlap = max(0.0, min(t1[1], t2[1]) - max(t1[0], t2[0]))
                c1, c2 = self._track_centers.get(tid1), self._track_centers.get(tid2)
                same_spot = (
                    c1 is not None
                    and c2 is not None
                    and float(np.linalg.norm(np.asarray(c1) - np.asarray(c2))) < 0.08
                )
                if overlap > MAX_ALLOWABLE_OVERLAP_MS or (overlap > 0.0 and not same_spot and sim < OVERLAP_REID_THRESHOLD):
                    return True
        return False

    def _find_best_match(
        self,
        query: CompositeEmbedding,
        start_ms: float = 0.0,
        end_ms: float = 0.0,
        track_center: tuple[float, float] | None = None,
    ) -> tuple[Optional[str], float]:
        """Find best matching gallery entry while strictly excluding co-present people."""
        if not self._entries:
            return None, 0.0

        best_label: Optional[str] = None
        best_sim: float = 0.0
        eligible_scores: list[float] = []

        for label, entry in self._entries.items():
            sim = self._score_query_against_entry(query, entry)

            # Invariant: a person cannot occupy two distinct active tracks simultaneously
            overlaps = False
            for tid in entry.track_ids:
                ti = self._track_intervals.get(tid)
                if ti is None:
                    continue
                ov = max(0.0, min(end_ms, ti[1]) - max(start_ms, ti[0]))
                prior_center = self._track_centers.get(tid)
                same_spot = (
                    track_center is not None
                    and prior_center is not None
                    and float(np.linalg.norm(np.asarray(track_center) - np.asarray(prior_center))) < 0.08
                )
                if ov > MAX_ALLOWABLE_OVERLAP_MS or (ov > 0.0 and not same_spot and sim < OVERLAP_REID_THRESHOLD):
                    overlaps = True
                    break
            if overlaps:
                continue

            eligible_scores.append(sim)
            if sim > best_sim:
                best_sim = sim
                best_label = label

        if best_label is None or best_sim < self._threshold:
            return None, best_sim
        ranked = sorted(eligible_scores, reverse=True)
        if len(ranked) > 1 and (best_sim - ranked[1]) < self._margin:
            return None, best_sim
        return best_label, best_sim
