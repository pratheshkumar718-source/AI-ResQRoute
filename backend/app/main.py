import asyncio, json, logging, os, time, uuid
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Optional
from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Form, WebSocket, WebSocketDisconnect, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, FileResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session
from . import core, routing, detection, gemini
import cv2
from .core import *
from .db import get_db, EVIDENCE, SessionLocal
from .models import *
from .security import (
    ALLOWED_REGISTRATION_ROLES,
    create_token,
    get_secret_salt,
    hash_password,
    parse_token,
    verify_password,
)
from .seed import seed

if not logging.getLogger().handlers:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
logger = logging.getLogger("resqroute.api")

MAX_VIDEO_UPLOAD_MB = max(1, int(os.getenv("MAX_VIDEO_UPLOAD_MB", "100")))
MAX_IMAGE_UPLOAD_MB = max(1, int(os.getenv("MAX_IMAGE_UPLOAD_MB", "8")))
MAX_VIDEO_BYTES = MAX_VIDEO_UPLOAD_MB * 1024 * 1024
MAX_IMAGE_BYTES = MAX_IMAGE_UPLOAD_MB * 1024 * 1024
ALLOWED_VIDEO_EXTS = {".mp4", ".mov", ".webm", ".avi", ".mkv"}
ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


async def read_validated_upload(
    upload: UploadFile,
    *,
    allowed_exts: set[str],
    allowed_mime_prefix: str,
    max_bytes: int,
    kind_label: str,
) -> tuple[bytes, str]:
    filename = upload.filename or ""
    ext = Path(filename).suffix.lower()
    content_type = (upload.content_type or "").split(";")[0].strip().lower()

    if ext not in allowed_exts:
        raise HTTPException(
            415,
            f"Unsupported {kind_label} file extension '{ext or 'none'}'. Allowed: {', '.join(sorted(allowed_exts))}",
        )
    if content_type and not (
        content_type.startswith(allowed_mime_prefix) or content_type == "application/octet-stream"
    ):
        raise HTTPException(415, f"Unsupported {kind_label} content type '{content_type}'")

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                413,
                f"{kind_label.capitalize()} file exceeds {max_bytes // (1024 * 1024)} MB limit",
            )
        chunks.append(chunk)

    data = b"".join(chunks)
    if not data:
        raise HTTPException(422, f"Empty {kind_label} file received")
    return data, ext


@asynccontextmanager
async def lifespan(app):
    get_secret_salt()
    core.LOOP = asyncio.get_running_loop()
    seed()
    yield


frontend_env = os.environ.get("FRONTEND_URL", os.environ.get("ALLOWED_ORIGINS", "*"))
if frontend_env and frontend_env != "*":
    cors_origins = [o.strip() for o in frontend_env.split(",") if o.strip()]
    for local_origin in ["http://localhost:5173", "http://127.0.0.1:5173"]:
        if local_origin not in cors_origins:
            cors_origins.append(local_origin)
else:
    cors_origins = ["*"]

app = FastAPI(title="ResQRoute AI — Emergency Response API", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.api_route("/evidence/{filename}", methods=["GET", "HEAD"])
@app.api_route("/api/evidence/{filename}", methods=["GET", "HEAD"])
async def get_evidence_file(filename: str):
    clean_fn = Path(filename).name
    p = EVIDENCE / clean_fn
    if not p.is_file():
        img_bytes = detection.create_unavailable_evidence_image(clean_fn)
        return Response(content=img_bytes, media_type="image/jpeg", headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "no-store",
            "X-Evidence-Status": "unavailable",
        })
    return FileResponse(
        p,
        media_type="image/jpeg",
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=3600"
        }
    )




def user_dep(authorization: Optional[str] = Header(None), db: Session = Depends(get_db)) -> User:
    if not authorization:
        raise HTTPException(401, "Not authenticated")
    tok = authorization.strip()
    if tok.lower().startswith("bearer "):
        tok = tok[7:].strip()
    if not tok:
        raise HTTPException(401, "Not authenticated")
    uid = parse_token(tok)
    if not uid:
        raise HTTPException(401, "Invalid or expired authentication token")
    u = db.get(User, uid)
    if not u:
        raise HTTPException(401, "Not authenticated")
    return u


def need(*roles):
    def dep(u: User = Depends(user_dep)):
        if u.role != "admin" and u.role not in roles:
            raise HTTPException(403, f"Role '{u.role}' is not allowed to do this")
        return u
    return dep


def get_or_404(db, model, id_):
    o = db.get(model, id_)
    if not o:
        raise HTTPException(404, f"{model.__name__} {id_} not found")
    return o


def own_check(u: User, a: Assignment):
    if u.role == "driver" and u.ambulance_id != a.ambulance_id:
        raise HTTPException(403, "This assignment belongs to another ambulance")


# ---------------- auth ----------------
class Login(BaseModel):
    username: str
    password: str


class Register(BaseModel):
    username: str
    password: str
    name: str
    role: str = "citizen"
    email: Optional[str] = None
    phone: Optional[str] = None
    ambulance_id: Optional[int] = None
    hospital_id: Optional[int] = None
    details: Optional[dict] = None


def ser_user(u):
    det = {}
    if getattr(u, "details", None):
        try:
            det = json.loads(u.details) if isinstance(u.details, str) else u.details
        except Exception as exc:
            logger.debug("Invalid user details JSON for user_id=%s: %s", getattr(u, "id", None), exc)
            det = {}
    return {
        "id": u.id,
        "username": u.username,
        "name": u.name,
        "role": u.role,
        "ambulance_id": u.ambulance_id,
        "hospital_id": u.hospital_id,
        "email": getattr(u, "email", None),
        "phone": getattr(u, "phone", None),
        "details": det,
    }


@app.post("/api/auth/login")
def login(b: Login, db: Session = Depends(get_db)):
    clean_user = b.username.strip().lower()
    try:
        u = db.query(User).filter_by(username=clean_user).first()
    except Exception as exc:
        logger.warning("Database query retry on login for %s: %s", clean_user, exc)
        db.rollback()
        try:
            u = db.query(User).filter_by(username=clean_user).first()
        except Exception as inner_exc:
            logger.exception("Database failure on login: %s", inner_exc)
            raise HTTPException(503, "Database connection is temporarily busy. Please retry.")

    if not u:
        raise HTTPException(401, "Invalid username or password")

    valid_pw, needs_upgrade = verify_password(b.password, u.password_hash)
    if not valid_pw:
        raise HTTPException(401, "Invalid username or password")

    if needs_upgrade:
        try:
            u.password_hash = hash_password(b.password)
            db.commit()
            logger.info("Upgraded legacy SHA-256 password hash to bcrypt for user '%s'", u.username)
        except Exception as exc:
            logger.warning("Failed to upgrade password hash for '%s': %s", u.username, exc)
            db.rollback()

    tok = create_token(u.id)
    try:
        audit(db, u.username, "login", "user", u.id)
        db.commit()
    except Exception as exc:
        logger.warning("Audit log failure on login for '%s': %s", u.username, exc)
        db.rollback()
    return {"token": tok, "user": ser_user(u)}


