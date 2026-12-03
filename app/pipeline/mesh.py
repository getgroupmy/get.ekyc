"""Head pose from MediaPipe's face-mesh model (478 points), the same model the
hosted page tracks the face with, so the server measures a head move the way
the page saw it. YuNet's five points barely register a nod: real "down" moves
the page accepted read as 0.01-0.03 on them.

app/assets/face_landmarks.onnx is face_landmarks_detector.tflite from the
MediaPipe Face Landmarker bundle (Apache-2.0), converted with tf2onnx. Run on a
square crop 1.5x the detected face, turned so the eyes are level.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

import cv2
import numpy as np

log = logging.getLogger(__name__)

MODEL = Path(__file__).resolve().parent.parent / "assets" / "face_landmarks.onnx"
_session = None
_failed = False
_lock = threading.Lock()

# mesh points: eye outer corners, nose tip, mouth corners (as in the hosted page)
R_EYE, L_EYE, NOSE, R_MOUTH, L_MOUTH = 33, 263, 1, 61, 291


def available() -> bool:
    return MODEL.exists() and not _failed


def _run(crop_rgb: np.ndarray) -> np.ndarray | None:
    global _session, _failed
    if _failed:
        return None
    with _lock:
        try:
            if _session is None:
                import onnxruntime as ort
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 1
                _session = ort.InferenceSession(str(MODEL), sess_options=opts, providers=["CPUExecutionProvider"])
            name = _session.get_inputs()[0].name
            out = _session.run(None, {name: crop_rgb[None].astype(np.float32) / 255.0})
        except Exception:  # noqa: BLE001 - no mesh: the caller falls back to the detector's own points
            log.exception("face mesh model could not be run; head moves fall back to the detector's points")
            _failed = True
            return None
    return np.asarray(out[0]).reshape(-1, 3)[:, :2]


def pose(img: np.ndarray, face) -> dict | None:  # noqa: ANN001
    """{"yaw", "pitch"} on the page's scale: yaw = nose offset from the eye
    midpoint over the distance between the eye outer corners; pitch = where the
    nose tip sits between the eye line (0) and the mouth line (1)."""
    if not available():
        return None
    r = face.raw
    x, y, w, h = [float(v) for v in r[:4]]
    side = max(w, h) * 1.5
    cx, cy = x + w / 2, y + h / 2
    angle = float(np.degrees(np.arctan2(r[7] - r[5], r[6] - r[4])))  # eye line against level
    m = cv2.getRotationMatrix2D((cx, cy), angle, 256.0 / side)
    m[0, 2] += 128 - cx
    m[1, 2] += 128 - cy
    crop = cv2.warpAffine(img, m, (256, 256), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    pts = _run(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB))
    if pts is None or len(pts) < 300:
        return None
    eye = (pts[R_EYE] + pts[L_EYE]) / 2
    mouth = (pts[R_MOUTH] + pts[L_MOUTH]) / 2
    axis = mouth - eye
    eye_dist = float(np.hypot(*(pts[L_EYE] - pts[R_EYE]))) or 1.0
    return {"yaw": float((pts[NOSE][0] - eye[0]) / eye_dist),
            "pitch": float(np.dot(pts[NOSE] - eye, axis) / (float(np.dot(axis, axis)) or 1.0))}
