"""Liveness / presentation-attack checks.

Active: the app shows the user a random sequence (look straight, turn one way,
turn the other) and uploads one frame per step. We verify the head actually
moved as instructed and that every frame is the same person as the selfie. This
defeats a printed photo or a still image on a screen.

Passive (optional): a single-image anti-spoof CNN, used when its ONNX file is
present. See README for how to add it.
"""
from __future__ import annotations

import secrets
import threading

import cv2
import numpy as np

from ..config import get_settings
from . import face as facelib
from .checks import FAIL, PASS, REVIEW, check

STEPS = ("center", "left", "right")
MOVES = ("up", "down", "left", "right")
THREE_STEP = "three_step"


def is_three_step(challenge: list[str] | None) -> bool:
    return bool(challenge) and "portrait" in challenge


def new_challenge(mode: str = "turns") -> list[str]:
    if mode == THREE_STEP:
        # still selfie, ONE move the server picks, then the step-back portrait
        return ["still", MOVES[secrets.randbelow(len(MOVES))], "portrait"]
    steps = list(STEPS)
    for i in range(len(steps) - 1, 0, -1):  # Fisher-Yates with a CSPRNG
        j = secrets.randbelow(i + 1)
        steps[i], steps[j] = steps[j], steps[i]
    return steps


def active(frames: list[np.ndarray], challenge: list[str], selfie_embedding: np.ndarray | None) -> dict:
    s = get_settings()
    if len(frames) != len(challenge):
        return check("liveness", FAIL, "liveness_frames_missing", expected=len(challenge), received=len(frames))
    yaws: dict[str, float] = {}
    sims: list[float] = []
    for step, img in zip(challenge, frames):
        faces = facelib.detect(img)
        if not faces:
            return check("liveness", FAIL, "liveness_no_face", step=step)
        yaws[step] = faces[0].yaw
        if selfie_embedding is not None:
            sims.append(facelib.similarity(facelib.embed(img, faces[0]), selfie_embedding))
    detail = {"yaw": {k: round(v, 3) for k, v in yaws.items()}, "min_similarity": round(min(sims), 3) if sims else None}

    # Front cameras may or may not mirror the image, so we do not trust the sign
    # itself - only that "left" and "right" are clear turns in opposite directions.
    left, right, center = yaws["left"], yaws["right"], yaws["center"]
    turned = abs(left) >= s.liveness_yaw_turn and abs(right) >= s.liveness_yaw_turn and left * right < 0
    if not turned or abs(center) > s.liveness_yaw_center:
        return check("liveness", FAIL, "liveness_challenge_failed", **detail)
    # Turned faces match less strongly than frontal ones, hence the lower bar.
    if sims and min(sims) < s.face_review_threshold:
        return check("liveness", FAIL, "liveness_face_mismatch", **detail)
    return check("liveness", PASS, **detail)


# The first selfie's quality issues the page asks to fix at once, the most useful first
# (the same measures as the selfie_quality check; a turned head is still_not_frontal).
SELFIE_RETAKE = ("face_too_dark", "face_overexposed", "face_blurry", "face_too_small", "head_tilted",
                 "head_up_or_down", "head_turned", "face_unclear")


def _best(img: np.ndarray | None):  # noqa: ANN202
    faces = facelib.detect(img) if img is not None else []
    return faces[0] if faces else None


def move_seen(move: str, still: facelib.Face, moved: facelib.Face,
              still_img: np.ndarray | None = None, moved_img: np.ndarray | None = None) -> tuple[bool, dict]:
    """Did the head make `move` between the still selfie and this frame? Up and
    down by the nose's place between eyes and mouth; left and right by a clear
    turn either way (front cameras may mirror, so the side itself is not trusted).

    Measured with the face-mesh model the hosted page tracks with, when the
    images are given and it runs (measure "mesh"); the detector's five points
    are the fallback (measure "points"): they hardly register a nod."""
    from . import mesh
    s = get_settings()
    a = mesh.pose(still_img, still) if still_img is not None else None
    b = mesh.pose(moved_img, moved) if moved_img is not None and a is not None else None
    if a is not None and b is not None:
        d_pitch, d_yaw = b["pitch"] - a["pitch"], b["yaw"] - a["yaw"]
        need_pitch, need_yaw, how = s.liveness_mesh_pitch_move, s.liveness_mesh_yaw_turn, "mesh"
    else:
        d_pitch, d_yaw = moved.pitch - still.pitch, moved.yaw - still.yaw
        need_pitch, need_yaw, how = s.liveness_pitch_move, s.liveness_yaw_turn, "points"
    detail = {"move": move, "pitch_change": round(d_pitch, 3), "yaw_change": round(d_yaw, 3), "measure": how}
    if move == "up":
        return d_pitch <= -need_pitch, detail
    if move == "down":
        return d_pitch >= need_pitch, detail
    return abs(d_yaw) >= need_yaw, detail


