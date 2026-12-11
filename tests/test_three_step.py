"""Three-step liveness: a still selfie, one random move, a step-back portrait;
and the selfie-only check (no document) against the enrolled face."""
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from tests import synth
from tests.conftest import ADMIN
from tests.test_api import BASE


def _face(yaw=0.0, pitch=0.55, w=300, cx=0.5, top=0.2, img=(1000, 1000), roll=0.0):
    """A YuNet row with landmarks giving this yaw, pitch and roll (degrees)."""
    iw, ih = img
    x, y = cx * iw - w / 2, top * ih
    eye_y, mouth_y, ex1, ex2 = y + 0.35 * w, y + 0.85 * w, x + 0.3 * w, x + 0.7 * w
    nose = ((ex1 + ex2) / 2 + yaw * (ex2 - ex1), eye_y + pitch * (mouth_y - eye_y))
    lift = np.tan(np.radians(roll)) * (ex2 - ex1)
    raw = np.array([x, y, w, w * 1.2, ex1, eye_y, ex2, eye_y + lift, *nose, ex1 + 10, mouth_y, ex2 - 10, mouth_y, 0.99], np.float32)
    from app.pipeline.face import Face
    return Face(raw, iw, ih)


def test_pose_from_landmarks_and_3d_geometry():
    f = _face(yaw=0.25, pitch=0.5)
    assert f.yaw == pytest.approx(0.25, abs=1e-3) and f.pitch == pytest.approx(0.5, abs=1e-3)
    # a simple 3-D head (eyes, nose tip sticking out, mouth), chin up / down by 15 degrees
    def pitch_at(deg):
        t = np.radians(deg)
        pts = {"e1": (-32, 0, 0), "e2": (32, 0, 0), "n": (0, 35, 25), "m1": (-22, 65, 5), "m2": (22, 65, 5)}
        p = {k: (x + 500, y * np.cos(t) - z * np.sin(t) + 400) for k, (x, y, z) in pts.items()}
        raw = np.array([400, 300, 200, 240, *p["e1"], *p["e2"], *p["n"], *p["m1"], *p["m2"], 0.99], np.float32)
        from app.pipeline.face import Face
        return Face(raw, 1000, 1000).pitch
    assert pitch_at(15) < pitch_at(0) - 0.07 and pitch_at(-15) > pitch_at(0) + 0.07  # chin up lowers it


@pytest.mark.parametrize("move,moved,seen", [
    ("up", dict(pitch=0.45), True), ("up", dict(pitch=0.62), False), ("up", dict(pitch=0.53), False),
    ("down", dict(pitch=0.65), True), ("down", dict(pitch=0.45), False),
    ("left", dict(yaw=0.25), True), ("left", dict(yaw=-0.25), True),  # mirrored cameras: either side
    ("right", dict(yaw=0.05), False), ("right", dict(pitch=0.4), False),
])
def test_move_seen(move, moved, seen):
    from app.pipeline import liveness
    assert liveness.move_seen(move, _face(), _face(**moved))[0] is seen


@pytest.mark.parametrize("far,problem", [
    (dict(w=180, top=0.15), None),
    (dict(w=280, top=0.15), "portrait_too_close"),
    (dict(w=60, top=0.15), "portrait_face_too_small"),
    (dict(w=180, top=0.15, cx=0.8), "portrait_not_centred"),
    (dict(w=180, top=0.6), "portrait_no_room_below"),
    (dict(w=180, top=0.15, yaw=0.3), "portrait_not_frontal"),
    (dict(w=150, top=0.15), "portrait_face_too_small"),        # arm's length: the head is too small
    (dict(w=180, top=0.15, roll=18), "portrait_head_tilted"),
    (dict(w=180, top=0.15, pitch=0.38), "portrait_not_eye_level"),  # phone held low: chin up
    (dict(w=180, top=0.15, pitch=0.70), "portrait_not_eye_level"),
])
def test_portrait_framing(far, problem):
    from app.pipeline import liveness
    assert liveness.portrait_problem(_face(), _face(**far)) == problem


