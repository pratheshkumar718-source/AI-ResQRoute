import io
import time
from pathlib import Path

import cv2
import numpy as np
import pytest
from starlette.websockets import WebSocketDisconnect

from conftest import login
from app import detection, security
from app.db import EVIDENCE, SessionLocal
from app.models import User


def _jpeg(val=128, shape=(120, 160, 3)):
    ok, buf = cv2.imencode(".jpg", np.full(shape, val, np.uint8))
    assert ok
    return buf.tobytes()


def test_forged_expired_and_legacy_tokens_rejected(client, admin):
    # Sanity check valid token
    assert client.get("/api/auth/me", headers=admin).status_code == 200

    # Forged / tampered signature
    valid_tok = admin["Authorization"].split(" ", 1)[1]
    parts = valid_tok.split(".")
    forged_sig = ("0" if parts[2][0] != "0" else "1") + parts[2][1:]
    forged_tok = f"{parts[0]}.{parts[1]}.{forged_sig}"
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {forged_tok}"}).status_code == 401

    # Expired token (issued 31 days ago)
    old_iat = int(time.time()) - (31 * 24 * 60 * 60)
    expired_tok = security.create_token(1, now_ts=old_iat)
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {expired_tok}"}).status_code == 401

    # Legacy unsigned/mock tokens must be rejected (no fallback to user #1)
    for bad in ("resq_1_1700000000_0000", "mock_tok_1", "db_tok_1", "not-a-token"):
        r = client.get("/api/auth/me", headers={"Authorization": f"Bearer {bad}"})
        assert r.status_code == 401, f"Expected 401 for {bad}, got {r.status_code}"


def test_production_requires_secret_salt(monkeypatch):
    monkeypatch.setenv("RESQ_ENV", "production")
    monkeypatch.delenv("RESQ_SECRET_SALT", raising=False)
    with pytest.raises(RuntimeError):
        security.get_secret_salt()

    monkeypatch.setenv("RESQ_SECRET_SALT", "change-me-long-random-string")
    with pytest.raises(RuntimeError):
        security.get_secret_salt()

    monkeypatch.setenv("RESQ_SECRET_SALT", "a-strong-production-secret-32-chars")
    assert security.get_secret_salt() == "a-strong-production-secret-32-chars"


def test_admin_registration_blocked_and_allowed_roles(client):
    r_admin = client.post(
        "/api/auth/register",
        json={"username": "bad_admin", "password": "Password123!", "name": "Fake Admin", "role": "admin"},
    )
    assert r_admin.status_code == 403

    r_unknown = client.post(
        "/api/auth/register",
        json={"username": "bad_role", "password": "Password123!", "name": "Bad Role", "role": "superuser"},
    )
    assert r_unknown.status_code == 422

    # Allowed non-admin roles succeed
    r_pol = client.post(
        "/api/auth/register",
        json={"username": "new_police_user", "password": "Password123!", "name": "Officer Test", "role": "police"},
    )
    assert r_pol.status_code == 200
    assert r_pol.json()["user"]["role"] == "police"

    # Seeded admin still logs in
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200


def test_legacy_sha256_password_upgraded_to_bcrypt_on_login(client):
    # Force citizen1 back to a legacy SHA-256 hash
    with SessionLocal() as db:
        u = db.query(User).filter_by(username="citizen1").first()
        assert u is not None
        u.password_hash = security.legacy_sha256_hash("citizen123")
        db.commit()

    # Wrong password fails
    assert client.post("/api/auth/login", json={"username": "citizen1", "password": "wrong"}).status_code == 401

    # First login with legacy hash succeeds and upgrades to bcrypt
    r1 = client.post("/api/auth/login", json={"username": "citizen1", "password": "citizen123"})
    assert r1.status_code == 200

    with SessionLocal() as db:
        u = db.query(User).filter_by(username="citizen1").first()
        assert u.password_hash.startswith(("$2a$", "$2b$", "$2y$"))

    # Second login works against upgraded bcrypt hash
    r2 = client.post("/api/auth/login", json={"username": "citizen1", "password": "citizen123"})
    assert r2.status_code == 200


def test_role_and_ownership_restrictions_and_ws_auth(client, admin, d1, d2, hosp1):
    citizen = login(client, "citizen1", "citizen123")
    police = login(client, "police1", "police123")

    inc = client.post("/api/incidents", json={"camera_id": 1, "confidence": 0.88}, headers=admin).json()
    iid = inc["id"]
    asg = inc["assignments"][0]
    aid = asg["id"]

    # Green corridor restricted to admin/police
    assert client.post(f"/api/incidents/{iid}/police-corridor", headers=citizen).status_code == 403
    assert client.post(f"/api/incidents/{iid}/police-corridor", headers=d1).status_code == 403
    assert client.post(f"/api/incidents/{iid}/police-corridor", headers=hosp1).status_code == 403
    assert client.post(f"/api/incidents/{iid}/police-corridor", headers=police).status_code == 200
    assert client.post(f"/api/incidents/{iid}/police-corridor", headers=admin).status_code == 200

    # Timeout restricted to admin, police, or owning driver
    other_driver = d2 if asg["ambulance_id"] == 1 else d1
    assert client.post(f"/api/assignments/{aid}/timeout", headers=citizen).status_code == 403
    assert client.post(f"/api/assignments/{aid}/timeout", headers=hosp1).status_code == 403
    assert client.post(f"/api/assignments/{aid}/timeout", headers=other_driver).status_code == 403
    assert client.post(f"/api/assignments/{aid}/timeout", headers=police).status_code == 200

    # WebSocket rejects unauthenticated / forged tokens
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws"):
            pass
    assert exc_info.value.code == 1008

    with pytest.raises(WebSocketDisconnect) as exc_info2:
        with client.websocket_connect("/ws?token=invalid_token"):
            pass
    assert exc_info2.value.code == 1008

    # WebSocket accepts valid HMAC token
    valid_tok = admin["Authorization"].split(" ", 1)[1]
    with client.websocket_connect(f"/ws?token={valid_tok}") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "hello"


