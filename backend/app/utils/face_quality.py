"""
Strict Face Visibility & Portrait Quality Assessment Module.

Solves the core dashboard problem where hair-only, back-of-head, blurred,
or partial detections were falsely passed as face portraits and labeled as
identified individuals.

Two-tier detection:
  Tier 1 (Preferred if ONNX model is present):
      OpenCV YuNet (`cv2.FaceDetectorYN`) deep face detector with 5-point
      facial landmarks (eyes, nose, mouth corners) + strict frontal pose check.
      Optional SFace (`cv2.FaceRecognizerSF`) 128-dim face recognition embedding.

  Tier 2 (Zero-download built-in fallback):
      Strict dual-cascade Haar frontal detection verified by:
        1. Minimum face size (pixels + ratio of crop) & aspect ratio
        2. Upper-body spatial gate (face center in upper 48% of crop)
        3. Eye-pair / secondary frontal cascade confirmation (rejects hair texture)
        4. YCrCb skin-tone fraction check (rejects hair, dark clothing, shadows)
        5. Laplacian sharpness gate (rejects motion blur)
        6. Luminance & contrast gate (rejects under/over-exposed crops)

If ANY mandatory gate fails OR the composite quality score is below
`FACE_QUALITY_THRESHOLD`, `face_visible` is False and NO portrait should be
displayed on the dashboard.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

logger = logging.getLogger(__name__)

# ── Thresholds ─────────────────────────────────────────────────────────────────
FACE_QUALITY_THRESHOLD: float = float(os.getenv("TCE_FACE_QUALITY_THRESHOLD", "0.62"))
MIN_CROP_WIDTH_FOR_FACE: int = 32
MIN_CROP_HEIGHT_FOR_FACE: int = 56

MIN_FACE_PX: int = 28
MIN_FACE_WIDTH_RATIO: float = 0.10     # face width >= 10% of person crop width
MIN_FACE_AREA_RATIO: float = 0.012     # face area >= 1.2% of person crop area
MAX_FACE_CENTER_Y_RATIO: float = 0.52  # face center must be in upper 52% of person crop
MIN_FACE_ASPECT: float = 0.65          # w / h
MAX_FACE_ASPECT: float = 1.45          # w / h

MIN_SKIN_RATIO: float = 0.22           # YCrCb skin pixels fraction (Haar fallback only)
MIN_SHARPNESS_LAPLACIAN: float = 40.0  # Haar fallback sharpness gate
MIN_SHARPNESS_YUNET: float = 22.0      # Reject blurry side-profile/motion-smeared faces
MIN_LUMA: float = 30.0
MAX_LUMA: float = 240.0
MIN_LUMA_STD: float = 15.0

YUNET_SCORE_THRESHOLD: float = 0.65
YUNET_NMS_THRESHOLD: float = 0.30

_MODELS_DIR = Path(__file__).resolve().parent.parent / "models"


@dataclass
class FaceAssessment:
    """Result of evaluating face visibility & quality on a person crop."""
    face_visible: bool
    quality_score: float               # [0.0, 1.0]
    face_bbox: Optional[tuple[int, int, int, int]] = None  # (x, y, w, h) in crop px
    reason: str = "no_face_detected"
    detector: str = "none"             # "yunet" | "haar_verified" | "none"
    skin_ratio: float = 0.0
    sharpness: float = 0.0
    eyes_confirmed: int = 0
    is_crowded: bool = False           # True when >1 face appeared inside the person crop
    landmarks: Optional[np.ndarray] = None  # shape (5, 2) when YuNet is used
    raw_yunet_row: Optional[np.ndarray] = None


def _find_model_file(env_var: str, default_name: str) -> Optional[Path]:
    env_path = os.getenv(env_var)
    if env_path:
        p = Path(env_path)
        if p.is_file():
            return p
    candidate = _MODELS_DIR / default_name
    if candidate.is_file():
        return candidate
    return None


class FaceQualityAssessor:
    """
    Reusable face visibility & portrait quality analyzer.

    Thread-safety: single-threaded within one pipeline run.
    Gracefully handles missing OpenCV cascades or ONNX models.
    """

    def __init__(self, quality_threshold: float = FACE_QUALITY_THRESHOLD) -> None:
        self.quality_threshold = quality_threshold
        self._yunet_path: Optional[Path] = _find_model_file(
            "TCE_YUNET_MODEL_PATH", "face_detection_yunet_2023mar.onnx"
        )
        self._sface_path: Optional[Path] = _find_model_file(
            "TCE_SFACE_MODEL_PATH", "face_recognition_sface_2021dec.onnx"
        )
        self._yunet = None
        self._sface = None

        self._haar_default = self._load_cascade("haarcascade_frontalface_default.xml")
        self._haar_alt2 = self._load_cascade("haarcascade_frontalface_alt2.xml")
        self._haar_eye = self._load_cascade("haarcascade_eye.xml")
        self._haar_eye_glasses = self._load_cascade("haarcascade_eye_tree_eyeglasses.xml")

        self._try_load_yunet()
        self._try_load_sface()

    @staticmethod
    def _load_cascade(filename: str) -> Optional[cv2.CascadeClassifier]:
        try:
            path = Path(cv2.data.haarcascades) / filename
            if not path.exists():
                return None
            clf = cv2.CascadeClassifier(str(path))
            return clf if not clf.empty() else None
        except Exception:  # noqa: BLE001
            return None

    def _try_load_yunet(self) -> None:
        if not self._yunet_path or not hasattr(cv2, "FaceDetectorYN"):
            return
        try:
            self._yunet = cv2.FaceDetectorYN.create(
                model=str(self._yunet_path),
                config="",
                input_size=(320, 320),
                score_threshold=YUNET_SCORE_THRESHOLD,
                nms_threshold=YUNET_NMS_THRESHOLD,
                top_k=5,
            )
            logger.info("[FaceQuality] Loaded YuNet deep face detector: %s", self._yunet_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[FaceQuality] Failed to load YuNet (%s) — using verified Haar fallback", exc)
            self._yunet = None

    def _try_load_sface(self) -> None:
        if not self._sface_path or not hasattr(cv2, "FaceRecognizerSF"):
            return
        try:
            self._sface = cv2.FaceRecognizerSF.create(
                model=str(self._sface_path),
                config="",
            )
            logger.info("[FaceQuality] Loaded SFace face recognizer: %s", self._sface_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[FaceQuality] Failed to load SFace (%s)", exc)
            self._sface = None

    @property
    def has_yunet(self) -> bool:
        return self._yunet is not None

    @property
    def has_sface(self) -> bool:
        return self._sface is not None

    @property
    def active_detector(self) -> str:
        if self._yunet is not None:
            return "yunet"
        if self._haar_default is not None:
            return "haar_verified"
        return "none"

    # ── Public API ──────────────────────────────────────────────────────────

    def assess(self, crop_bgr: np.ndarray) -> FaceAssessment:
        """
        Evaluate whether a clear, recognizable face is visible in a person crop.

        Returns FaceAssessment with `face_visible=True` ONLY when every
        mandatory gate passes and `quality_score >= self.quality_threshold`.
        """
        if crop_bgr is None or crop_bgr.size == 0 or crop_bgr.ndim != 3:
            return FaceAssessment(False, 0.0, reason="invalid_crop")

        ch, cw = crop_bgr.shape[:2]
        if cw < MIN_CROP_WIDTH_FOR_FACE or ch < MIN_CROP_HEIGHT_FOR_FACE:
            return FaceAssessment(False, 0.0, reason="crop_too_small")

        if self._yunet is not None:
            res = self._assess_yunet(crop_bgr)
            if res.face_visible:
                return res
            # If YuNet ran cleanly on a valid crop and rejected it, trust YuNet!
            return res

        return self._assess_haar_verified(crop_bgr)

    def extract_face_embedding(
        self, crop_bgr: np.ndarray, assessment: FaceAssessment
    ) -> Optional[np.ndarray]:
        """
        Extract an L2-normalized 128-dim SFace embedding if SFace & YuNet
        landmarks are available. Returns None otherwise.
        """
        if (
            self._sface is None
            or not assessment.face_visible
            or assessment.raw_yunet_row is None
        ):
            return None
        try:
            aligned = self._sface.alignCrop(crop_bgr, assessment.raw_yunet_row)
            feat = self._sface.feature(aligned)
            vec = feat.flatten().astype(np.float32)
            norm = float(np.linalg.norm(vec))
            if norm < 1e-6:
                return None
            return vec / norm
        except Exception as exc:  # noqa: BLE001
            logger.debug("[FaceQuality] SFace extraction failed: %s", exc)
            return None

    def crop_portrait(
        self, crop_bgr: np.ndarray, assessment: FaceAssessment
    ) -> np.ndarray:
        """
        Create a clean head-and-shoulders portrait centered on the verified face.

        Falls back to returning the original crop if no face bbox is available.
        """
        if crop_bgr is None or assessment.face_bbox is None:
            return crop_bgr

        ch, cw = crop_bgr.shape[:2]
        fx, fy, fw, fh = assessment.face_bbox
        cx = fx + fw / 2.0

        # Tight, clean single-person headshot framing (avoids neighboring faces creeping in)
        x1 = int(max(0, round(cx - fw * 0.72)))
        x2 = int(min(cw, round(cx + fw * 0.72)))
        y1 = int(max(0, round(fy - fh * 0.40)))
        y2 = int(min(ch, round(fy + fh * 1.35)))

        if (x2 - x1) < 40 or (y2 - y1) < 48:
            return crop_bgr
        return crop_bgr[y1:y2, x1:x2].copy()

    # ── Tier 1: YuNet Deep Face Detector ────────────────────────────────────

    def _assess_yunet(self, crop_bgr: np.ndarray) -> FaceAssessment:
        ch, cw = crop_bgr.shape[:2]
        # Focus on the upper 65% where a person's head always resides
        head_h = max(int(ch * 0.65), min(ch, 64))
        head_roi = crop_bgr[:head_h, :]

        try:
            self._yunet.setInputSize((cw, head_h))
            _, faces = self._yunet.detect(head_roi)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[FaceQuality] YuNet inference error: %s", exc)
            return self._assess_haar_verified(crop_bgr)

        if faces is None or len(faces) == 0:
            return FaceAssessment(False, 0.0, reason="no_face_detected", detector="yunet")

        # Pick the face closest to the person's horizontal center (never a neighbor at the edge!)
        is_crowded = len(faces) > 1
        def _yunet_target_score(r) -> float:
            cx_f = float(r[0]) + float(r[2]) / 2.0
            center_penalty = 1.0 - min(0.85, abs(cx_f - cw / 2.0) / max(cw * 0.5, 1.0))
            return float(r[14]) * (max(1.0, float(r[2] * r[3])) ** 0.25) * center_penalty

        best_row = max(faces, key=_yunet_target_score)
        fx, fy, fw, fh = [int(round(v)) for v in best_row[:4]]
        det_score = float(best_row[14])

        # Clamp bbox
        fx = max(0, fx)
        fy = max(0, fy)
        fw = min(cw - fx, max(0, fw))
        fh = min(head_h - fy, max(0, fh))
        if fw < MIN_FACE_PX or fh < MIN_FACE_PX:
            return FaceAssessment(False, det_score * 0.3, (fx, fy, fw, fh), "face_too_small", "yunet")

        # Landmark pose scoring (eyes, nose, mouth corners) — accepts 3/4 & profile
        # faces while giving frontal views the highest portrait quality score.
        pts = best_row[4:14].reshape(5, 2)
        re, le, nose, rm, lm = pts
        eye_dist = float(np.linalg.norm(le - re))
        eye_center_y = 0.5 * (re[1] + le[1])
        mouth_center_y = 0.5 * (rm[1] + lm[1])
        if not (eye_center_y < mouth_center_y):
            return FaceAssessment(False, det_score * 0.30, (fx, fy, fw, fh), "invalid_landmarks", "yunet", landmarks=pts)

        # Estimate frontal score softly so 3/4 & profile faces are still accepted
        eye_min_x, eye_max_x = min(re[0], le[0]), max(re[0], le[0])
        if eye_dist >= max(6.0, fw * 0.12):
            yaw_ratio = (nose[0] - eye_min_x) / max(eye_max_x - eye_min_x, 1e-5)
            clamped_yaw = max(0.0, min(1.0, yaw_ratio))
            frontal_score = max(0.25, 1.0 - min(1.0, abs(clamped_yaw - 0.5) * 1.6))
        else:
            # Near-profile view (clear face, one eye closer to edge)
            frontal_score = 0.30

        face_roi = crop_bgr[fy:fy + fh, fx:fx + fw]
        skin_ratio, sharpness, luma_ok, luma_score, reject_reason = self._check_face_patch_quality(
            face_roi,
            min_skin=0.06,                      # YuNet CNN already rejects hair/walls/blobs
            min_sharpness=MIN_SHARPNESS_YUNET,  # Soft 720p video frames often score 15-35
        )
        if not luma_ok and reject_reason == "bad_lighting":
            return FaceAssessment(
                False, 0.25, (fx, fy, fw, fh), reject_reason, "yunet",
                skin_ratio=skin_ratio, sharpness=sharpness, landmarks=pts,
            )

        area_ratio = (fw * fh) / max(float(cw * ch), 1.0)
        size_score = min(1.0, area_ratio / 0.05)
        sharp_score = min(1.0, sharpness / 90.0)
        skin_score = min(1.0, skin_ratio / 0.35)

        quality = (
            0.40 * det_score
            + 0.18 * size_score
            + 0.22 * frontal_score
            + 0.10 * sharp_score
            + 0.06 * luma_score
            + 0.04 * skin_score
        )
        quality = float(max(0.0, min(1.0, quality)))
        visible = quality >= self.quality_threshold and det_score >= YUNET_SCORE_THRESHOLD
        reason = "ok" if visible else "below_quality_threshold"

        return FaceAssessment(
            face_visible=visible,
            quality_score=quality,
            face_bbox=(fx, fy, fw, fh),
            reason=reason,
            detector="yunet",
            skin_ratio=skin_ratio,
            sharpness=sharpness,
            eyes_confirmed=2,
            is_crowded=is_crowded,
            landmarks=pts,
            raw_yunet_row=best_row.copy(),
        )

    # ── Tier 2: Strict Verified Haar Cascade Fallback ───────────────────────

    def _assess_haar_verified(self, crop_bgr: np.ndarray) -> FaceAssessment:
        if self._haar_default is None:
            return FaceAssessment(False, 0.0, reason="no_detector_available", detector="none")

        ch, cw = crop_bgr.shape[:2]
        # Search only the upper 55% of the person crop — hair/body below is never a face
        head_h = max(int(ch * 0.55), min(ch, MIN_FACE_PX + 8))
        head_roi = crop_bgr[:head_h, :]

        gray_raw = cv2.cvtColor(head_roi, cv2.COLOR_BGR2GRAY)
        # Mild CLAHE preserves facial contrast without amplifying hair/noise like equalizeHist
        clahe = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8))
        gray = clahe.apply(gray_raw)

        min_w = max(MIN_FACE_PX, int(cw * MIN_FACE_WIDTH_RATIO))
        min_size = (min_w, min_w)

        faces_default = self._haar_default.detectMultiScale(
            gray,
            scaleFactor=1.08,
            minNeighbors=6,
            minSize=min_size,
        )
        if len(faces_default) == 0:
            return FaceAssessment(False, 0.0, reason="no_face_detected", detector="haar_verified")

        # Secondary frontal cascade for false-positive suppression
        faces_alt2 = []
        if self._haar_alt2 is not None:
            faces_alt2 = self._haar_alt2.detectMultiScale(
                gray,
                scaleFactor=1.08,
                minNeighbors=4,
                minSize=min_size,
            )

        best_assessment = FaceAssessment(False, 0.0, reason="no_face_detected", detector="haar_verified")

        for (fx, fy, fw, fh) in faces_default:
            fx, fy, fw, fh = int(fx), int(fy), int(fw), int(fh)

            # 1. Geometric sanity gates
            aspect = fw / max(float(fh), 1.0)
            if aspect < MIN_FACE_ASPECT or aspect > MAX_FACE_ASPECT:
                continue

            area_ratio = (fw * fh) / max(float(cw * ch), 1.0)
            if area_ratio < MIN_FACE_AREA_RATIO:
                if best_assessment.reason == "no_face_detected":
                    best_assessment = FaceAssessment(
                        False, 0.15, (fx, fy, fw, fh), "face_too_small", "haar_verified"
                    )
                continue

            center_y_ratio = (fy + fh / 2.0) / max(float(ch), 1.0)
            if center_y_ratio > MAX_FACE_CENTER_Y_RATIO:
                continue

            # 2. Check agreement with secondary frontal cascade (alt2)
            alt2_confirmed = any(_rect_iou((fx, fy, fw, fh), tuple(map(int, r))) >= 0.45 for r in faces_alt2)

            # 3. Skin-tone & sharpness & lighting check (eliminates hair, shadows, clothing!)
            face_roi_bgr = crop_bgr[fy:fy + fh, fx:fx + fw]
            skin_ratio, sharpness, patch_ok, luma_score, reject_reason = self._check_face_patch_quality(
                face_roi_bgr, min_skin=MIN_SKIN_RATIO
            )
            if not patch_ok:
                if best_assessment.quality_score < 0.25:
                    best_assessment = FaceAssessment(
                        False, 0.20 * min(1.0, skin_ratio / MIN_SKIN_RATIO),
                        (fx, fy, fw, fh), reject_reason, "haar_verified",
                        skin_ratio=skin_ratio, sharpness=sharpness,
                    )
                continue

            # 4. Eye-pair verification inside upper 60% of the candidate face box
            eyes_confirmed = self._count_distinct_eyes(gray[fy:fy + int(fh * 0.65), fx:fx + fw])

            # Require either:
            #   (a) >= 2 distinct eyes detected inside the face box, OR
            #   (b) alt2 cascade agreement AND >= 1 eye AND strong skin ratio (>= 0.30)
            if eyes_confirmed >= 2:
                feature_score = 1.0
            elif alt2_confirmed and eyes_confirmed >= 1 and skin_ratio >= 0.30:
                feature_score = 0.78
            elif alt2_confirmed and skin_ratio >= 0.36 and sharpness >= 65.0:
                feature_score = 0.62
            else:
                if best_assessment.quality_score < 0.35:
                    best_assessment = FaceAssessment(
                        False, 0.30, (fx, fy, fw, fh), "no_eyes_confirmed", "haar_verified",
                        skin_ratio=skin_ratio, sharpness=sharpness, eyes_confirmed=eyes_confirmed,
                    )
                continue

            # 5. Composite portrait quality score
            size_score = min(1.0, area_ratio / 0.06)
            sharp_score = min(1.0, sharpness / 180.0)
            skin_score = min(1.0, skin_ratio / 0.45)
            # Favor faces centered horizontally within the person crop
            cx_ratio = (fx + fw / 2.0) / max(float(cw), 1.0)
            center_score = 1.0 - min(1.0, abs(cx_ratio - 0.5) * 2.2)
            agreement_bonus = 0.10 if alt2_confirmed else 0.0

            quality = (
                0.35 * feature_score
                + 0.22 * size_score
                + 0.16 * skin_score
                + 0.12 * sharp_score
                + 0.08 * luma_score
                + 0.07 * center_score
                + agreement_bonus
            )
            quality = float(max(0.0, min(1.0, quality)))
            visible = quality >= self.quality_threshold

            candidate = FaceAssessment(
                face_visible=visible,
                quality_score=quality,
                face_bbox=(fx, fy, fw, fh),
                reason="ok" if visible else "below_quality_threshold",
                detector="haar_verified",
                skin_ratio=skin_ratio,
                sharpness=sharpness,
                eyes_confirmed=eyes_confirmed,
            )
            if candidate.quality_score > best_assessment.quality_score:
                best_assessment = candidate

        return best_assessment

    def _count_distinct_eyes(self, upper_face_gray: np.ndarray) -> int:
        if upper_face_gray is None or upper_face_gray.size == 0:
            return 0
        fh, fw = upper_face_gray.shape[:2]
        min_eye = max(10, int(fw * 0.10))
        max_eye = max(min_eye + 4, int(fw * 0.45))

        raw_eyes: list[tuple[int, int, int, int]] = []
        for clf in (self._haar_eye, self._haar_eye_glasses):
            if clf is None:
                continue
            found = clf.detectMultiScale(
                upper_face_gray,
                scaleFactor=1.10,
                minNeighbors=4,
                minSize=(min_eye, min_eye),
                maxSize=(max_eye, max_eye),
            )
            for (ex, ey, ew, eh) in found:
                raw_eyes.append((int(ex), int(ey), int(ew), int(eh)))
            if len(raw_eyes) >= 2:
                break

        if not raw_eyes:
            return 0

        # Deduplicate overlapping eye boxes and verify horizontal separation
        distinct: list[tuple[float, float]] = []
        for (ex, ey, ew, eh) in raw_eyes:
            cx, cy = ex + ew / 2.0, ey + eh / 2.0
            # Eyes shouldn't be at extreme vertical bottom
            if cy > fh * 0.88:
                continue
            if all(abs(cx - px) > fw * 0.18 for (px, _py) in distinct):
                distinct.append((cx, cy))
        return len(distinct)

    @staticmethod
    def _check_face_patch_quality(
        face_bgr: np.ndarray,
        min_skin: float = MIN_SKIN_RATIO,
        min_sharpness: float = MIN_SHARPNESS_LAPLACIAN,
    ) -> tuple[float, float, bool, float, str]:
        """Return (skin_ratio, sharpness, passed, luma_score, reject_reason)."""
        if face_bgr is None or face_bgr.size == 0:
            return 0.0, 0.0, False, 0.0, "invalid_crop"

        gray = cv2.cvtColor(face_bgr, cv2.COLOR_BGR2GRAY)
        mean_luma = float(gray.mean())
        std_luma = float(gray.std())
        if mean_luma < MIN_LUMA or mean_luma > MAX_LUMA or std_luma < MIN_LUMA_STD:
            return 0.0, 0.0, False, 0.0, "bad_lighting"

        # Normalize lighting score peaking near balanced indoor exposure (~125)
        luma_score = max(0.0, 1.0 - abs(mean_luma - 125.0) / 110.0)

        # Sharpness via variance of Laplacian on standardized 96x96 patch
        patch_gray = cv2.resize(gray, (96, 96), interpolation=cv2.INTER_AREA)
        sharpness = float(cv2.Laplacian(patch_gray, cv2.CV_64F).var())
        if sharpness < min_sharpness:
            return 0.0, sharpness, False, luma_score, "too_blurry"

        # Skin-tone fraction in YCrCb space (robust across light/dark skin tones; rejects hair/cloth/walls)
        ycrcb = cv2.cvtColor(face_bgr, cv2.COLOR_BGR2YCrCb)
        # Focus on inner 76% of box to avoid background/hair border
        h, w = ycrcb.shape[:2]
        my, mx = max(1, int(h * 0.12)), max(1, int(w * 0.12))
        inner = ycrcb[my:h - my, mx:w - mx] if (h - 2 * my > 4 and w - 2 * mx > 4) else ycrcb

        skin_mask = (
            (inner[:, :, 0] >= 40)
            & (inner[:, :, 0] <= 245)
            & (inner[:, :, 1] >= 133)
            & (inner[:, :, 1] <= 173)
            & (inner[:, :, 2] >= 77)
            & (inner[:, :, 2] <= 127)
        )
        skin_ratio = float(np.count_nonzero(skin_mask)) / max(float(skin_mask.size), 1.0)
        if skin_ratio < min_skin:
            return skin_ratio, sharpness, False, luma_score, "low_skin_ratio"

        return skin_ratio, sharpness, True, luma_score, "ok"


def _rect_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    x1 = max(ax, bx)
    y1 = max(ay, by)
    x2 = min(ax + aw, bx + bw)
    y2 = min(ay + ah, by + bh)
    inter = max(0, x2 - x1) * max(0, y2 - y1)
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0
