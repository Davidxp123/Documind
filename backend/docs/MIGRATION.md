# DocuMind — Migration, Operations & Scaling Guide

## 1. Ephemeral Local Storage Migration Note
Previously, DocuMind stored sessions, document metadata, and chat messages in local SQLite (`backend/storage/sqlite/docmind.db`) as a silent fallback, and stored uploaded files in `backend/storage/docs/`.

- **Old local SQLite/Chroma/local-file data is NOT migrated.** Those stores were ephemeral on Render and wiped on every restart/deploy.
- All persistence now lives in **Supabase Postgres** (`sessions`, `documents`, `messages`), **Supabase Storage** (private bucket `documents`), and **Pinecone** (`docmind-index`, per-user namespaces `user_<user_id>`).
- Users simply sign in and re-upload any documents needed in new sessions.

---

## 2. Image & Scanned PDF OCR (`OCR_BACKEND`)
Render's native Python runtime does not include `tesseract-ocr` and `apt-get` is unavailable there.

- `OCR_BACKEND=auto` (default): uses `tesseract` if found on `PATH` (e.g., local dev or Docker), otherwise automatically falls back to **Gemini Vision** (`GEMINI_API_KEY`).
- If neither `tesseract` nor `GEMINI_API_KEY` is available, image documents are cleanly marked `status='failed'` with `"Image OCR is not available"` instead of hanging.
- **Want native Tesseract in production?** Deploy DocuMind on Render using a `Dockerfile` (`FROM python:3.11-slim` + `apt-get install -y tesseract-ocr`) instead of the native Python runtime.

---

## 3. Keep-Alive & Cold Starts (Render Free Tier)
Render's free web service spins down after ~15 minutes without inbound HTTP traffic.

1. **Primary mechanism (External Monitor):** Keep **UptimeRobot** pinging `https://<your-service>.onrender.com/health` (`GET` or `HEAD`) every **5 minutes**. An in-app ping cannot wake a service that is already asleep.
2. **Backup mechanism (In-app Self-Ping):** Set `KEEP_ALIVE_ENABLED=true` on Render. Every `KEEP_ALIVE_INTERVAL_SECONDS` (default `480`s + jitter), the app pings its public `RENDER_EXTERNAL_URL/health` via the shared `httpx.AsyncClient`. Keep `KEEP_ALIVE_ENABLED=false` locally.
3. **Honest limitations:** Free instances still restart on deploys, crashes, or Render maintenance, and are subject to monthly free instance-hour limits. For guaranteed zero cold starts and true multi-worker concurrency, upgrade to a paid always-on Render instance and set `KEEP_ALIVE_ENABLED=false`.

---

## 4. Production Start Command & Worker Sizing
**Render Start Command** (Root Directory = `backend`):
```bash
gunicorn app.main:app -k uvicorn.workers.UvicornWorker -w ${WEB_CONCURRENCY:-1} --timeout 120 --graceful-timeout 30 --keep-alive 75 -b 0.0.0.0:$PORT
```

- **512 MB Free Tier:** Keep `WEB_CONCURRENCY=1` and `DOC_WORKER_CONCURRENCY=1` with `RUN_EMBEDDED_WORKER=true` (each web worker loads its own `BAAI/bge-small-en-v1.5` ONNX model).
- **1–2 GB Paid Plan:** Raise `WEB_CONCURRENCY=2` and `DOC_WORKER_CONCURRENCY=2`.
- **Higher Scale:** Move document processing to a separate **Render Background Worker** service running `python -m app.worker`, and set `RUN_EMBEDDED_WORKER=false` on the web service.

---