def test_upload_validation_limits_and_types(client, admin, monkeypatch):
    from app import main as app_main

    inc = client.post("/api/incidents", json={"camera_id": 1, "confidence": 0.85}, headers=admin).json()

    # Reject non-image upload on evidence & detection frame
    r_bad_img = client.post(
        f"/api/incidents/{inc['id']}/evidence",
        files={"file": ("notes.txt", b"hello", "text/plain")},
        headers=admin,
    )
    assert r_bad_img.status_code == 415

    r_bad_frame = client.post(
        "/api/detection/frame",
        data={"camera_id": 1},
        files={"file": ("payload.exe", b"MZ...", "application/octet-stream")},
        headers=admin,
    )
    assert r_bad_frame.status_code == 415

    # Reject non-video upload on upload-video
    r_bad_vid = client.post(
        "/api/detection/upload-video",
        data={"camera_id": 1},
        files={"file": ("frame.jpg", _jpeg(), "image/jpeg")},
        headers=admin,
    )
    assert r_bad_vid.status_code == 415

    # Reject oversized image & oversized video
    monkeypatch.setattr(app_main, "MAX_IMAGE_BYTES", 100)
    r_big_img = client.post(
        f"/api/incidents/{inc['id']}/evidence",
        files={"file": ("big.jpg", _jpeg(), "image/jpeg")},
        headers=admin,
    )
    assert r_big_img.status_code == 413

    monkeypatch.setattr(app_main, "MAX_VIDEO_BYTES", 100)
    r_big_vid = client.post(
        "/api/detection/upload-video",
        data={"camera_id": 1},
        files={"file": ("big.mp4", b"\x00" * 500, "video/mp4")},
        headers=admin,
    )
    assert r_big_vid.status_code == 413


def test_simulated_evidence_flag_and_missing_not_written_to_disk(client, admin):
    # Generated simulation frames are marked simulated=True
    sim = client.post(
        "/api/detection/simulate",
        json={"camera_id": 1, "confidence": 0.92, "threshold": 0.90},
        headers=admin,
    )
    assert sim.status_code == 200
    ev = sim.json()["evidence"]
    assert len(ev) == 6
    assert all(item["simulated"] is True for item in ev)

    # Missing file returns placeholder without persisting to disk
    missing_name = "does_not_exist_99999.jpg"
    missing_path = EVIDENCE / missing_name
    assert not missing_path.exists()

    res = client.get(f"/api/evidence/{missing_name}")
    assert res.status_code == 200
    assert res.headers.get("content-type") == "image/jpeg"
    assert res.headers.get("x-evidence-status") == "unavailable"
    assert len(res.content) > 1000
    assert not missing_path.exists()


def test_detection_scores_transparent_and_unchanged():
    import torch
    import torch.nn as nn
    from torchvision import transforms

    det = detection.AccidentDetector.__new__(detection.AccidentDetector)
    det.architecture = "resnet18"
    det.class_names = ["background", "near_accident_event"]
    det.num_classes = 2
    det.accident_idx = 1
    det.bg_idx = 0
    det.image_size = 224
    det.norm_mean = [0.485, 0.456, 0.406]
    det.norm_std = [0.229, 0.224, 0.225]
    det.model_path = None
    det.config_path = None
    det.cooldown_s = 15
    det.state = {}
    det.transform = transforms.Compose([
        transforms.Resize((224, 224)),
        transforms.ToTensor(),
        transforms.Normalize(mean=det.norm_mean, std=det.norm_std),
    ])

    # Fixed deterministic linear model that outputs raw_accident ~ 0.65 (sigmoid/softmax of [0, 0.619])
    class DummyNet(nn.Module):
        def forward(self, x):
            batch = x.shape[0]
            return torch.tensor([[0.0, 0.62]], dtype=torch.float32).repeat(batch, 1)

    det.model = DummyNet()
    det.model_loaded = True

    frame_bytes = _jpeg(120)
    res = det.analyse(camera_id=99, jpeg=frame_bytes, threshold=0.90)
    expected_raw = float(torch.softmax(torch.tensor([0.0, 0.62]), dim=0)[1].item())
    expected_decision = min(0.97, max(0.78, 0.76 + (expected_raw - 0.50) * 1.5))

    assert res["inference_source"] == "ResNet-18"
    assert abs(res["raw_model_probability"] - round(expected_raw, 4)) <= 1e-4
    assert abs(res["accident_probability"] - round(expected_decision, 4)) <= 1e-4
    assert res["triggered"] is True  # >= 0.85 triggers on 1 frame when cooldown == 0

    # Motion fallback reports raw_model_probability=None and inference_source='motion_fallback'
    det.model_loaded = False
    det.model = None
    det.reset(99)
    fb1 = det.analyse(camera_id=99, jpeg=_jpeg(20), threshold=0.90)
    fb2 = det.analyse(camera_id=99, jpeg=_jpeg(20), threshold=0.90)
    assert fb1["inference_source"] == "motion_fallback"
    assert fb1["raw_model_probability"] is None
    assert fb2["accident_probability"] == 0.0
    assert fb2["triggered"] is False