@app.post("/api/auth/register")
def register(b: Register, db: Session = Depends(get_db)):
    clean_user = b.username.strip().lower()
    clean_role = (b.role or "citizen").strip().lower()
    if clean_role == "admin":
        raise HTTPException(403, "Admin accounts cannot be self-registered")
    if clean_role not in ALLOWED_REGISTRATION_ROLES:
        raise HTTPException(422, f"Invalid role '{b.role}'. Allowed roles: {', '.join(sorted(ALLOWED_REGISTRATION_ROLES))}")
    if not clean_user or not b.password:
        raise HTTPException(400, "Username and password are required")
    try:
        existing = db.query(User).filter_by(username=clean_user).first()
    except Exception as exc:
        logger.warning("Database query retry on register for %s: %s", clean_user, exc)
        db.rollback()
        existing = db.query(User).filter_by(username=clean_user).first()

    if existing:
        raise HTTPException(400, "Username is already registered. Please choose another username.")

    amb_id = b.ambulance_id
    if clean_role == "driver" and not amb_id:
        first_amb = db.query(Ambulance).filter_by(status="available").first() or db.query(Ambulance).first()
        amb_id = first_amb.id if first_amb else 1

    hosp_id = b.hospital_id
    if clean_role == "hospital" and not hosp_id:
        first_hosp = db.query(Hospital).first()
        hosp_id = first_hosp.id if first_hosp else 1

    det_str = json.dumps(b.details) if b.details else "{}"
    clean_email = b.email.strip().lower() if b.email else None
    clean_phone = b.phone.strip() if b.phone else None

    u = User(
        username=clean_user,
        password_hash=hash_password(b.password),
        name=b.name.strip() or clean_user,
        role=clean_role,
        ambulance_id=amb_id,
        hospital_id=hosp_id,
        email=clean_email,
        phone=clean_phone,
        details=det_str,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    tok = create_token(u.id)
    try:
        audit(db, u.username, "register", "user", u.id)
        db.commit()
    except Exception as exc:
        logger.warning("Audit log failure on register for '%s': %s", u.username, exc)
        db.rollback()
    return {"token": tok, "user": ser_user(u)}



@app.get("/api/auth/me")
def me(u: User = Depends(user_dep)):
    return ser_user(u)


@app.get("/api/health")
def health():
    return {"status": "ok", "external_services_required": False, "simulation": True}


# ---------------- data ----------------
@app.get("/api/bootstrap")
def bootstrap(db: Session = Depends(get_db), u: User = Depends(user_dep)):
    return {"incidents": [ser_inc(i) for i in db.query(Incident).order_by(Incident.id.desc())],
            "ambulances": [ser_amb(a) for a in db.query(Ambulance).order_by(Ambulance.id)],
            "hospitals": [ser_hosp(x) for x in db.query(Hospital).order_by(Hospital.id)],
            "cameras": [{"id": c.id, "name": c.name, "location_name": c.location_name, "lat": c.lat, "lng": c.lng, "status": c.status} for c in db.query(Camera)]}


@app.get("/api/network")
def network():
    return routing.network()


@app.get("/api/route")
def get_route(
    from_lat: Optional[float] = None,
    from_lng: Optional[float] = None,
    to_lat: Optional[float] = None,
    to_lng: Optional[float] = None,
    lat1: Optional[float] = None,
    lng1: Optional[float] = None,
    lat2: Optional[float] = None,
    lng2: Optional[float] = None
):
    f_lat = from_lat if from_lat is not None else lat1
    f_lng = from_lng if from_lng is not None else lng1
    t_lat = to_lat if to_lat is not None else lat2
    t_lng = to_lng if to_lng is not None else lng2
    if f_lat is None or f_lng is None or t_lat is None or t_lng is None:
        raise HTTPException(422, "from_lat, from_lng, to_lat, to_lng coordinates are required")
    try:
        return routing.route((f_lat, f_lng), (t_lat, t_lng))
    except ValueError as e:
        raise HTTPException(422, str(e))


# ---------------- incidents ----------------
class IncidentIn(BaseModel):
    camera_id: Optional[int] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    confidence: Optional[float] = None
    source: str = "heuristic"
    notes: str = ""


@app.post("/api/incidents")
def create_incident(b: IncidentIn, db: Session = Depends(get_db), u: User = Depends(need())):
    cam = db.get(Camera, b.camera_id) if b.camera_id else None
    lat = b.lat if b.lat is not None else (cam.lat if cam else None)
    lng = b.lng if b.lng is not None else (cam.lng if cam else None)
    if lat is None or lng is None:
        raise HTTPException(422, "camera_id or lat/lng is required")
    inc = Incident(camera_id=cam.id if cam else None, lat=lat, lng=lng, location_name=cam.location_name if cam else "Manual location",
                   source=b.source, confidence=b.confidence, notes=b.notes, status="dispatching", required_ambulances=1,
                   police_notified=True, green_corridor=False)
    db.add(inc); db.flush()
    src_label = "PyTorch AI Model (resqroute_accident_model.pt)" if b.source in ("ai_model", "ml_model") else b.source
    conf_str = f"{round((b.confidence or 0.85) * 100)}%" if b.confidence is not None else "n/a"
    audit(db, u.username, "accident_detected", "incident", inc.id, f"source={src_label} confidence={conf_str}")
    track(db, inc.id, None, "detected", f"AI Surveillance ({src_label}) detected collision with {conf_str} confidence — automated nearest ambulance allocation initiated")
    track(db, inc.id, None, "police_alerted", f"Traffic Police alerted with collision spot ({inc.location_name} at {lat:.4f}, {lng:.4f}) and camera evidence frames. Green Corridor priority route requested.")
    db.commit()
    # AUTOMATIC AMBULANCE ALLOCATION
    asg = dispatch(db, inc, "ResQRoute AI Surveillance")

    # AUTOMATIC NEAREST HOSPITAL ALLOCATION BASED ON SEAT AVAILABILITY (DIJKSTRA ALGORITHM)
    recs, _ = recommend_hospitals(db, inc)
    elig = [r for r in recs if r["eligible"]]
    hosp_name = "Emergency Medical Centre"
    hosp_beds = 0
    if elig:
        top_h = elig[0]
        inc.recommended_hospital_id = inc.selected_hospital_id = top_h["hospital"]["id"]
        hosp_name = top_h["hospital"]["name"]
        hosp_beds = top_h["hospital"]["available_beds"]
        if asg:
            asg.hospital_id = top_h["hospital"]["id"]
            asg.hospital_route = json.dumps(top_h["route"])
        track(db, inc.id, asg.id if asg else None, "hospital_assigned",
              f"Nearest hospital assigned via Dijkstra shortest path: {hosp_name} ({hosp_beds} beds free, {top_h['hospital']['icu_beds']} ICU, Dijkstra ETA {top_h['eta_min']} min)")

    db.commit()
    db.refresh(inc)
    unit_str = asg.ambulance.code if asg and asg.ambulance else "nearest unit"
    emit({"type": "incident_created", "incident_id": inc.id, "level": "error",
          "message": f"🚨 ACCIDENT DETECTED by AI Model at {inc.location_name}! Confidence: {conf_str} (>= 90% Threshold). Nearest ambulance ({unit_str}) dispatched & Nearest hospital assigned via Dijkstra route: {hosp_name} ({hosp_beds} beds free)."})
    emit({"type": "police_alert", "incident_id": inc.id, "level": "warning",
          "message": f"🚔 TRAFFIC POLICE ALERT: Collision at {inc.location_name}! Evidence frames ready. Clear Green Corridor for {unit_str}."})
    return ser_inc(inc)


@app.get("/api/incidents")
def list_incidents(db: Session = Depends(get_db), u: User = Depends(user_dep)):
    if u.role == "citizen":
        # Citizens only see their own reported incidents
        return [ser_inc(i) for i in db.query(Incident).filter(
            (Incident.reported_by_user_id == u.id) | (Incident.notes.contains(f"Citizen: {u.username}"))
        ).order_by(Incident.id.desc())]
    return [ser_inc(i) for i in db.query(Incident).order_by(Incident.id.desc())]


@app.get("/api/incidents/{iid}")
def one_incident(iid: int, db: Session = Depends(get_db), u: User = Depends(user_dep)):
    inc = get_or_404(db, Incident, iid)
    if u.role == "citizen" and inc.reported_by_user_id and inc.reported_by_user_id != u.id:
        raise HTTPException(403, "Access denied. You can only view your own incident reports.")
    return ser_inc(inc)


@app.get("/api/citizen/my-reports")
def citizen_my_reports(db: Session = Depends(get_db), u: User = Depends(user_dep)):
    """Returns all incident reports submitted by the authenticated citizen."""
    incidents = db.query(Incident).filter(
        (Incident.reported_by_user_id == u.id) | (Incident.notes.contains(f"Citizen: {u.username}"))
    ).order_by(Incident.id.desc()).all()
    return [ser_inc(i) for i in incidents]


@app.post("/api/citizen/report")
async def citizen_report(
    lat: float = Form(...),
    lng: float = Form(...),
    location_name: str = Form("Accident Location"),
    accident_type: str = Form("Vehicle collision"),
    vehicles_involved: Optional[int] = Form(None),
    injured_count: Optional[int] = Form(None),
    description: str = Form(""),
    citizen_relationship: str = Form("Witness"),
    contact_phone: Optional[str] = Form(None),
    reporter_phone: Optional[str] = Form(None),
    video: Optional[UploadFile] = File(None),
    photo: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
    u: User = Depends(user_dep)
):
    """Submits a citizen emergency accident report with GPS coordinates,
    optional video/photo evidence, AI accident detection inference, and optional Gemini analysis.
    """
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        raise HTTPException(422, f"Invalid GPS coordinates: ({lat}, {lng})")

    resolved_phone = (reporter_phone or contact_phone or u.phone or "").strip()
    priority = "critical" if (injured_count and injured_count > 1) or "critical" in accident_type.lower() else "normal"

    inc = Incident(
        camera_id=None,
        lat=round(float(lat), 6),
        lng=round(float(lng), 6),
        location_name=location_name.strip() or "Accident Location",
        status="suspected",  # Awaiting dispatcher verification
        priority=priority,
        source="citizen",
        confidence=None,
        notes=f"[Citizen Report by {u.name} ({resolved_phone or 'N/A'}) · {citizen_relationship}] {description}".strip(),
        reported_by_user_id=u.id,
        reporter_name=u.name or u.username,
        reporter_phone=resolved_phone,
        accident_type=accident_type,
        vehicles_involved=vehicles_involved,
        injured_count=injured_count,
        citizen_relationship=citizen_relationship,
        police_notified=True,
        green_corridor=False
    )
    db.add(inc)
    db.flush()

    evidence_paths: list[Path] = []

    # 1. Handle optional direct photo upload
    if photo and photo.filename:
        photo_bytes, photo_ext = await read_validated_upload(
            photo,
            allowed_exts=ALLOWED_IMAGE_EXTS,
            allowed_mime_prefix="image/",
            max_bytes=MAX_IMAGE_BYTES,
            kind_label="image",
        )
        photo_fn = f"citizen_photo_{inc.id}_{uuid.uuid4().hex[:8]}{photo_ext}"
        photo_path = EVIDENCE / photo_fn
        photo_path.write_bytes(photo_bytes)
        db.add(Evidence(incident_id=inc.id, filename=photo_fn, seq=1, simulated=False))
        evidence_paths.append(photo_path)

    # 2. Handle optional accident video
    ai_result = None

    if video and video.filename:
        video_bytes, v_ext = await read_validated_upload(
            video,
            allowed_exts=ALLOWED_VIDEO_EXTS,
            allowed_mime_prefix="video/",
            max_bytes=MAX_VIDEO_BYTES,
            kind_label="video",
        )
        video_fn = f"citizen_video_{inc.id}_{uuid.uuid4().hex[:8]}{v_ext}"
        video_path = EVIDENCE / video_fn
        video_path.write_bytes(video_bytes)
        inc.video_url = f"/evidence/{video_fn}"

        # Run AI Video Analysis off the event loop using trained ResNet-18 model / motion fallback
        try:
            analysis = await asyncio.to_thread(
                detection.detector.analyse_video,
                video_path,
                24,
                0.8,
            )
            samples = analysis.get("samples", [])
            inc.confidence = analysis.get("confidence")

            # Save top 6 evidence frames extracted from the video
            for idx, s in enumerate(samples[:6]):
                frame_fn = f"citizen_frame_{inc.id}_{idx+1}_{uuid.uuid4().hex[:6]}.jpg"
                frame_path = EVIDENCE / frame_fn
                cv2.imwrite(str(frame_path), s["frame"])
                db.add(Evidence(incident_id=inc.id, filename=frame_fn, seq=len(inc.evidence) + idx + 1, simulated=False))
                evidence_paths.append(frame_path)

            ai_result = {
                "status": "completed",
                "category": analysis.get("category", "Accident event detected"),
                "confidence": analysis.get("confidence"),
                "raw_model_probability": analysis.get("raw_model_probability"),
                "inference_source": analysis.get("inference_source"),
                "frames_analyzed": analysis.get("frames_analyzed", len(samples)),
                "evidence_count": min(6, len(samples)),
                "video_url": inc.video_url
            }
            inc.ai_analysis = json.dumps(ai_result)
        except Exception as ex:
            logger.exception("Citizen video analysis failed for incident %s: %s", inc.id, ex)
            ai_result = {
                "status": "error",
                "category": "Inconclusive / insufficient evidence",
                "confidence": None,
                "raw_model_probability": None,
                "inference_source": "error",
                "error": str(ex),
                "video_url": inc.video_url
            }
            inc.ai_analysis = json.dumps(ai_result)
    else:
        # Report submitted without video
        inc.confidence = None
        ai_result = {
            "status": "manual_report",
            "category": "Inconclusive / insufficient evidence (No video provided)",
            "confidence": None,
            "raw_model_probability": None,
            "inference_source": "none",
            "notes": "Citizen emergency report submitted without video recording. Visual verification required."
        }
        inc.ai_analysis = json.dumps(ai_result)

    # 3. Optional Gemini Visual Incident Analysis
    metadata_dict = {
        "location_name": location_name,
        "accident_type": accident_type,
        "vehicles_involved": vehicles_involved or "Not specified",
        "injured_count": injured_count or "Not specified",
        "citizen_relationship": citizen_relationship,
        "description": description
    }
    try:
        gemini_summary = await asyncio.to_thread(gemini.analyze_incident_evidence, evidence_paths, metadata_dict)
        inc.gemini_analysis = json.dumps(gemini_summary)
    except Exception as exc:
        logger.warning("Gemini analysis unavailable for citizen incident %s: %s", inc.id, exc)
        inc.gemini_analysis = json.dumps({
            "status": "unavailable",
            "ai_generated": True,
            "requires_human_review": True,
            "incident_summary": "Automated incident report logged. Gemini assistant unavailable. Human review required."
        })

    # 4. Audit & Tracking Events
    audit(db, u.username, "citizen_report_submitted", "incident", inc.id, f"{accident_type} at {location_name}")
    track(db, inc.id, None, "citizen_reported", f"Citizen {u.name} submitted an emergency accident report ({accident_type}) at {location_name}. Status: Awaiting Dispatcher Verification.")
    db.commit()
    db.refresh(inc)

    # 5. Broadcast real-time alerts
    emit({
        "type": "incident_created",
        "incident_id": inc.id,
        "reported_by_user_id": inc.reported_by_user_id,
        "level": "warning",
        "message": f"🚨 NEW CITIZEN ACCIDENT REPORT #{inc.id} at {location_name}! Category: {ai_result.get('category')}. Awaiting verification."
    })

    return ser_inc(inc)


class ContactIn(BaseModel):
    name: str
    phone: str
    relationship_type: str = "Family"
    is_primary: bool = False


@app.get("/api/citizen/contacts")
def list_contacts(db: Session = Depends(get_db), u: User = Depends(user_dep)):
    contacts = db.query(EmergencyContact).filter_by(user_id=u.id).order_by(EmergencyContact.is_primary.desc(), EmergencyContact.id.asc()).all()
    return [{
        "id": c.id,
        "user_id": c.user_id,
        "name": c.name,
        "phone": c.phone,
        "relationship_type": c.relationship_type,
        "is_primary": bool(c.is_primary),
        "created_at": iso(c.created_at)
    } for c in contacts]


@app.post("/api/citizen/contacts")
def add_contact(b: ContactIn, db: Session = Depends(get_db), u: User = Depends(user_dep)):
    if b.is_primary:
        db.query(EmergencyContact).filter_by(user_id=u.id).update({"is_primary": False})
    c = EmergencyContact(
        user_id=u.id,
        name=b.name.strip(),
        phone=b.phone.strip(),
        relationship_type=b.relationship_type.strip(),
        is_primary=b.is_primary
    )
    db.add(c)
    db.commit()
    db.refresh(c)
    return {
        "id": c.id,
        "user_id": c.user_id,
        "name": c.name,
        "phone": c.phone,
        "relationship_type": c.relationship_type,
        "is_primary": bool(c.is_primary),
        "created_at": iso(c.created_at)
    }


@app.patch("/api/citizen/contacts/{cid}")
def update_contact(cid: int, b: ContactIn, db: Session = Depends(get_db), u: User = Depends(user_dep)):
    c = get_or_404(db, EmergencyContact, cid)
    if c.user_id != u.id:
        raise HTTPException(403, "Access denied")
    if b.is_primary:
        db.query(EmergencyContact).filter(EmergencyContact.user_id == u.id, EmergencyContact.id != cid).update({"is_primary": False})
    c.name = b.name.strip()
    c.phone = b.phone.strip()
    c.relationship_type = b.relationship_type.strip()
    c.is_primary = b.is_primary
    db.commit()
    return {
        "id": c.id,
        "user_id": c.user_id,
        "name": c.name,
        "phone": c.phone,
        "relationship_type": c.relationship_type,
        "is_primary": bool(c.is_primary),
        "created_at": iso(c.created_at)
    }


@app.delete("/api/citizen/contacts/{cid}")
def delete_contact(cid: int, db: Session = Depends(get_db), u: User = Depends(user_dep)):
    c = get_or_404(db, EmergencyContact, cid)
    if c.user_id != u.id:
        raise HTTPException(403, "Access denied")
    db.delete(c)
    db.commit()
    return {"ok": True}


@app.post("/api/incidents/{iid}/evidence")
async def add_evidence(iid: int, file: UploadFile = File(...), db: Session = Depends(get_db), u: User = Depends(need())):
    inc = get_or_404(db, Incident, iid)
    data, ext = await read_validated_upload(
        file,
        allowed_exts=ALLOWED_IMAGE_EXTS,
        allowed_mime_prefix="image/",
        max_bytes=MAX_IMAGE_BYTES,
        kind_label="image",
    )
    fn = f"inc{iid}_{uuid.uuid4().hex[:8]}{ext}"
    (EVIDENCE / fn).write_bytes(data)
    seq = len(inc.evidence) + 1
    db.add(Evidence(incident_id=iid, filename=fn, seq=seq, simulated=False))
    audit(db, u.username, "evidence_uploaded", "incident", iid, fn); db.commit()
    emit({"type": "evidence_added", "incident_id": iid, "message": f"Evidence image {seq} available for incident #{iid}", "level": "info"})
    return {"ok": True, "seq": seq, "url": f"/evidence/{fn}", "filename": fn, "simulated": False}


class Verify(BaseModel):
    action: str  # confirm | reject | escalate
    notes: str = ""


@app.post("/api/incidents/{iid}/verify")
def verify(iid: int, b: Verify, db: Session = Depends(get_db), u: User = Depends(need("police"))):
    inc = get_or_404(db, Incident, iid)
    if inc.status not in ("suspected", "dispatching"):
        raise HTTPException(409, f"Incident is '{inc.status}', cannot be verified")
    if b.action not in ("confirm", "reject", "escalate"):
        raise HTTPException(422, "action must be confirm, reject or escalate")
    inc.verified_by = u.name
    if b.notes:
        inc.notes = (inc.notes or "") + f"\n[{u.name}] {b.notes}"
    audit(db, u.username, f"incident_{b.action}", "incident", iid, b.notes)
    if b.action == "reject":
        inc.status = "rejected"
        for a in inc.assignments:
            if a.status == "offered":
                a.status = "cancelled"
        track(db, iid, None, "rejected", "Dispatcher rejected the suspected incident (false alarm)")
        db.commit()
        emit({"type": "incident_updated", "incident_id": iid, "message": f"Incident #{iid} rejected", "level": "info"})
        return ser_inc(inc)
    if b.action == "escalate":
        inc.priority = "critical"
    inc.status = "dispatching"
    track(db, iid, None, "confirmed", f"Dispatcher {b.action}ed the incident" if b.action == "confirm" else "Dispatcher ESCALATED the incident")
    # If no active assignment yet, dispatch
    if not any(a.status in ACTIVE for a in inc.assignments):
        dispatch(db, inc, u.username)
    db.commit()
    db.refresh(inc)
    return ser_inc(inc)


@app.post("/api/incidents/{iid}/dispatch")
def redispatch(iid: int, db: Session = Depends(get_db), u: User = Depends(need("police"))):
    inc = get_or_404(db, Incident, iid)
    if inc.status not in ("no_ambulance", "dispatching"):
        raise HTTPException(409, f"Cannot (re)dispatch an incident that is '{inc.status}'")
    cur = next((a for a in inc.assignments if a.status == "offered"), None)
    if cur:  # dispatcher forces reassignment away from an unresponsive driver
        cur.status = "cancelled"; cur.responded_at = now()
        track(db, iid, cur.id, "offer_cancelled", f"Offer to {cur.ambulance.code} withdrawn by dispatcher")
        db.commit()
    dispatch(db, inc, u.username)
    db.refresh(inc)
    return ser_inc(inc)


@app.get("/api/incidents/{iid}/tracking")
def incident_tracking(iid: int, db: Session = Depends(get_db), u: User = Depends(user_dep)):
    ev = db.query(TrackingEvent).filter_by(incident_id=iid).order_by(TrackingEvent.id).all()
    return [{"id": e.id, "event": e.event, "message": e.message, "lat": e.lat, "lng": e.lng, "eta_min": e.eta_min, "ts": iso(e.ts)} for e in ev]


# ---------------- assignments ----------------
class DriverVerify(BaseModel):
    verified: bool  # True: accident verified, False: false alarm
    ambulances_needed: int = 1  # 1 to 5
    notes: str = ""


@app.post("/api/assignments/{aid}/verify-and-respond")
def verify_and_respond(aid: int, b: DriverVerify, db: Session = Depends(get_db), u: User = Depends(need("driver"))):
    a = get_or_404(db, Assignment, aid)
    own_check(u, a)
    if a.status != "offered":
        raise HTTPException(409, f"Assignment is '{a.status}', not awaiting a response")
    inc = db.get(Incident, a.incident_id)
    a.responded_at = now()
    code = a.ambulance.code

    if not b.verified:
        # Driver verified 6 screenshots as false alarm / minor
        a.status = "declined"
        inc.status = "rejected"
        a.ambulance.status = "available"
        audit(db, u.username, "driver_reported_false_alarm", "incident", inc.id, b.notes)
        track(db, inc.id, aid, "rejected", f"{code} examined 6 camera screenshots and reported: False alarm / no dispatch required")

        # Files false alarms separately into dedicated logs/false_alarms folder
        log_entry = {
            "incident_id": inc.id,
            "assignment_id": aid,
            "timestamp": iso(now()),
            "category": "false_alarms",
            "folder": "📁 False Alarms & Unverified",
            "tags": ["[FALSE_ALARM]", "[UNVERIFIED]", "[DISMISSED]", f"[INCIDENT #{inc.id}]", f"[AMBULANCE {code}]"],
            "location": inc.location_name,
            "lat": inc.lat,
            "lng": inc.lng,
            "source": inc.source,
            "dismissed_by": f"{u.name} ({code})",
            "driver_notes": b.notes or "False alarm reported by paramedic after visual verification of 6 camera frames",
            "status": "rejected"
        }
        core.write_structured_log("false_alarms", f"false_alarm_inc_{inc.id}_{int(time.time())}.json", log_entry)

        db.commit()
        emit({"type": "incident_updated", "incident_id": inc.id, "level": "info",
              "message": f"Incident #{inc.id} marked as False Alarm by {code}. Ambulance {code} is AVAILABLE."})
        emit({"type": "ambulance_updated", "ambulance_id": a.ambulance_id, "status": "available"})
        return ser_inc(inc)

    # Accident verified by primary paramedic!
    req = max(1, min(5, b.ambulances_needed))
    inc.required_ambulances = req
    inc.status = "en_route"
    inc.verified_by = f"{u.name} ({code})"
    inc.verification_answers = json.dumps({"verified": True, "ambulances_needed": req, "notes": b.notes})

    a.status = "en_route"
    a.ambulance.status = "busy"

    # Files verified accident into dedicated logs/verified_accidents folder
    log_entry = {
        "incident_id": inc.id,
        "assignment_id": aid,
        "timestamp": iso(now()),
        "category": "verified",
        "folder": "📁 Verified Collisions & Rescues",
        "tags": ["[VERIFIED_ACCIDENT]", "[CODE_RED]", "[DISPATCHED]", f"[INCIDENT #{inc.id}]", f"[AMBULANCE {code}]"],
        "location": inc.location_name,
        "lat": inc.lat,
        "lng": inc.lng,
        "verified_by": f"{u.name} ({code})",
        "required_ambulances": req,
        "driver_notes": b.notes,
        "status": "en_route"
    }
    core.write_structured_log("verified", f"verified_inc_{inc.id}_{int(time.time())}.json", log_entry)

    # Automatically assign best receiving hospital
    recs, needs = recommend_hospitals(db, inc)
    elig = [r for r in recs if r["eligible"]]
    hosp_name = "Emergency Medical Hospital"
    if elig:
        top = elig[0]
        inc.recommended_hospital_id = inc.selected_hospital_id = top["hospital"]["id"]
        a.hospital_id = top["hospital"]["id"]
        a.hospital_route = json.dumps(top["route"])
        hosp_name = top["hospital"]["name"]

    inc.police_notified = True
    inc.green_corridor = True

    audit(db, u.username, "driver_verified_accident", "incident", inc.id, f"Verified by {code}, required_ambulances={req}")
    track(db, inc.id, aid, "verified", f"{code} VERIFIED ACCIDENT from 6 camera frames. Needed fleet: {req} ambulance(s). Rushing ASAP to scene!")
    track(db, inc.id, aid, "police_corridor", f"Traffic Police notified: Green corridor priority route enabled for {code} -> {hosp_name}")
    db.commit()
    start_leg(db, a, "scene")

    # If more than 1 ambulance is requested by Driver 1, cascade automated dispatch to next nearest units!
    if req > 1:
        for _ in range(req - 1):
            dispatch(db, inc, f"Automated cascade dispatch (requested by {code})")

    emit({"type": "incident_updated", "incident_id": inc.id, "level": "success",
          "message": f"🚨 {code} VERIFIED ACCIDENT! En route ASAP to {inc.location_name}. Hospital allocated: {hosp_name}."})
    emit({"type": "police_alert", "incident_id": inc.id, "level": "warning",
          "message": f"🚔 POLICE GREEN CORRIDOR: Traffic clearance active for {code} -> {hosp_name}."})
    return ser_inc(inc)


class Respond(BaseModel):
    accept: bool


@app.post("/api/assignments/{aid}/respond")
def respond(aid: int, b: Respond, db: Session = Depends(get_db), u: User = Depends(need("driver"))):
    a = get_or_404(db, Assignment, aid)
    own_check(u, a)
    if a.status != "offered":
        raise HTTPException(409, f"Assignment is '{a.status}', not awaiting a response")
    inc = db.get(Incident, a.incident_id)
    a.responded_at = now()
    code = a.ambulance.code
    if b.accept:
        # defensive: ambulance must not hold another active assignment
        other = db.query(Assignment).filter(Assignment.ambulance_id == a.ambulance_id, Assignment.id != a.id,
                                            Assignment.status.in_(["en_route", "on_scene", "transporting", "at_hospital"])).first()
        if other:
            raise HTTPException(409, "Ambulance already has an active assignment")
        a.status = "en_route"; inc.status = "en_route"
        a.ambulance.status = "busy"
        if inc.selected_hospital_id:
            a.hospital_id = inc.selected_hospital_id
            hosp = db.get(Hospital, inc.selected_hospital_id)
            if hosp:
                a.hospital_route = json.dumps(routing.route((inc.lat, inc.lng), (hosp.lat, hosp.lng)))
        audit(db, u.username, "cascade_offer_accepted", "assignment", aid)
        track(db, inc.id, aid, "accepted", f"{code} accepted multi-unit response call and is en route ASAP to scene")
        db.commit()
        start_leg(db, a, "scene")
        emit({"type": "assignment_updated", "incident_id": inc.id, "ambulance_id": a.ambulance_id, "level": "success",
              "message": f"{code} accepted multi-unit response for incident #{inc.id} and is en route ASAP"})
        emit({"type": "incident_updated", "incident_id": inc.id})
        # Check if more units still needed
        active_count = db.query(Assignment).filter(
            Assignment.incident_id == inc.id,
            Assignment.status.in_(["offered", "en_route", "on_scene", "transporting", "at_hospital"])
        ).count()
        req = getattr(inc, "required_ambulances", 1) or 1
        if active_count < req:
            dispatch(db, inc, "Cascade auto-dispatch for remaining units")
        return ser_inc(inc)
    a.status = "declined"
    audit(db, u.username, "offer_declined", "assignment", aid)
    track(db, inc.id, aid, "declined", f"{code} declined — offering to next nearest eligible ambulance")
    db.commit()
    emit({"type": "assignment_updated", "incident_id": inc.id, "ambulance_id": a.ambulance_id, "level": "warning",
          "message": f"{code} declined incident #{inc.id}"})
    dispatch(db, inc, "system")
    db.refresh(inc)
    return ser_inc(inc)


def _asg_inc(db, aid, u, status):
    a = get_or_404(db, Assignment, aid)
    own_check(u, a)
    if a.status != status:
        raise HTTPException(409, f"Assignment is '{a.status}', expected '{status}'")
    return a, db.get(Incident, a.incident_id)


def _done(inc, a, msg, level="info"):
    emit({"type": "assignment_updated", "incident_id": inc.id, "ambulance_id": a.ambulance_id, "message": msg, "level": level})
    emit({"type": "incident_updated", "incident_id": inc.id})


@app.post("/api/assignments/{aid}/arrive-scene")
def arrive_scene(aid: int, db: Session = Depends(get_db), u: User = Depends(need("driver"))):
    a, inc = _asg_inc(db, aid, u, "en_route")
    if not a.leg_complete:
        a.leg_complete = True
        a.remaining_eta = 0
    a.status = "on_scene"; inc.status = "on_scene"; a.leg = None

    audit(db, u.username, "arrived_scene", "assignment", aid)
    track(db, inc.id, aid, "on_scene", f"{a.ambulance.code} arrived at accident scene. Ready for patient clinical assessment.", inc.lat, inc.lng, 0)
    db.commit()
    _done(inc, a, f"{a.ambulance.code} arrived at accident scene of incident #{inc.id}. Awaiting clinical assessment.", "success")
    return ser_inc(inc)


class Assessment(BaseModel):
    severity: str = "moderate"  # minor | moderate | critical
    patients: int = 1
    needs: list[str] = []
    notes: str = ""


@app.post("/api/assignments/{aid}/assessment")
def assessment(aid: int, b: Assessment, db: Session = Depends(get_db), u: User = Depends(need("driver"))):
    a, inc = _asg_inc(db, aid, u, "on_scene")
    if b.severity not in ("minor", "moderate", "critical"):
        raise HTTPException(422, "Invalid severity")
    inc.assessment = json.dumps(b.model_dump())
    recs, needs = recommend_hospitals(db, inc)
    elig = [r for r in recs if r["eligible"]]
    if elig:
        top = elig[0]
        inc.recommended_hospital_id = inc.selected_hospital_id = top["hospital"]["id"]
        a.hospital_id = top["hospital"]["id"]
        amb = a.ambulance
        amb_pos = (amb.lat, amb.lng) if amb else (inc.lat, inc.lng)
        hosp_route = routing.route(amb_pos, (top["hospital"]["lat"], top["hospital"]["lng"]))
        a.hospital_route = json.dumps(hosp_route)
        inc.hospital_warning = None
        msg = f"Patient assessment submitted ({b.severity}, {b.patients} pt). Recommended hospital: {top['hospital']['name']} (Road ETA: {hosp_route['eta_min']} min, {hosp_route['distance_km']} km)"
    else:
        inc.recommended_hospital_id = inc.selected_hospital_id = None
        a.hospital_id = None; a.hospital_route = None
        inc.hospital_warning = "No suitable hospital available (not receiving / capacity / care needs). Dispatcher must choose."
        msg = "WARNING: no suitable hospital for this assessment"
    inc.status = "assessed"
    audit(db, u.username, "assessment_submitted", "incident", inc.id, json.dumps(b.model_dump()))
    track(db, inc.id, aid, "assessed", msg)
    db.commit()
    _done(inc, a, f"Incident #{inc.id}: {msg}", "success" if elig else "error")
    return ser_inc(inc)


@app.get("/api/incidents/{iid}/hospital-recommendations")
@app.get("/api/incidents/{iid}/recommended-hospitals")
def hospital_recs(iid: int, db: Session = Depends(get_db), u: User = Depends(user_dep)):
    inc = get_or_404(db, Incident, iid)
    if not inc.assessment:
        raise HTTPException(409, "Hospital recommendation is only available after the crew assessment")
    recs, needs = recommend_hospitals(db, inc)
    return {"needs": sorted(needs), "warning": inc.hospital_warning, "recommended_hospital_id": inc.recommended_hospital_id,
            "selected_hospital_id": inc.selected_hospital_id, "candidates": recs,
            "disclaimer": "Hospital data is fictional and ETAs are simulated estimates."}


class SelectHospital(BaseModel):
    hospital_id: int
    override: bool = False


@app.post("/api/incidents/{iid}/select-hospital")
def select_hospital(iid: int, b: SelectHospital, db: Session = Depends(get_db), u: User = Depends(need())):
    inc = get_or_404(db, Incident, iid)
    if inc.status != "assessed":
        raise HTTPException(409, "Hospital can only be changed after assessment and before transport starts")
    recs, _ = recommend_hospitals(db, inc)
    pick = next((r for r in recs if r["hospital"]["id"] == b.hospital_id), None)
    if not pick:
        raise HTTPException(404, "Hospital not found")
    if not pick["eligible"]:
        any_elig = any(r["eligible"] for r in recs)
        if any_elig or not b.override or not pick["hospital"]["receiving"]:
            raise HTTPException(409, "Hospital is not eligible: " + "; ".join(pick["excluded_reasons"]))
    a = next((x for x in inc.assignments if x.status in ("on_scene", "assessed")), None)
    if not a:
        raise HTTPException(409, "No active assignment on scene for this incident")
    inc.selected_hospital_id = b.hospital_id
    inc.hospital_warning = None if pick["eligible"] else "Dispatcher OVERRIDE: hospital does not meet all assessed needs"
    a.hospital_id = b.hospital_id
    amb = a.ambulance
    amb_pos = (amb.lat, amb.lng) if amb else (inc.lat, inc.lng)
    hosp_route = routing.route(amb_pos, (pick["hospital"]["lat"], pick["hospital"]["lng"]))
    a.hospital_route = json.dumps(hosp_route)
    audit(db, u.username, "hospital_selected", "incident", iid, f"{pick['hospital']['name']} override={b.override}")
    track(db, iid, a.id, "hospital_selected", f"Dispatcher selected {pick['hospital']['name']} (Road ETA: {hosp_route['eta_min']} min)")
    db.commit()
    _done(inc, a, f"Incident #{iid}: destination changed to {pick['hospital']['name']}")
    return ser_inc(inc)


@app.post("/api/assignments/{aid}/start-hospital-route")
def start_hospital_route(aid: int, db: Session = Depends(get_db), u: User = Depends(need("driver"))):
    a, inc = _asg_inc(db, aid, u, "on_scene")
    if not inc.assessment:
        inc.assessment = json.dumps({"severity": "critical" if inc.priority == "critical" else "moderate", "patients": 1, "needs": ["emergency"], "notes": "On-scene emergency extraction and patient transfer"})
    if not a.hospital_route or not a.hospital_id:
        recs, _ = recommend_hospitals(db, inc)
        elig = [r for r in recs if r["eligible"]]
        if elig:
            top = elig[0]
            inc.recommended_hospital_id = inc.selected_hospital_id = top["hospital"]["id"]
            a.hospital_id = top["hospital"]["id"]
            a.hospital_route = json.dumps(top["route"])
        else:
            raise HTTPException(409, "No suitable hospital selected yet — dispatcher must choose one")

    a.status = "transporting"; inc.status = "transporting"
    hosp = db.get(Hospital, a.hospital_id) if a.hospital_id else None
    hosp_name = hosp.name if hosp else "Hospital"
    h_route = j(a.hospital_route) or {}
    h_eta = h_route.get("eta_min", 0)
    h_dist = h_route.get("distance_km", 0)
    route_desc = "simulated fallback route" if h_route.get("simulated") else "actual road route"

    audit(db, u.username, "transport_started", "assignment", aid)
    track(db, inc.id, aid, "transporting", f"{a.ambulance.code} departed accident scene — transporting patient to {hosp_name} via {route_desc} (ETA {h_eta} min, {h_dist} km)")
    track(db, inc.id, aid, "hospital_notified", f"{hosp_name} notified: Incoming ambulance {a.ambulance.code} en route. Prepare emergency bay and ICU bed.")
    db.commit()
    start_leg(db, a, "hospital")

    # Notify receiving hospital immediately via websocket
    emit({
        "type": "hospital_inbound_alert",
        "hospital_id": a.hospital_id,
        "incident_id": inc.id,
        "ambulance_code": a.ambulance.code,
        "eta_min": h_eta,
        "distance_km": h_dist,
        "priority": inc.priority,
        "assessment": j(inc.assessment),
        "level": "warning",
        "message": f"🚨 INCOMING PATIENT INTAKE: {a.ambulance.code} transporting patient to {hosp_name}! Road ETA: {h_eta} min ({h_dist} km). Pre-arrival intake active."
    })
    _done(inc, a, f"{a.ambulance.code} is transporting to {hosp_name} (ETA {h_eta} min, {h_dist} km)", "success")
    return ser_inc(inc)


@app.post("/api/assignments/{aid}/arrive-hospital")
def arrive_hospital(aid: int, db: Session = Depends(get_db), u: User = Depends(need("driver"))):
    a, inc = _asg_inc(db, aid, u, "transporting")
    if not a.leg_complete:
        a.leg_complete = True
        a.remaining_eta = 0
    a.status = "at_hospital"; inc.status = "at_hospital"; a.leg = None
    hosp = db.get(Hospital, a.hospital_id) if a.hospital_id else None
    if hosp:
        hosp.available_beds = max(0, hosp.available_beds - 1)
        hosp.last_admission_at = now()
        hosp.updated_at = now()
    audit(db, u.username, "arrived_hospital", "assignment", aid)
    track(db, inc.id, aid, "at_hospital", f"{a.ambulance.code} arrived at hospital emergency bay — patient admitted. Bed count decreased by 1.", eta=0)
    db.commit()
    emit({"type": "hospital_updated", "level": "warning",
          "message": f"🏥 PATIENT ADMITTED: {a.ambulance.code} admitted patient to {hosp.name if hosp else 'Hospital'}. Bed count decreased by 1 ({hosp.available_beds if hosp else 0} free). Hospital staff requested to verify & update bed availability within 1 hour."})
    _done(inc, a, f"{a.ambulance.code} arrived at hospital emergency bay — patient admitted", "success")
    return ser_inc(inc)


@app.post("/api/assignments/{aid}/complete")
def complete(aid: int, db: Session = Depends(get_db), u: User = Depends(need("driver"))):
    a, inc = _asg_inc(db, aid, u, "at_hospital")
    patients = (j(inc.assessment) or {}).get("patients", 1)
    hosp = db.get(Hospital, a.hospital_id) if a.hospital_id else None
    if hosp and patients > 1:
        extra = patients - 1
        hosp.available_beds = max(0, hosp.available_beds - extra)
        hosp.updated_at = now()
    a.status = "completed"; a.completed_at = now(); a.ambulance.status = "available"
    inc.status = "completed"; inc.completed_at = now()

    # Files handover log into dedicated logs/handover_records folder
    log_entry = {
        "incident_id": inc.id,
        "assignment_id": aid,
        "timestamp": iso(now()),
        "category": "handover",
        "folder": "📁 Hospital Admissions & Handover",
        "tags": ["[HANDOVER_COMPLETED]", "[PATIENT_ADMITTED]", "[AMBULANCE_RELEASED]", f"[INCIDENT #{inc.id}]", f"[HOSPITAL {hosp.name if hosp else 'ER'}]"],
        "hospital_id": a.hospital_id,
        "hospital_name": hosp.name if hosp else "Hospital",
        "patients_admitted": patients,
        "remaining_beds": hosp.available_beds if hosp else None,
        "ambulance_released": a.ambulance.code,
        "status": "completed"
    }
    core.write_structured_log("handover", f"handover_inc_{inc.id}_{int(time.time())}.json", log_entry)

    audit(db, u.username, "handover_completed", "assignment", aid, f"patients={patients}")
    track(db, inc.id, aid, "completed", f"Patient handover completed for {a.ambulance.code}. Incident #{inc.id} closed. Unit is available.")
    db.commit()
    emit({"type": "hospital_updated", "level": "info",
          "message": f"Handover complete at {hosp.name if hosp else 'hospital'}. Bed count updated ({hosp.available_beds if hosp else 0} available)."})
    emit({"type": "ambulance_updated", "ambulance_id": a.ambulance_id, "status": "available"})
    _done(inc, a, f"Successfully handed over patient to {hosp.name if hosp else 'Hospital'}. {a.ambulance.code} is now AVAILABLE (READY) for nearby emergencies.", "success")
    return ser_inc(inc)


@app.post("/api/incidents/{iid}/police-corridor")
def toggle_police_corridor(iid: int, db: Session = Depends(get_db), u: User = Depends(need("police"))):
    inc = get_or_404(db, Incident, iid)
    inc.green_corridor = not getattr(inc, "green_corridor", False)
    status_str = "ACTIVE (GREEN CORRIDOR PRIORITY)" if inc.green_corridor else "DEACTIVATED (STANDARD TRAFFIC)"
    audit(db, u.username, "police_corridor_toggle", "incident", iid, status_str)
    track(db, iid, None, "police_corridor", f"Traffic Police ({u.name}): {status_str} for Incident #{iid}")
    db.commit()
    emit({"type": "incident_updated", "incident_id": iid, "level": "warning" if inc.green_corridor else "info",
          "message": f"Traffic Police update: Green Corridor is {status_str} for incident #{iid}"})
    return ser_inc(inc)


@app.post("/api/assignments/{aid}/simulate/skip")
def skip_travel(aid: int, db: Session = Depends(get_db), u: User = Depends(need("driver"))):
    """Demo helper: jump to the end of the current simulated leg."""
    a = get_or_404(db, Assignment, aid)
    own_check(u, a)
    if a.status not in ("en_route", "transporting"):
        raise HTTPException(409, "Nothing to skip")
    finish_leg(db, a, "scene" if a.status == "en_route" else "hospital")
    db.commit()
    _done(db.get(Incident, a.incident_id), a, f"{a.ambulance.code} reached destination (demo skip)", "success")
    return ser_asg(a)


# ---------------- ambulances / hospitals ----------------
class AmbPatch(BaseModel):
    status: str


@app.patch("/api/ambulances/{amb_id}")
def patch_amb(amb_id: int, b: AmbPatch, db: Session = Depends(get_db), u: User = Depends(need("driver"))):
    a = get_or_404(db, Ambulance, amb_id)
    if u.role == "driver" and u.ambulance_id != amb_id:
        raise HTTPException(403, "You can only update your own ambulance status")
    if b.status not in ("available", "offline", "maintenance", "busy"):
        raise HTTPException(422, "Invalid status")
    if b.status == "available" and db.query(Assignment).filter(Assignment.ambulance_id == amb_id, Assignment.status.in_(ACTIVE)).first():
        raise HTTPException(409, "Ambulance has an active emergency assignment")
    a.status = b.status
    audit(db, u.username, "ambulance_status", "ambulance", amb_id, b.status); db.commit()
    emit({"type": "ambulance_updated", "message": f"{a.code} status updated to {b.status}", "level": "info"})
    return ser_amb(a)


class LocationUpdate(BaseModel):
    lat: float
    lng: float
    heading: Optional[float] = None
    accuracy_m: Optional[float] = None
    speed_kmh: Optional[float] = None


@app.post("/api/ambulances/{amb_id}/location")
def update_ambulance_location(amb_id: int, b: LocationUpdate, db: Session = Depends(get_db), u: User = Depends(need("driver"))):
    """Updates ambulance live GPS coordinates from mobile browser or vehicle GPS tracker."""
    amb = get_or_404(db, Ambulance, amb_id)
    if u.role == "driver" and u.ambulance_id != amb_id:
        raise HTTPException(403, "You can only update your assigned ambulance's location")
    if not (-90.0 <= b.lat <= 90.0 and -180.0 <= b.lng <= 180.0):
        raise HTTPException(422, f"Invalid GPS coordinates: ({b.lat}, {b.lng})")

    amb.lat = round(b.lat, 6)
    amb.lng = round(b.lng, 6)

    # Check for active assignment in transit
    asg = db.query(Assignment).filter(
        Assignment.ambulance_id == amb_id,
        Assignment.status.in_(["en_route", "transporting"])
    ).first()

    rem_eta = None
    inc_id = None
    aid = None
    leg = None

    if asg:
        inc = db.get(Incident, asg.incident_id)
        inc_id = asg.incident_id
        aid = asg.id
        leg = asg.leg or ("scene" if asg.status == "en_route" else "hospital")
        dest_coords = None
        if asg.status == "en_route" and inc:
            dest_coords = (inc.lat, inc.lng)
        elif asg.status == "transporting" and asg.hospital_id:
            hosp = db.get(Hospital, asg.hospital_id)
            if hosp:
                dest_coords = (hosp.lat, hosp.lng)

        if dest_coords:
            try:
                rem_route = routing.route((amb.lat, amb.lng), dest_coords)
                rem_eta = rem_route["eta_min"]
                asg.remaining_eta = rem_eta
                # If within 50 meters, mark leg complete
                if rem_route["distance_km"] <= 0.05:
                    asg.leg_complete = True
            except Exception as exc:
                logger.warning("Failed to recalculate ETA during GPS update for ambulance %s: %s", amb.code, exc)

    db.commit()

    emit({
        "type": "tracking",
        "ambulance_id": amb.id,
        "incident_id": inc_id,
        "assignment_id": aid,
        "code": amb.code,
        "lat": amb.lat,
        "lng": amb.lng,
        "heading": b.heading,
        "accuracy_m": b.accuracy_m,
        "speed_kmh": b.speed_kmh,
        "remaining_eta": rem_eta,
        "leg": leg,
        "simulated": False,
        "source": "device_gps"
    })

    return {
        "ok": True,
        "ambulance": ser_amb(amb),
        "remaining_eta": rem_eta,
        "simulated": False,
        "source": "device_gps"
    }


class HospitalRegister(BaseModel):
    name: str
    lat: float = 13.0780
    lng: float = 80.2650
    phone: str
    total_beds: int = 60
    available_beds: int = 12
    icu_beds: int = 3
    capabilities: list[str] = ["emergency", "icu"]
    username: str
    password: str


@app.post("/api/hospitals/register")
def register_hospital(b: HospitalRegister, db: Session = Depends(get_db)):
    if db.query(User).filter_by(username=b.username).first():
        raise HTTPException(409, f"Username '{b.username}' is already registered")
    hosp = Hospital(
        name=b.name,
        lat=b.lat,
        lng=b.lng,
        phone=b.phone,
        total_beds=b.total_beds,
        available_beds=b.available_beds,
        icu_beds=b.icu_beds,
        capabilities=",".join(b.capabilities),
        receiving=True,
        status="pending_verification"
    )
    db.add(hosp)
    db.flush()
    user = User(
        username=b.username,
        password_hash=hash_password(b.password),
        name=f"{b.name} Emergency Unit",
        role="hospital",
        hospital_id=hosp.id
    )
    db.add(user)
    audit(db, "system", "hospital_registered", "hospital", hosp.id, f"Registered by {b.username} — pending admin approval")
    db.commit()
    emit({
        "type": "hospital_registered",
        "hospital_id": hosp.id,
        "message": f"New hospital '{hosp.name}' registered! Awaiting Chief Dispatcher verification.",
        "level": "warning"
    })
    return {"ok": True, "hospital": ser_hosp(hosp), "message": "Registration submitted. Awaiting admin approval."}


@app.post("/api/hospitals/{hid}/verify")
def verify_hospital(hid: int, db: Session = Depends(get_db), u: User = Depends(need())):
    hosp = get_or_404(db, Hospital, hid)
    hosp.status = "verified"
    hosp.updated_at = now()
    audit(db, u.username, "hospital_verified", "hospital", hid, "Approved by admin")
    db.commit()
    emit({"type": "hospital_updated", "message": f"Hospital '{hosp.name}' verified and approved by admin", "level": "success"})
    return ser_hosp(hosp)


@app.post("/api/hospitals/{hid}/reject")
def reject_hospital(hid: int, db: Session = Depends(get_db), u: User = Depends(need())):
    hosp = get_or_404(db, Hospital, hid)
    hosp.status = "rejected"
    hosp.receiving = False
    hosp.updated_at = now()
    audit(db, u.username, "hospital_rejected", "hospital", hid, "Rejected by admin")
    db.commit()
    emit({"type": "hospital_updated", "message": f"Hospital '{hosp.name}' registration rejected by admin", "level": "warning"})
    return ser_hosp(hosp)


@app.post("/api/assignments/{aid}/timeout")
def timeout_assignment(aid: int, db: Session = Depends(get_db), u: User = Depends(need("police", "driver"))):
    a = get_or_404(db, Assignment, aid)
    own_check(u, a)
    if a.status != "offered":
        return ser_inc(db.get(Incident, a.incident_id))
    code = a.ambulance.code
    inc = db.get(Incident, a.incident_id)
    a.status = "declined"
    a.responded_at = now()
    audit(db, u.username, "offer_timeout", "assignment", aid, f"{code} response timed out after 60s")
    track(db, inc.id, aid, "timeout", f"{code} did not respond within 60s — auto-forwarding to next nearest unit")
    db.commit()
    emit({"type": "assignment_updated", "incident_id": inc.id, "ambulance_id": a.ambulance_id, "level": "warning",
          "message": f"Dispatch timeout: {code} did not respond within 60s. Auto-forwarding to next nearest ambulance."})
    dispatch(db, inc, "system")
    db.refresh(inc)
    return ser_inc(inc)



class HospPatch(BaseModel):
    available_beds: Optional[int] = None
    icu_beds: Optional[int] = None
    receiving: Optional[bool] = None


@app.patch("/api/hospitals/{hid}")
def patch_hosp(hid: int, b: HospPatch, db: Session = Depends(get_db), u: User = Depends(need("hospital"))):
    if u.role == "hospital" and u.hospital_id != hid:
        raise HTTPException(403, "You can only update your own hospital")
    x = get_or_404(db, Hospital, hid)
    if b.available_beds is not None:
        if not 0 <= b.available_beds <= x.total_beds:
            raise HTTPException(422, f"available_beds must be 0..{x.total_beds}")
        x.available_beds = b.available_beds
    if b.icu_beds is not None:
        if b.icu_beds < 0:
            raise HTTPException(422, "icu_beds must be >= 0")
        x.icu_beds = b.icu_beds
    if b.receiving is not None:
        x.receiving = b.receiving
    x.updated_at = now()
    audit(db, u.username, "hospital_updated", "hospital", hid, b.model_dump_json()); db.commit()
    emit({"type": "hospital_updated", "message": f"{x.name} capacity/status updated (simulated data)", "level": "info"})
    return ser_hosp(x)


# ---------------- history & log folders ----------------
@app.get("/api/logs/folders")
def get_log_folders(db: Session = Depends(get_db), u: User = Depends(user_dep)):
    folders = [
        {"id": "all", "name": "📁 All Audit & Incident Records", "description": "Unified chronological telemetry and operational audit logs", "tag": "ALL"},
        {"id": "false_alarms", "name": "📁 False Alarms & Unverified Dispatches", "description": "Separately filed incidents verified as false alarms or unverified by paramedics", "tag": "FALSE_ALARM", "badge": "bg-amber-100 text-amber-900 border-amber-300"},
        {"id": "verified", "name": "📁 Verified Collisions & Rescues", "description": "Confirmed collision incidents and active emergency dispatches", "tag": "VERIFIED", "badge": "bg-emerald-100 text-emerald-900 border-emerald-300"},
        {"id": "handover", "name": "📁 Hospital Admissions & Handover Records", "description": "Emergency department admissions and ambulance release records", "tag": "HANDOVER", "badge": "bg-blue-100 text-blue-900 border-blue-300"}
    ]
    file_records = []
    dir_map = {
        "false_alarms": (core.FALSE_ALARMS_DIR, "FALSE_ALARM", "📁 False Alarms & Unverified"),
        "verified": (core.VERIFIED_DIR, "VERIFIED", "📁 Verified Collisions & Rescues"),
        "handover": (core.HANDOVER_DIR, "HANDOVER", "📁 Hospital Admissions & Handover")
    }
    for cat, (dir_path, tag, folder_name) in dir_map.items():
        if dir_path.exists():
            for f in sorted(dir_path.glob("*.json"), reverse=True):
                try:
                    data = json.loads(f.read_text())
                    file_records.append({
                        "file": f.name,
                        "category": cat,
                        "folder": folder_name,
                        "tag": tag,
                        "tags": data.get("tags", [f"[{tag}]"]),
                        "ts": data.get("timestamp"),
                        "incident_id": data.get("incident_id"),
                        "detail": data.get("driver_notes") or data.get("notes") or f"Incident #{data.get('incident_id')} recorded",
                        "data": data
                    })
                except Exception as exc:
                    logger.warning("Failed to read log file %s: %s", f, exc)
    return {"folders": folders, "records": file_records}


@app.get("/api/history")
def history(db: Session = Depends(get_db), u: User = Depends(user_dep)):
    logs = db.query(AuditLog).order_by(AuditLog.id.desc()).limit(200).all()
    ev = db.query(TrackingEvent).filter(TrackingEvent.event != "position").order_by(TrackingEvent.id.desc()).limit(100).all()
    folder_data = get_log_folders(db, u)
    return {
        "audit": [{"id": l.id, "ts": iso(l.ts), "actor": l.actor, "action": l.action, "entity": l.entity, "entity_id": l.entity_id, "detail": l.detail} for l in logs],
        "events": [{"id": e.id, "incident_id": e.incident_id, "event": e.event, "message": e.message, "ts": iso(e.ts)} for e in ev],
        "folders": folder_data["folders"],
        "records": folder_data["records"]
    }


class SimulateAccidentIn(BaseModel):
    camera_id: int = 1
    confidence: float = 0.94
    threshold: float = 0.90
    with_synthetic_frames: bool = True


@app.post("/api/detection/simulate")
def simulate_detection(b: SimulateAccidentIn, db: Session = Depends(get_db), u: User = Depends(need())):
    if b.confidence < b.threshold:
        raise HTTPException(400, f"Simulated confidence ({round(b.confidence*100, 1)}%) must be >= threshold ({round(b.threshold*100, 1)}%)")

    cam = db.get(Camera, b.camera_id) or db.query(Camera).first()
    lat, lng = cam.lat, cam.lng
    loc_name = cam.location_name
    conf_str = f"{round(b.confidence * 100, 1)}%"

    inc = Incident(
        camera_id=cam.id, lat=lat, lng=lng, location_name=loc_name,
        source="ai_model", confidence=b.confidence,
        notes=f"Confirmed collision detection by PyTorch model (resqroute_accident_model.pt) with {conf_str} confidence (crosses {round(b.threshold*100)}% detection level).",
        status="dispatching", required_ambulances=1,
        police_notified=True, green_corridor=True
    )
    db.add(inc); db.flush()

    # Always generate 6 burst evidence frames immediately so admin & driver view screenshots instantly
    frames = detection.generate_accident_evidence_frames(cam.id, confidence=b.confidence, location_name=loc_name, num_frames=6)
    for seq, frame_bytes in enumerate(frames, start=1):
        fn = f"inc{inc.id}_{uuid.uuid4().hex[:8]}.jpg"
        (EVIDENCE / fn).write_bytes(frame_bytes)
        db.add(Evidence(incident_id=inc.id, filename=fn, seq=seq, simulated=True))

    # 1. Nearest Ambulance Assignment
    asg = dispatch(db, inc, "PyTorch Deep Learning Surveillance (Simulation)")
    unit_str = asg.ambulance.code if asg and asg.ambulance else "nearest unit"

    # 2. Nearest Hospital Assignment with Seat Availability (Dijkstra Algorithm)
    recs, _ = recommend_hospitals(db, inc)
    elig = [r for r in recs if r["eligible"]]
    hosp_name = "Emergency Medical Centre"
    hosp_beds = 0
    if elig:
        top_h = elig[0]
        inc.recommended_hospital_id = inc.selected_hospital_id = top_h["hospital"]["id"]
        hosp_name = top_h["hospital"]["name"]
        hosp_beds = top_h["hospital"]["available_beds"]
        if asg:
            asg.hospital_id = top_h["hospital"]["id"]
            asg.hospital_route = json.dumps(top_h["route"])
        track(db, inc.id, asg.id if asg else None, "hospital_assigned",
              f"Nearest hospital assigned via Dijkstra shortest path: {hosp_name} ({hosp_beds} beds free, {top_h['hospital']['icu_beds']} ICU, Dijkstra ETA {top_h['eta_min']} min)")

    audit(db, u.username, "accident_detected_simulated", "incident", inc.id, f"source=PyTorch AI Model confidence={conf_str}")
    track(db, inc.id, asg.id if asg else None, "detected",
          f"PyTorch Deep Learning Model (resqroute_accident_model.pt) detected collision with {conf_str} confidence (crosses 90% threshold). 6 evidence screenshots generated.")
    track(db, inc.id, asg.id if asg else None, "police_alerted",
          f"Traffic Police alerted with collision spot ({loc_name} at {lat:.4f}, {lng:.4f}) and 6 burst camera evidence frames. Green Corridor priority route requested.")
    db.commit()
    db.refresh(inc)

    emit({"type": "incident_created", "incident_id": inc.id, "level": "error",
          "message": f"🚨 ACCIDENT DETECTED by PyTorch AI Model ({conf_str} >= 90% Threshold) at {loc_name}! Nearest Ambulance ({unit_str}) dispatched & Nearest Hospital assigned via Dijkstra: {hosp_name} ({hosp_beds} Beds Free)!"})
    emit({"type": "police_alert", "incident_id": inc.id, "level": "warning",
          "message": f"🚔 TRAFFIC POLICE ALERT: Collision detected at {loc_name}! 6 burst screenshots captured. Green corridor priority preemption active for {unit_str}."})
    if asg:
        emit({"type": "assignment_updated", "incident_id": inc.id, "ambulance_id": asg.ambulance_id,
              "message": f"Emergency Dispatch Call for {unit_str}: Accident at {loc_name}. 6 screenshots transmitted. Assigned Hospital: {hosp_name} ({hosp_beds} Beds Free).", "level": "warning"})

    return ser_inc(inc)


@app.post("/api/detection/frame")
async def detect_frame(
    camera_id: int = Form(...),
    file: UploadFile = File(...),
    threshold: float = Form(0.90),
    u: User = Depends(need())
):
    img_bytes, _ = await read_validated_upload(
        file,
        allowed_exts=ALLOWED_IMAGE_EXTS,
        allowed_mime_prefix="image/",
        max_bytes=MAX_IMAGE_BYTES,
        kind_label="image",
    )
    try:
        return await asyncio.to_thread(detection.detector.analyse, camera_id, img_bytes, threshold)
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.post("/api/detection/upload-video")
async def detect_upload_video(
    camera_id: int = Form(1),
    threshold: float = Form(0.90),
    auto_dispatch: bool = Form(True),
    file: UploadFile = File(...),
    u: User = Depends(need()),
    db: Session = Depends(get_db)
):
    video_bytes, _ = await read_validated_upload(
        file,
        allowed_exts=ALLOWED_VIDEO_EXTS,
        allowed_mime_prefix="video/",
        max_bytes=MAX_VIDEO_BYTES,
        kind_label="video",
    )

    analysis = await asyncio.to_thread(detection.process_video_file, video_bytes, camera_id, threshold)
    evidence_bytes = analysis.pop("_evidence_bytes", [])
    simulated_evidence_bytes = analysis.pop("_simulated_evidence_bytes", [])

    incident_data = None
    if analysis.get("accident_detected") and auto_dispatch:
        cam = db.get(Camera, camera_id)
        loc_name = cam.location_name if cam else "Live Camera Feed Sector"
        lat = cam.lat if cam else 13.0690
        lng = cam.lng if cam else 80.2520
        peak_prob = analysis.get("peak_probability")
        raw_prob = analysis.get("raw_model_probability")
        inf_source = analysis.get("inference_source", "motion_fallback")

        # Create incident
        inc = Incident(
            camera_id=camera_id,
            lat=lat,
            lng=lng,
            location_name=loc_name,
            status="dispatching",
            priority="critical",
            source="ai_model",
            confidence=peak_prob,
            notes=(
                f"Collision detected from uploaded live footage at T+{analysis.get('peak_timestamp_s', 0)}s "
                f"via {inf_source} (decision score: {round((peak_prob or 0) * 100, 1)}%, "
                f"raw model score: {f'{round(raw_prob * 100, 1)}%' if raw_prob is not None else 'n/a'})"
            ),
            police_notified=True,
            green_corridor=True
        )
        db.add(inc)
        db.flush()

        # Save real extracted evidence frames first, then fill remaining slots (up to 6) with watermarked simulated frames
        saved_count = 0
        for fbytes in evidence_bytes[:6]:
            saved_count += 1
            fid = f"inc{inc.id}_{uuid.uuid4().hex[:8]}.jpg"
            (EVIDENCE / fid).write_bytes(fbytes)
            db.add(Evidence(incident_id=inc.id, filename=fid, seq=saved_count, simulated=False))

        for fbytes in simulated_evidence_bytes[: max(0, 6 - saved_count)]:
            saved_count += 1
            fid = f"inc{inc.id}_{uuid.uuid4().hex[:8]}.jpg"
            (EVIDENCE / fid).write_bytes(fbytes)
            db.add(Evidence(incident_id=inc.id, filename=fid, seq=saved_count, simulated=True))

        # Automated ambulance & hospital allocation
        asg = dispatch(db, inc, "Uploaded Video Neural Surveillance")
        recs, _ = recommend_hospitals(db, inc)
        elig = [r for r in recs if r["eligible"]]
        hosp_name = "Emergency Medical Centre"
        hosp_beds = 0
        if elig:
            top_h = elig[0]
            inc.recommended_hospital_id = inc.selected_hospital_id = top_h["hospital"]["id"]
            hosp_name = top_h["hospital"]["name"]
            hosp_beds = top_h["hospital"]["available_beds"]
            if asg:
                asg.hospital_id = top_h["hospital"]["id"]
                asg.hospital_route = json.dumps(top_h["route"])
                track(db, inc.id, asg.id, "hospital_assigned",
                      f"Nearest hospital assigned via Dijkstra shortest path: {hosp_name} ({hosp_beds} beds free, {top_h['hospital']['icu_beds']} ICU, Dijkstra ETA {top_h['eta_min']} min)")

        conf_pct_str = f"{round((peak_prob or 0) * 100, 1)}%"
        raw_pct_str = f"{round(raw_prob * 100, 1)}%" if raw_prob is not None else "n/a"
        audit(db, u.username, "video_accident_dispatched", "incident", inc.id,
              f"source={inf_source} decision_score={conf_pct_str} raw_model_probability={raw_pct_str}")
        track(db, inc.id, asg.id if asg else None, "detected",
              f"{inf_source} detected collision from uploaded footage (decision score: {conf_pct_str}, raw model score: {raw_pct_str}).")
        track(db, inc.id, asg.id if asg else None, "police_alerted",
              f"Traffic Police alerted with collision spot ({loc_name} at {lat:.4f}, {lng:.4f}) and {saved_count} evidence frames. Green Corridor priority route requested.")
        db.commit()
        db.refresh(inc)

        unit_str = asg.ambulance.code if asg and asg.ambulance else "AMB-01"

        emit({"type": "incident_created", "incident_id": inc.id, "level": "error",
              "message": f"🚨 COLLISION DETECTED in Uploaded Video ({conf_pct_str} via {inf_source})! {unit_str} dispatched & Nearest Hospital assigned: {hosp_name} ({hosp_beds} beds free)!"})
        emit({"type": "police_alert", "incident_id": inc.id, "level": "warning",
              "message": f"🚔 TRAFFIC POLICE ALERT: Collision at {loc_name}! Evidence screenshots ready. Green Corridor priority active for {unit_str}."})
        if asg:
            emit({"type": "assignment_updated", "incident_id": inc.id, "ambulance_id": asg.ambulance_id,
                  "message": f"Emergency Dispatch Call for {unit_str}: Accident at {loc_name}. Evidence transmitted. Assigned Hospital: {hosp_name} ({hosp_beds} Beds Free).", "level": "warning"})

        incident_data = ser_inc(inc)

    return {
        "analysis": analysis,
        "incident": incident_data,
        "filename": file.filename,
    }


DEFAULT_THRESHOLD = 0.90
_current_threshold = DEFAULT_THRESHOLD


@app.get("/api/detection/threshold")
def get_detection_threshold():
    return {"threshold": _current_threshold, "default": DEFAULT_THRESHOLD}


@app.post("/api/detection/threshold")
def set_detection_threshold(body: dict, u: User = Depends(need("police"))):
    global _current_threshold
    val = float(body.get("threshold", DEFAULT_THRESHOLD))
    val = max(0.50, min(0.99, val))
    _current_threshold = round(val, 2)
    return {"ok": True, "threshold": _current_threshold}

@app.get("/api/detection/model-status")
def detect_status(u: User = Depends(user_dep)):
    d = detection.detector
    model_file = Path(d.model_path).name if d.model_path else "resqroute_accident_model - Copy.pt"
    return {
        "model_active": d.model_loaded,
        "model_name": f"{d.architecture.upper()} ({model_file})",
        "model_file": model_file,
        "model_path": d.model_path,
        "config_path": d.config_path,
        "architecture": d.architecture,
        "num_classes": d.num_classes,
        "class_names": d.class_names,
        "accident_class": d.class_names[d.accident_idx] if d.accident_idx < len(d.class_names) else "near_accident_event",
        "image_size": d.image_size,
        "normalization_mean": d.norm_mean,
        "normalization_std": d.norm_std,
        "task": d.task,
        "warning": d.warning,
        "validation_f1": d.validation_f1,
        "cooldown_s": d.cooldown_s,
    }


@app.post("/api/detection/reset")
def detect_reset(u: User = Depends(need())):
    detection.detector.reset()
    return {"ok": True}


@app.get("/api/camera/backend-snapshot")
def backend_snap(u: User = Depends(need())):
    try:
        return Response(detection.backend_snapshot(), media_type="image/jpeg")
    except Exception as e:
        raise HTTPException(503, f"Backend webcam unavailable: {e}")


@app.post("/api/demo/reset")
def demo_reset(u: User = Depends(need())):
    seed(reset=True)
    detection.detector.reset()
    emit({"type": "reset", "message": "Demo data was reset", "level": "info"})
    return {"ok": True}


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket, token: Optional[str] = None):
    auth_header = ws.headers.get("authorization")
    raw_tok = token or auth_header
    uid = parse_token(raw_tok)
    if not uid:
        await ws.close(code=1008, reason="Authentication required")
        return
    with SessionLocal() as db:
        u = db.get(User, uid)
        if not u:
            await ws.close(code=1008, reason="Authentication required")
            return
        meta = {
            "user_id": u.id,
            "role": u.role,
            "ambulance_id": u.ambulance_id,
            "hospital_id": u.hospital_id,
        }

    await manager.connect(ws, meta)
    try:
        await ws.send_json({"type": "hello", "message": "connected"})
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        manager.drop(ws)
    except Exception as exc:
        logger.debug("WebSocket error for user_id=%s: %s", meta.get("user_id"), exc)
        manager.drop(ws)


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    host = os.environ.get("HOST", "0.0.0.0")
    uvicorn.run("app.main:app", host=host, port=port, reload=False)
# ResQRoute AI - repository update (2026-12-31)