def portrait_problem(still: facelib.Face, far: facelib.Face, img: np.ndarray | None = None) -> str | None:
    """Why a step-back photo will not do as a face-and-shoulders portrait (the
    photo GET.image turns into a profile picture): framed like a passport photo,
    taken at eye level, straight on, in even light. The page guides the person to
    all of this live; this is the same check on what actually arrived."""
    s = get_settings()
    x, y, w, h = far.box
    if w < 80 or h / far.img_h < s.portrait_min_height:
        return "portrait_face_too_small"
    if far.width_ratio > still.width_ratio * s.portrait_max_scale or h / far.img_h > s.portrait_max_height:
        return "portrait_too_close"
    if abs((x + w / 2) / far.img_w - 0.5) > 0.2:
        return "portrait_not_centred"
    if (y + h) / far.img_h > 0.7:
        return "portrait_no_room_below"  # no space for the shoulders under the face
    if abs(far.yaw) > 0.2:
        return "portrait_not_frontal"
    if abs(facelib.roll_deg(far)) > s.portrait_max_roll:
        return "portrait_head_tilted"
    # a phone held low looks up the nose: chin up compared with the straight-on selfie
    if abs(far.pitch - still.pitch) > s.portrait_max_pitch_change or not 0.25 <= far.pitch <= 0.8:
        return "portrait_not_eye_level"
    if img is not None:
        light = facelib.lighting(img, far)
        if light["face"] < 60:
            return "portrait_too_dark"
        if light["background"] > 170 and light["background"] - light["face"] > 70:
            return "portrait_backlit"
        if light["side_ratio"] > 0.35:
            return "portrait_uneven_light"
    return None


def precheck(kind: str, img: np.ndarray, selfie: np.ndarray | None, challenge: list[str]) -> dict | None:
    """Right after an upload: is this move / portrait frame usable, so the page
    can ask for a retake at once? The decision itself is made on submit."""
    if not is_three_step(challenge) or kind not in ("selfie", "liveness_move", "portrait"):
        return None
    face = _best(img)
    if face is None:
        return {"ok": False, "hint": "liveness_no_face"}
    if kind == "selfie":
        if abs(face.yaw) > get_settings().liveness_still_yaw:
            return {"ok": False, "hint": "still_not_frontal"}
        issues = facelib.quality(img, face)["issues"]
        hint = next((f"selfie_{i}" for i in SELFIE_RETAKE if i in issues), None)
        return {"ok": hint is None, "hint": hint}
    still = _best(selfie) if selfie is not None else None
    if still is None:
        return None  # the selfie's own upload already said so
    if kind == "liveness_move":
        ok, _ = move_seen(challenge[1], still, face, selfie, img)
        return {"ok": ok, "hint": None if ok else "move_not_seen"}
    problem = portrait_problem(still, face, img)
    return {"ok": problem is None, "hint": problem}