## 5. Success Targets (Observability & Load Testing)
- **Upload stability:** 10+ concurrent uploads (≤ `MAX_UPLOAD_MB`) return `200`/`202` immediately without OOM (< 400 MB RSS) or 502 errors.
- **Health responsiveness:** `/health` (`GET` & `HEAD`) responds in `< 100 ms` (never blocked > 1 s even during heavy uploads/chats).
- **Chat latency:** Streaming chat p95 time-to-first-token `< 2.5 s` under normal load.
- **No stuck jobs:** No document stays in `queued`/`extracting`/`embedding`/`analyzing` longer than `DOC_PROCESS_TIMEOUT_SECONDS * 3` (stale-job recovery marks exhausted jobs `failed`).

---

## 6. Pre-Run Checklist for the Human (Do These BEFORE Running or Redeploying)

### A. Supabase (Dashboard)
1. Open **SQL Editor** → run the full updated `backend/schema.sql`. Confirm `sessions`, `documents`, `messages` appear under **Table Editor → public**.
2. **Storage** → create a **private** bucket named `documents` (or the name set in `SUPABASE_STORAGE_BUCKET`).
3. In **Project Settings → API**, confirm the URL, anon key, and service role key match your `.env` files.
4. Confirm the redirect URLs for Google login and password reset include both `http://localhost:3000` and your Render URL.

### B. Local Setup (Git Bash, from the repo root)
```bash
cd backend
python -m venv venv            # skip if it already exists
source venv/Scripts/activate
pip install -r requirements.txt
cp .env.example .env           # then fill in values; skip if .env already exists
python scripts/verify_supabase.py   # every check must say PASS
```
Frontend env stays as it is (`NEXT_PUBLIC_SUPABASE_URL`, `NEXT_PUBLIC_SUPABASE_ANON_KEY`).

### C. Local Test Run
```bash
cd backend
uvicorn app.main:app --reload          # backend (and embedded worker)
# in another Git Bash window:
cd frontend && npm install && npm run dev
```
Test: sign in → create session → upload a PDF, a small `.docx`, and an image → watch the timeline reach Ready (or a clear failed message) → chat → restart the backend → confirm sessions and chat history are still there.

### D. Single-Service Build Check
```bash
python build_frontend.py
cd backend && uvicorn app.main:app
```
Open `http://127.0.0.1:8000` and confirm the full app works served from FastAPI.

### E. Render (Dashboard)
1. Add/update env vars on the **Documind** service: existing keys + `SUPABASE_STORAGE_BUCKET=documents`, `ALLOWED_ORIGINS`, `KEEP_ALIVE_ENABLED=true`, `KEEP_ALIVE_INTERVAL_SECONDS=480`, `RUN_EMBEDDED_WORKER=true`, `DOC_WORKER_CONCURRENCY=1`, `WEB_CONCURRENCY=1`, `MAX_UPLOAD_MB=10`, `OCR_BACKEND=auto`, `ADMIN_TOKEN`, `LOG_LEVEL=INFO`.
2. Set the **Start Command** to the `gunicorn` command in Section 4 (Root Directory stays `backend`).
3. Push to GitHub → let Render redeploy → check logs for: startup time, `Active stores:` line, schema check OK, embedding model loaded, keep-alive enabled.
4. Open `/ready` (should be 200) and `/health` (should be instant).

### F. Keep-Alive
1. UptimeRobot: monitor on `https://<your-service>.onrender.com/health`, interval **5 minutes**, confirm it shows Up.
2. Watch Render logs for ~30 minutes: self-ping lines appear about every 8 minutes and the service never sleeps.

### G. Load Test Before Real Users
```bash
pip install -r requirements-dev.txt
cd backend/tests/load
locust -f locustfile.py --host https://<your-service>.onrender.com
```
Start with 10 users, then 25, then 50. Watch Render's memory graph and `GET /api/v1/admin/metrics` (`X-Admin-Token: <ADMIN_TOKEN>`).

### H. Upgrade Decision
If you need zero cold starts and real concurrency, move to a paid always-on Render instance (more RAM), then raise `WEB_CONCURRENCY` and `DOC_WORKER_CONCURRENCY` gradually; later, split the worker into its own Render Background Worker running `python -m app.worker` with `RUN_EMBEDDED_WORKER=false` on the web service.