def test_the_challenge_is_one_random_move():
    from app.pipeline import liveness
    seen = {tuple(liveness.new_challenge("three_step")) for _ in range(200)}
    assert {c[1] for c in seen} == set(liveness.MOVES) and all(c[0] == "still" and c[2] == "portrait" for c in seen)
    assert liveness.is_three_step(["still", "up", "portrait"]) and not liveness.is_three_step(liveness.new_challenge())


def _far(img: np.ndarray) -> bytes:
    """The same person, a step back: the selfie at 70%, in the upper middle of the
    frame (passport framing, not an arm's-length shot with a tiny face)."""
    h, w = img.shape[:2]
    canvas = np.full((h, w, 3), (200, 205, 210), np.uint8)
    sh, sw = int(h * 0.7), int(w * 0.7)
    small = cv2.resize(img, (sw, sh))
    canvas[h // 12:h // 12 + sh, (w - sw) // 2:(w - sw) // 2 + sw] = small
    return synth.jpeg(canvas)


@pytest.fixture(autouse=True)
def _no_leftover_faces(client):
    """Other tests leave the same (astronaut) face and photos on file under other
    users, which rightly read as a duplicate face or a reused image; start each test here without them."""
    from sqlalchemy import update

    from app.db import Media, Verification, session_scope
    with session_scope() as db:
        db.execute(update(Verification).values(face_embedding=None))
        db.execute(update(Media).values(phash=None))  # nor the same test photos, as "reused images"
    yield


@pytest.fixture
def moves_ok(monkeypatch):
    """The synthetic 'move' frame is the still selfie again: say the move was seen."""
    from app.pipeline import liveness
    real = liveness.move_seen
    state = SimpleNamespace(seen=True)
    monkeypatch.setattr(liveness, "move_seen", lambda move, a, b, *imgs: (state.seen, real(move, a, b)[1]))
    return state


def _put(client, key, vid, kind, data):
    r = client.put(f"{BASE}/{vid}/media/{kind}", files={"file": ("x.jpg", data, "image/jpeg")}, headers=key)
    assert r.status_code == 200, r.text
    return r.json()


def test_passport_with_three_step_liveness_is_approved(client, api_key, need_models, moves_ok):
    selfie = synth.selfie()
    v = client.post(BASE, json={"document_type": "passport", "country": "UTO", "liveness_mode": "three_step",
                                "external_ref": "three-1"}, headers=api_key).json()
    assert v["liveness_mode"] == "three_step" and v["liveness_challenge"][0] == "still"
    assert v["required_media"] == ["document_front", "selfie", "liveness_move", "portrait"]
    vid = v["id"]
    try:
        _put(client, api_key, vid, "document_front", synth.passport_image(synth.td3_lines(number="T12345678"), synth.face_bgr()))
        assert _put(client, api_key, vid, "selfie", synth.jpeg(np.full((660, 640, 3), 90, np.uint8)))["check"] == {
            "ok": False, "hint": "liveness_no_face"}  # told at once, before the other steps
        assert _put(client, api_key, vid, "selfie", synth.jpeg(selfie))["check"]["ok"] is True
        assert _put(client, api_key, vid, "liveness_move", synth.jpeg(selfie))["check"] == {"ok": True, "hint": None}
        close = _put(client, api_key, vid, "portrait", synth.jpeg(selfie))
        assert close["check"] == {"ok": False, "hint": "portrait_too_close"}  # told at once
        assert _put(client, api_key, vid, "portrait", _far(selfie))["check"]["ok"] is True
        assert client.post(f"{BASE}/{vid}/submit", headers=api_key).status_code == 202
        out = client.get(f"{BASE}/{vid}", headers=api_key).json()
        c = {x["name"]: x for x in out["result"]["checks"]}
        assert c["liveness"]["status"] == "pass" and c["liveness"]["detail"]["mode"] == "three_step", c["liveness"]
        assert c["portrait"]["status"] == "pass" and c["auto_approval"]["status"] == "pass"
        assert out["status"] == "approved", out["reasons"]
        # the step-back photo is there to use as the profile picture
        r = client.get(f"{BASE}/{vid}/media/portrait", headers=api_key)
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"

        # --- the same person later: a selfie-only check against the enrolled face
        s = client.post(BASE, json={"document_type": "selfie", "external_ref": "three-1"}, headers=api_key).json()
        assert s["required_media"] == ["selfie", "liveness_move", "portrait"] and s["liveness_mode"] == "three_step"
        for kind, data in (("selfie", synth.jpeg(synth.selfie(3))), ("liveness_move", synth.jpeg(selfie)),
                           ("portrait", _far(selfie))):
            _put(client, api_key, s["id"], kind, data)
        assert client.put(f"{BASE}/{s['id']}/media/document_front", files={"file": ("x.jpg", synth.jpeg(selfie), "image/jpeg")},
                          headers=api_key).status_code == 422
        client.post(f"{BASE}/{s['id']}/submit", headers=api_key)
        so = client.get(f"{BASE}/{s['id']}", headers=api_key).json()
        sc = {x["name"]: x for x in so["result"]["checks"]}
        assert sc["face_match"]["status"] == "pass" and sc["face_match"]["detail"]["id_photo"] == "enrolled"
        assert so["status"] == "approved" and sc["auto_approval"]["detail"]["confirmed_by"] == "enrolled_face"
        assert so["result"]["extracted"] == {"document_type": "selfie", "document_category": "selfie", "enrolled": True,
                                           "enrolled_from": "id"}
        # a selfie check never becomes the enrolled face itself
        from app import service
        from app.db import session_scope
        with session_scope() as db:
            from app.db import ApiClient, Verification
            cid = db.get(Verification, vid).client_id
            assert service.enrolled_verification(db, cid, "three-1", test=False).id == vid
        client.delete(f"{BASE}/{s['id']}", headers=api_key)
    finally:
        client.delete(f"{BASE}/{vid}", headers=api_key)


def test_move_not_made_goes_to_a_person_and_other_face_is_rejected(client, api_key, need_models, moves_ok):
    selfie = synth.selfie()
    moves_ok.seen = False
    s = client.post(BASE, json={"document_type": "selfie", "external_ref": "nobody-yet", "enrol": True}, headers=api_key).json()
    _put(client, api_key, s["id"], "selfie", synth.jpeg(selfie))
    assert _put(client, api_key, s["id"], "liveness_move", synth.jpeg(selfie))["check"] == {"ok": False, "hint": "move_not_seen"}
    _put(client, api_key, s["id"], "portrait", _far(selfie))
    client.post(f"{BASE}/{s['id']}/submit", headers=api_key)
    out = client.get(f"{BASE}/{s['id']}", headers=api_key).json()
    c = {x["name"]: x for x in out["result"]["checks"]}
    assert out["status"] == "review" and "liveness_challenge_failed" in out["reasons"]
    assert c["face_match"]["code"] == "no_enrolled_face" and c["liveness"]["detail"]["step"] == "move"
    client.delete(f"{BASE}/{s['id']}", headers=api_key)

    # no face in the step-back photo: rejected
    moves_ok.seen = True
    s = client.post(BASE, json={"document_type": "selfie", "external_ref": "nobody-yet", "enrol": True}, headers=api_key).json()
    _put(client, api_key, s["id"], "selfie", synth.jpeg(selfie))
    _put(client, api_key, s["id"], "liveness_move", synth.jpeg(selfie))
    blank = _put(client, api_key, s["id"], "portrait", synth.jpeg(np.full((660, 640, 3), 128, np.uint8)))
    assert blank["check"] == {"ok": False, "hint": "liveness_no_face"}
    client.post(f"{BASE}/{s['id']}/submit", headers=api_key)
    out = client.get(f"{BASE}/{s['id']}", headers=api_key).json()
    assert out["status"] == "rejected" and out["reasons"] == ["liveness_no_face"]
    client.delete(f"{BASE}/{s['id']}", headers=api_key)


def test_no_face_on_record_means_ekyc_unless_the_app_enrols_a_selfie(client, api_key, need_models, moves_ok):
    selfie = synth.selfie()
    # nobody to match with: a full ID + selfie check instead, by default
    up = client.post(BASE, json={"document_type": "selfie", "external_ref": "new-person"}, headers=api_key)
    assert up.status_code == 201
    u = up.json()
    assert u["checks"] == "id_selfie" and u["upgraded"] == {"from": "selfie_only", "reason": "no_face_on_record"}
    assert u["required_media"] == ["document_front", "selfie", "liveness_move", "portrait"]
    client.delete(f"{BASE}/{u['id']}", headers=api_key)
    anon = client.post(BASE, json={"checks": "selfie_only"}, headers=api_key).json()  # no external_ref: no record either
    assert anon["checks"] == "id_selfie" and anon["upgraded"]["reason"] == "no_face_on_record"
    client.delete(f"{BASE}/{anon['id']}", headers=api_key)
    assert client.post(BASE, json={"checks": "selfie_only", "enrol": True}, headers=api_key).status_code == 422  # whose?
    assert client.post(BASE, json={"checks": "id_only", "enrol": True, "external_ref": "x"}, headers=api_key).status_code == 422

    # the app asks for the selfie alone: it becomes the record
    s = client.post(BASE, json={"checks": "selfie_only", "external_ref": "new-person", "enrol": True}, headers=api_key).json()
    assert s["checks"] == "selfie_only" and s["enrol"] is True and "upgraded" not in s
    for kind, data in (("selfie", synth.jpeg(selfie)), ("liveness_move", synth.jpeg(selfie)), ("portrait", _far(selfie))):
        _put(client, api_key, s["id"], kind, data)
    client.post(f"{BASE}/{s['id']}/submit", headers=api_key)
    out = client.get(f"{BASE}/{s['id']}", headers=api_key).json()
    c = {x["name"]: x for x in out["result"]["checks"]}
    assert out["status"] == "approved" and c["auto_approval"]["detail"]["confirmed_by"] == "liveness_only"
    assert out["result"]["extracted"]["enrolment"] is True and out["result"]["extracted"]["enrolled_from"] is None

    # later: a random selfie check is matched with that enrolled selfie
    again = client.post(BASE, json={"checks": "selfie_only", "external_ref": "new-person"}, headers=api_key).json()
    assert again["checks"] == "selfie_only" and "upgraded" not in again and again["enrol"] is False
    for kind, data in (("selfie", synth.jpeg(synth.selfie(3))), ("liveness_move", synth.jpeg(selfie)), ("portrait", _far(selfie))):
        _put(client, api_key, again["id"], kind, data)
    client.post(f"{BASE}/{again['id']}/submit", headers=api_key)
    ao = client.get(f"{BASE}/{again['id']}", headers=api_key).json()
    ac = {x["name"]: x for x in ao["result"]["checks"]}
    assert ac["face_match"]["status"] == "pass" and ao["status"] == "approved"
    assert ac["auto_approval"]["detail"]["confirmed_by"] == "enrolled_face" and ao["result"]["extracted"]["enrolled_from"] == "selfie"
    # ...and reauth knows them now
    r = client.post(f"{BASE}/reauth", data={"external_ref": "new-person"},
                    files={"selfie": ("s.jpg", synth.jpeg(selfie), "image/jpeg")}, headers=api_key)
    assert r.status_code == 200 and r.json()["match"] is True

    # the app turns ID on: ID + face again, and the new selfie is checked against the record
    idv = client.post(BASE, json={"document_type": "passport", "liveness_mode": "three_step", "external_ref": "new-person"},
                      headers=api_key).json()
    _put(client, api_key, idv["id"], "document_front", synth.passport_image(synth.td3_lines(number="T58585858"), synth.face_bgr()))
    for kind, data in (("selfie", synth.jpeg(selfie)), ("liveness_move", synth.jpeg(selfie)), ("portrait", _far(selfie))):
        _put(client, api_key, idv["id"], kind, data)
    client.post(f"{BASE}/{idv['id']}/submit", headers=api_key)
    io_ = client.get(f"{BASE}/{idv['id']}", headers=api_key).json()
    ic = {x["name"]: x for x in io_["result"]["checks"]}
    assert ic["record_match"]["status"] == "pass" and ic["record_match"]["detail"]["record_from"] == "selfie"
    assert io_["status"] == "approved", io_["reasons"]
    for vid in (s["id"], again["id"], idv["id"]):
        client.delete(f"{BASE}/{vid}", headers=api_key)


def test_id_check_with_another_face_than_the_record_goes_to_a_person(client, api_key, need_models, moves_ok):
    selfie = synth.selfie()
    s = client.post(BASE, json={"checks": "selfie_only", "external_ref": "swap-1", "enrol": True}, headers=api_key).json()
    for kind, data in (("selfie", synth.jpeg(selfie)), ("liveness_move", synth.jpeg(selfie)), ("portrait", _far(selfie))):
        _put(client, api_key, s["id"], kind, data)
    client.post(f"{BASE}/{s['id']}/submit", headers=api_key)
    assert client.get(f"{BASE}/{s['id']}", headers=api_key).json()["status"] == "approved"
    # someone else's face on record (as if the account changed hands)
    from app.db import Verification, session_scope
    with session_scope() as db:
        rnd = np.random.default_rng(7).standard_normal(128).astype(np.float32)
        db.get(Verification, s["id"]).face_embedding = (rnd / np.linalg.norm(rnd)).tobytes()
    idv = client.post(BASE, json={"document_type": "passport", "external_ref": "swap-1", "require_liveness": False},
                      headers=api_key).json()
    _put(client, api_key, idv["id"], "document_front", synth.passport_image(synth.td3_lines(number="T59595959"), synth.face_bgr()))
    _put(client, api_key, idv["id"], "selfie", synth.jpeg(selfie))
    client.post(f"{BASE}/{idv['id']}/submit", headers=api_key)
    out = client.get(f"{BASE}/{idv['id']}", headers=api_key).json()
    c = {x["name"]: x for x in out["result"]["checks"]}
    assert c["record_match"]["code"] == "record_face_mismatch"
    assert out["status"] == "review" and "record_face_mismatch" in out["reasons"]
    for vid in (s["id"], idv["id"]):
        client.delete(f"{BASE}/{vid}", headers=api_key)


def test_portrait_too_big_for_passport_framing():
    from app.pipeline import liveness
    # far enough back from the selfie, but the head still fills the photo
    assert liveness.portrait_problem(_face(w=900, img=(1000, 1000)), _face(w=540, top=0.05)) == "portrait_too_close"


@pytest.mark.parametrize("paint,problem", [
    (dict(face=150, bg=150), None),
    (dict(face=40, bg=60), "portrait_too_dark"),
    (dict(face=90, bg=230), "portrait_backlit"),           # a bright window behind the person
    (dict(face=150, bg=150, shadow=60), "portrait_uneven_light"),  # half the face in shadow
])
def test_portrait_lighting(paint, problem):
    from app.pipeline import liveness
    far = _face(w=180, top=0.15)
    img = np.full((1000, 1000, 3), paint["bg"], np.uint8)
    x, y, w, h = far.box
    img[y:y + h, x:x + w] = paint["face"]
    if "shadow" in paint:
        img[y:y + h, x + w // 2:x + w] = paint["shadow"]
    assert liveness.portrait_problem(_face(), far, img) == problem


def test_hosted_page_runs_selfie_only(client, api_key, need_models, moves_ok):
    selfie = synth.selfie()
    v = client.post(BASE, json={"document_type": "selfie", "external_ref": "hosted-selfie", "enrol": True, "test": True},
                    headers=api_key).json()
    t = v["hosted_url"].rsplit("/", 1)[-1]
    info = client.get(f"/v1/hosted/{t}").json()
    assert info["selfie_only"] and info["liveness_mode"] == "three_step" and info["needs_selfie"] is True
    client.post(f"/v1/hosted/{t}/consent", json={"accepted": True})
    put = lambda kind, data: client.put(f"/v1/hosted/{t}/media/{kind}", files={"file": ("x.jpg", data, "image/jpeg")}).json()  # noqa: E731
    put("selfie", synth.jpeg(selfie))
    put("liveness_move", synth.jpeg(selfie))
    assert put("portrait", synth.jpeg(selfie))["check"]["hint"] == "portrait_too_close"
    assert put("portrait", _far(selfie))["check"]["ok"] is True
    assert client.post(f"/v1/hosted/{t}/submit").status_code == 202
    assert client.get(f"/v1/hosted/{t}/status").json()["state"] == "approved"
    client.delete(f"/admin/api/verifications/{v['id']}", headers=ADMIN)


def test_a_still_photo_a_little_off_centre_does_not_fail_liveness(monkeypatch):
    """The still photo had to be within 0.13 of straight-on, right where the
    page's own limit sits. The move is measured against the still photo anyway,
    so only a clearly turned one is sent to a person. (This was not what failed
    the real runs: that was the nod, see the face-mesh test.)"""
    from app.pipeline import liveness, mesh
    monkeypatch.setattr(mesh, "pose", lambda im, f: None)  # made-up faces: the five points decide
    faces = iter([_face(yaw=0.18), _face(yaw=0.18, pitch=0.44), _face(yaw=0.18, w=180, top=0.15)])
    monkeypatch.setattr(liveness, "_best", lambda img: next(faces))
    img = np.zeros((10, 10, 3), np.uint8)
    out = {c["name"]: c for c in liveness.three_step(img, None, img, img, ["still", "up", "portrait"])}
    assert out["liveness"]["status"] == "pass", out["liveness"]
    faces = iter([_face(yaw=0.32), _face(yaw=0.32, pitch=0.44), _face(yaw=0.2, w=180, top=0.15)])
    out = {c["name"]: c for c in liveness.three_step(img, None, img, img, ["still", "up", "portrait"])}
    assert out["liveness"]["status"] == "review" and out["liveness"]["detail"]["step"] == "still"


def test_head_moves_are_measured_with_the_face_mesh(need_models, monkeypatch):
    """Real "down" nods the page accepted read as 0.007 and 0.032 on the
    detector's five points (0.07 needed). The server now measures with the same
    face-mesh model as the page; the five points are only the fallback."""
    from app.pipeline import face as facelib
    from app.pipeline import liveness, mesh
    img = synth.selfie()
    face = facelib.detect(img)[0]
    p = mesh.pose(img, face)
    assert p is not None and abs(p["yaw"]) < 0.1 and 0.5 < p["pitch"] < 1.0   # runs, and lands on the face
    flipped = cv2.flip(img, 1)
    q = mesh.pose(flipped, facelib.detect(flipped)[0])
    assert abs(q["pitch"] - p["pitch"]) < 0.05                                 # a mirrored camera reads the same nod

    poses = iter([{"yaw": 0.0, "pitch": 0.77}, {"yaw": 0.01, "pitch": 0.88}])   # an 8 degree nod on the mesh's scale
    monkeypatch.setattr(mesh, "pose", lambda im, f: next(poses))
    seen, detail = liveness.move_seen("down", _face(), _face(pitch=0.56), img, img)   # the five points say 0.01
    assert seen and detail["measure"] == "mesh" and detail["pitch_change"] == pytest.approx(0.11, abs=0.001)
    poses = iter([{"yaw": 0.0, "pitch": 0.77}, {"yaw": 0.0, "pitch": 0.79}])
    assert liveness.move_seen("down", _face(), _face(), img, img)[0] is False        # no nod: still not seen
    poses = iter([{"yaw": 0.0, "pitch": 0.77}, {"yaw": -0.2, "pitch": 0.77}])
    assert liveness.move_seen("left", _face(), _face(), img, img)[0] is True
    monkeypatch.setattr(mesh, "pose", lambda im, f: None)                              # no mesh: the old measure
    seen, detail = liveness.move_seen("down", _face(), _face(pitch=0.65), img, img)
    assert seen and detail["measure"] == "points"


def _q(issues, face="pass", live="pass"):
    from app.pipeline.checks import check
    st = {"pass": "pass", "review": "review"}
    return [check("selfie_quality", "review", "selfie_quality_low", issues=issues),
            check("face_match", st[face], None if face == "pass" else "face_match_uncertain"),
            check("liveness", st[live], None if live == "pass" else "liveness_move_not_seen")]


@pytest.mark.parametrize("issues,face,live,softened", [
    (["face_blurry"], "pass", "pass", True),
    (["face_too_dark", "head_up_or_down"], "pass", "pass", True),
    (["face_blurry"], "review", "pass", False),   # the match was uncertain: a person looks
    (["face_blurry"], "pass", "review", False),   # liveness not passed
    (["face_too_small"], "pass", "pass", False),  # too small stays
])
def test_a_soft_selfie_issue_is_a_warning_once_face_and_liveness_pass(issues, face, live, softened):
    from app.pipeline.checks import overall
    from app.pipeline.runner import _soften_selfie_quality
    checks = _q(issues, face, live)
    _soften_selfie_quality(checks)
    q = checks[0]
    assert (q["status"] == "pass") is softened
    if softened:
        assert q["code"] is None and q["detail"]["warning"] == "selfie_quality_low" and q["detail"]["issues"] == issues
        assert overall(checks, True)[0] == "approved"
    else:
        assert q["code"] == "selfie_quality_low"


def test_the_page_asks_again_for_a_dark_or_blurry_first_selfie(need_models):
    from app.pipeline import liveness
    challenge = ["still", "up", "portrait"]
    good = synth.selfie()
    assert liveness.precheck("selfie", good, None, challenge) == {"ok": True, "hint": None}
    dark = (good.astype(np.float32) * 0.18).astype(np.uint8)
    r = liveness.precheck("selfie", dark, None, challenge)
    assert r["ok"] is False and r["hint"] == "selfie_face_too_dark", r
    small = cv2.resize(good, None, fx=0.1, fy=0.1)
    blurry = cv2.resize(small, (good.shape[1], good.shape[0]))
    r = liveness.precheck("selfie", blurry, None, challenge)
    assert r == {"ok": False, "hint": "selfie_face_blurry"}, r
    html = open("app/static/hosted.html").read()
    for key in liveness.SELFIE_RETAKE:
        assert html.count(f"selfie_{key}:") == 2, key  # English and Malay


def test_test_and_real_faces_on_record_are_kept_apart(client, api_key, need_models, moves_ok):
    selfie = synth.selfie()

    def enrol(test):
        s = client.post(BASE, json={"checks": "selfie_only", "external_ref": "apart-1", "enrol": True, "test": test},
                        headers=api_key).json()
        for kind, data in (("selfie", synth.jpeg(selfie)), ("liveness_move", synth.jpeg(selfie)), ("portrait", _far(selfie))):
            _put(client, api_key, s["id"], kind, data)
        client.post(f"{BASE}/{s['id']}/submit", headers=api_key)
        assert client.get(f"{BASE}/{s['id']}", headers=api_key).json()["status"] == "approved"
        return s["id"]

    t = enrol(True)  # a face on record from a TEST check only
    real = client.post(BASE, json={"checks": "selfie_only", "external_ref": "apart-1"}, headers=api_key).json()
    assert real["upgraded"]["reason"] == "no_face_on_record"  # a real check does not use the test face
    test = client.post(BASE, json={"checks": "selfie_only", "external_ref": "apart-1", "test": True}, headers=api_key).json()
    assert "upgraded" not in test and test["checks"] == "selfie_only"
    sel = ("s.jpg", synth.jpeg(selfie), "image/jpeg")
    assert client.post(f"{BASE}/reauth", data={"external_ref": "apart-1"}, files={"selfie": sel}, headers=api_key).status_code == 404
    assert client.post(f"{BASE}/reauth", data={"external_ref": "apart-1", "test": "true"}, files={"selfie": sel},
                       headers=api_key).json()["match"] is True
    for vid in (t, real["id"], test["id"]):
        client.delete(f"{BASE}/{vid}", headers=api_key)