def three_step(selfie: np.ndarray | None, selfie_embedding: np.ndarray | None, moved: np.ndarray | None,
               portrait: np.ndarray | None, challenge: list[str]) -> list[dict]:
    """The "liveness" check (still selfie + the one move asked for + the step
    back, all the same person) and the "portrait" check (usable as a profile
    picture). A photo of a photo cannot make the move asked for, nor step back."""
    s = get_settings()
    move = challenge[1]
    if moved is None or portrait is None:
        return [check("liveness", FAIL, "liveness_frames_missing", mode=THREE_STEP,
                      missing=[k for k, v in (("liveness_move", moved), ("portrait", portrait)) if v is None])]
    still, f_move, f_far = _best(selfie), _best(moved), _best(portrait)
    if still is None or f_move is None or f_far is None:
        step = "selfie" if still is None else "liveness_move" if f_move is None else "portrait"
        return [check("liveness", FAIL, "liveness_no_face", mode=THREE_STEP, step=step)]
    sims = {}
    if selfie_embedding is not None:
        sims = {"move": facelib.similarity(facelib.embed(moved, f_move), selfie_embedding),
                "portrait": facelib.similarity(facelib.embed(portrait, f_far), selfie_embedding)}
    seen, detail = move_seen(move, still, f_move, selfie, moved)
    scale = f_far.width_ratio / (still.width_ratio or 1.0)
    detail.update(mode=THREE_STEP, still_yaw=round(still.yaw, 3), portrait_scale=round(scale, 3),
                  min_similarity=round(min(sims.values()), 3) if sims else None)
    out = []
    if sims and min(sims.values()) < s.face_review_threshold:
        return [check("liveness", FAIL, "liveness_face_mismatch", **detail)]
    stepped_back = scale <= s.portrait_max_scale
    if abs(still.yaw) > s.liveness_still_yaw:
        out.append(check("liveness", REVIEW, "liveness_challenge_failed", step="still", **detail))
    elif not seen or not stepped_back:
        status = FAIL if s.liveness_move_action == "reject" else REVIEW
        out.append(check("liveness", status, "liveness_challenge_failed",
                         step="move" if not seen else "portrait", **detail))
    else:
        out.append(check("liveness", PASS, **detail))
    problem = portrait_problem(still, f_far, portrait)
    px = {"face_width_px": f_far.box[2], "scale": round(scale, 3)}
    # A badly framed portrait does not put the identity in doubt: it is just not
    # offered as a profile picture ("skipped", with why).
    out.append(check("portrait", "skipped", problem, **px) if problem else check("portrait", PASS, **px))
    return out


_net = None
_net_lock = threading.Lock()


def passive_available() -> bool:
    return get_settings().antispoof_model.exists()


def _spoof_margin(img: np.ndarray, face: facelib.Face) -> float:
    """MiniFASNetV2-SE (128x128, RGB, square crop 1.5x the face, edges
    reflected): real logit minus spoof logit. Higher = more likely a live face."""
    global _net
    x, y, w, h = face.box
    side = int(max(w, h) * 1.5)
    cx, cy = x + w / 2, y + h / 2
    x0, y0 = int(cx - side / 2), int(cy - side / 2)
    padded = cv2.copyMakeBorder(img, side, side, side, side, cv2.BORDER_REFLECT_101)
    crop = padded[y0 + side:y0 + 2 * side, x0 + side:x0 + 2 * side]
    rgb = cv2.cvtColor(cv2.resize(crop, (128, 128), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)
    blob = rgb.transpose(2, 0, 1)[None].astype(np.float32) / 255.0
    with _net_lock:
        if _net is None:
            _net = cv2.dnn.readNetFromONNX(str(get_settings().antispoof_model))
        _net.setInput(blob)
        logits = _net.forward()[0]
    return float(logits[0] - logits[1])


def passive(frames: list[tuple[np.ndarray, facelib.Face]]) -> dict | None:
    """Single-image anti-spoofing on the selfie (and the straight-on liveness
    frame): catches photos of screens and prints. The lowest margin counts. A
    second opinion only: a low score sends the case to a person (or rejects,
    with EKYC_PASSIVE_LIVENESS_ACTION=reject)."""
    s = get_settings()
    if not passive_available() or not frames:
        return None
    usable = [(img, f) for img, f in frames if min(f.box[2], f.box[3]) >= 64]  # the model needs >= 64 px faces
    if not usable:
        return check("passive_liveness", "skipped", "face_too_small_for_liveness")
    margins = [_spoof_margin(img, f) for img, f in usable]
    worst = min(margins)
    detail = {"margin": round(worst, 2), "threshold": s.passive_liveness_threshold, "frames": len(margins)}
    if worst >= s.passive_liveness_threshold:
        return check("passive_liveness", PASS, **detail)
    status = FAIL if s.passive_liveness_action == "reject" else REVIEW
    return check("passive_liveness", status, "possible_spoof", **detail)
