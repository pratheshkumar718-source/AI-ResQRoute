# ResQRoute AI — AI-Powered Accident Detection, Smart Ambulance Dispatch & Hospital Navigation

A locally runnable emergency response prototype built with **React + TypeScript + Vite + Tailwind + Leaflet** and **FastAPI + SQLAlchemy + SQLite/PostgreSQL + OpenCV + PyTorch (ResNet-18)**.

> **Prototype honesty notice** — Ambulance GPS, hospital bed counts, and phone numbers in the seeded dataset are simulated/demo data. Road routes use OpenStreetMap OSRM driving geometry when reachable, falling back to a local Dijkstra grid when offline. Every simulated evidence frame is watermarked `SIMULATED - NOT CAMERA FOOTAGE`, and detection outputs report both the **Decision score** and the **Raw model score** (or **Optical Motion Fallback** when weights are not loaded).

## Quick start (Windows)
Prerequisites: **Python 3.10+** (with "Add to PATH") and **Node.js 18+**.

1. Double-click **`run.bat`** (or run `./run.sh` on macOS/Linux).
2. It creates `backend/.venv`, installs dependencies, seeds the database, and launches the backend (`http://127.0.0.1:8000`) and frontend (`http://localhost:5173`).

### Manual start
```bash
cd backend
python -m venv .venv && .venv\Scripts\activate   # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
python -m app.seed
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000

cd frontend
npm install
npm run dev
```

## Demo logins
| Role | Username | Password |
|---|---|---|
| Admin / Dispatcher | `admin` | `admin123` |
| Traffic Police | `police1` | `police123` |
| Ambulance Driver (AMB-01…05) | `driver1`…`driver5` | `driver123` |
| Hospital Staff (hospital 1…3) | `hospital1`…`hospital3` | `hospital123` |
| Citizen Responder | `citizen1` | `citizen123` |

> Public registration (`/api/auth/register`) permits `citizen`, `driver`, `hospital`, and `police` roles only; `admin` registration is blocked.

## Security & Configuration
- **Tokens:** HMAC-SHA256 signed tokens (`v1.<payload>.<sig>`) with a 30-day expiry verified in constant time.
- **Secrets:** Set `RESQ_SECRET_SALT` in production (`RESQ_ENV=production`). In local development, if unset, a random secret is generated and persisted in `backend/data/.resq_secret` (gitignored).
- **Passwords:** Hashed with `bcrypt`. Legacy SHA-256 hashes are accepted once and automatically upgraded to `bcrypt` on login.
- **Uploads:** Default limits are `MAX_VIDEO_UPLOAD_MB=100` and `MAX_IMAGE_UPLOAD_MB=8`, validated by extension and MIME type; video/frame inference runs off the asyncio event loop.
- **Frontend Demo Mode:** Set `VITE_DEMO_MODE=true` only if you want the in-browser `mockEngine` instead of the FastAPI backend (shows a `DEMO MODE` banner). Otherwise failed API requests display an explicit error with a Retry button, and `401` responses return the user to Login.

## Detection & Evidence Transparency
- **Decision score vs. Raw model score:** `detection.py` evaluates frames using the `ResNet-18` model (`resqroute_accident_model.pt` / `resqroute_accident_model - Copy.pt` + `model_config.json`) when weights are present, or the optical motion heuristic fallback otherwise. Both the calibrated **Decision score** and uncalibrated **Raw model score** (`raw_model_probability`) plus `inference_source` are returned and displayed.
- **Evidence integrity:** Generated test/fill frames are watermarked `SIMULATED - NOT CAMERA FOOTAGE` and flagged `simulated: true`. Missing evidence files return an on-the-fly `"Evidence unavailable"` JPEG placeholder and are never written to disk.

## Tests
```bash
cd backend
python -m pytest -q
```
Covers auth (HMAC tokens, expiry/forgery rejection, admin self-registration block, bcrypt password upgrade), role/ownership restrictions (`police-corridor`, `timeout`, `/ws`), upload limits, simulated vs missing evidence behavior, detection score transparency, intelligent road-route dispatch, hospital filtering, and end-to-end workflow.

## Project layout
```text
backend/app/
  main.py              FastAPI endpoints, upload validation, WebSocket auth
  security.py          HMAC-SHA256 tokens, secret resolution, bcrypt hashing
  core.py              Dispatch ranking, hospital recommendation, WS manager, simulation
  routing.py           OSRM/GraphHopper road routing + local Dijkstra fallback
  detection.py         ResNet-18 / optical motion fallback, evidence watermarking
  gemini.py            Optional Gemini visual summary helper
  models.py            SQLAlchemy ORM models
  db.py                PostgreSQL / SQLite engine & schema compatibility
  seed.py              Initial fleet, hospital, camera, and user seeding
  model_download.py    Optional startup weights downloader
frontend/src/
  App.tsx              Role-based shell, DEMO MODE banner, error retry & mobile nav
  lib/api.ts           Strict HTTP client (VITE_DEMO_MODE-gated mock fallback)
  lib/store.tsx        Auth session, 401 redirect, authenticated WebSocket client
  components/          MapView, RouteHelpers, ui
  pages/               Home, Login, Overview, CameraPage, Incidents, LiveMap,
                       Ambulances, Driver, Hospitals, Tracking, HistoryPage, SettingsPage, CitizenDashboard
```
