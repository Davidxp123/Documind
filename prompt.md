# DocuMind — Scalability, Stability & Speed Overhaul

You are working on **DocuMind**, a full-stack RAG app (Next.js frontend + FastAPI backend, Supabase Auth + Postgres, Pinecone vectors, Gemini/Groq LLMs). It is deployed on **Render** as a **single service** (Root Directory = `backend`; FastAPI serves the built Next.js frontend produced by `build_frontend.py`).

**Goal:** make the system efficient, fast and smooth, and able to serve many users in parallel (uploads + chat at the same time) without crashing, losing data, or going to sleep. Fix the specific problems listed below in the order given.

---

## 0. NON-NEGOTIABLE GROUND RULES

1. **The UI must stay exactly the same.** No changes to styling, theme, glassmorphism, layout, animation/background video, copy, icons, spacing or components' look. Frontend edits are allowed ONLY for behavior (API calls, polling, error handling, auth token handling) and must render through the existing components and classes. If a change cannot be done without altering the look, do not do it and flag it in your final report.
2. **Do not break what works today:** Supabase login (Google + email/password), forgot/reset password flow, session create/rename/delete, document upload/remove/delete, processing timeline (Upload Complete → Extraction → Embedding → Analysis → Ready), chat panel, insights/keywords panel, document library, responsiveness.
3. **Keep the single-service deployment model** (backend serves the built frontend; `build_frontend.py` keeps working; `next.config.mjs` rewrite `/api/:path*` → backend `/api/v1/:path*` keeps working locally).
4. **Some items below may already be partially implemented** (e.g. fastembed swap, `sqlalchemy[asyncio]`, single-service build, UptimeRobot on `/health`). Inspect the code first, reuse what exists, and do not redo or duplicate it.
5. **Dev machine is Windows with Git Bash.** Any commands you write or document must work in Git Bash (e.g. `source venv/Scripts/activate`). Gunicorn does not run on Windows, so local dev uses `uvicorn`; production (Render/Linux) may use gunicorn.
6. **Target environments:** the app must still boot and work on the Render **free** plan (512 MB RAM, ephemeral disk) and must be ready to scale on a paid plan (more RAM, more workers, separate worker service) by changing env vars only, not code.
7. **No secrets in code or in git.** All keys come from env vars. Provide/refresh `backend/.env.example` listing every variable (names only).
8. Work **step by step**: finish and verify one section before starting the next. After each section, run the app locally and confirm nothing regressed.

---

## 1. PHASE 0 — AUDIT FIRST (no code changes yet)

Read the backend and frontend and write `backend/docs/AUDIT.md` containing:

- Every place that touches local disk: `backend/storage` (SQLite, Chroma, uploaded docs), temp files.
- Every place using SQLite, Chroma, or Supabase REST/SQLAlchemy, and which tables are used.
- Every **blocking** call inside `async def` endpoints (sync HTTP clients, sync Pinecone/Supabase/LLM SDK calls, file I/O, parsing, embeddings, OCR).
- Where a whole file is read into memory (`await file.read()`, `.read()`, loading entire docx/pdf, loading all pages as images, building one giant list of chunks/embeddings).
- Where the embedding model is loaded (startup vs per-request).
- Why `.docx` uploads loop forever in Processing (find the exact code path where status is never set to `failed`/`ready`).
- Why every Supabase REST call to `sessions`, `documents`, `messages` returns 404 while auth returns 200.
- Current startup logic (`@app.on_event("startup")`: storage dirs, `init_db`), CORS config, `/health` implementation, existing keep-alive logic if any.
- The exact API routes the frontend calls and the shapes of their responses (these contracts must stay backward compatible).

Then continue with the sections below. If the audit finds something that contradicts an assumption below, follow the audit and note the deviation in your final report.

---

## 2. SECTION A — FIX SUPABASE PERSISTENCE (the 404s) — DO THIS FIRST

**Problem:** Every Supabase REST call to `sessions`, `documents`, `messages` returns 404, so nothing persists and sessions vanish after restarts. 404 from PostgREST on a table path almost always means the table does not exist in the `public` schema of that Supabase project (or the schema cache was not reloaded).

Do the following:

1. Compare `backend/schema.sql` against what the code actually reads/writes. Update `schema.sql` so it is the single source of truth and is **idempotent** (`create table if not exists`, `create index if not exists`, `create or replace function`).
2. Use the reference schema below as a baseline (adapt names/columns to what the code already uses; do not rename columns the frontend depends on without updating all usages):

```sql
create extension if not exists "pgcrypto";

create table if not exists public.sessions (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  title text not null default 'New Session',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table if not exists public.documents (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  session_id uuid not null references public.sessions(id) on delete cascade,
  filename text not null,
  file_type text,
  size_bytes bigint,
  storage_path text,                 -- path inside the Supabase Storage bucket
  status text not null default 'queued'
    check (status in ('queued','extracting','embedding','analyzing','ready','failed')),
  error text,
  page_count int,
  chunk_count int,
  summary text,
  keywords jsonb,
  attempts int not null default 0,
  locked_by text,
  locked_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table if not exists public.messages (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  session_id uuid not null references public.sessions(id) on delete cascade,
  role text not null check (role in ('user','assistant')),
  content text not null,
  sources jsonb,
  created_at timestamptz not null default now()
);

create index if not exists idx_sessions_user_updated on public.sessions(user_id, updated_at desc);
create index if not exists idx_documents_user_session on public.documents(user_id, session_id);
create index if not exists idx_documents_status_created on public.documents(status, created_at);
create index if not exists idx_messages_session_created on public.messages(session_id, created_at);

-- Row Level Security (backend uses the service role which bypasses RLS,
-- but RLS protects direct access with the anon key)
alter table public.sessions  enable row level security;
alter table public.documents enable row level security;
alter table public.messages  enable row level security;

drop policy if exists "own sessions"  on public.sessions;
drop policy if exists "own documents" on public.documents;
drop policy if exists "own messages"  on public.messages;
create policy "own sessions"  on public.sessions  for all to authenticated using (auth.uid() = user_id) with check (auth.uid() = user_id);
create policy "own documents" on public.documents for all to authenticated using (auth.uid() = user_id) with check (auth.uid() = user_id);
create policy "own messages"  on public.messages  for all to authenticated using (auth.uid() = user_id) with check (auth.uid() = user_id);

-- Atomic job claim for the document processing worker (safe with many workers)
create or replace function public.claim_next_document_job(p_worker text, p_stale_after interval default '10 minutes')
returns setof public.documents
language plpgsql security definer set search_path = public as $$
begin
  return query
  update public.documents d
     set status = 'extracting', locked_by = p_worker, locked_at = now(),
         attempts = d.attempts + 1, updated_at = now()
   where d.id = (
     select id from public.documents
      where attempts < 3 and (
            status = 'queued'
         or (status in ('extracting','embedding','analyzing') and locked_at < now() - p_stale_after))
      order by created_at
      for update skip locked
      limit 1)
  returning d.*;
end $$;
revoke all on function public.claim_next_document_job(text, interval) from public, anon, authenticated;
grant execute on function public.claim_next_document_job(text, interval) to service_role;

notify pgrst, 'reload schema';
```

3. Make sure the backend uses the **service role key** server-side and **always filters by `user_id` taken from the verified JWT** (never from the request body/query) since the service role bypasses RLS.
4. Add a startup **schema self-check** (in the lifespan, see Section F): a lightweight query per table (`select id limit 1`). If a table is missing, log a clear, loud error naming the table and pointing to `schema.sql` (do not crash the whole app, but make `/ready` report not-ready).
5. Add `backend/scripts/verify_supabase.py` that checks: env vars present, each table reachable, storage bucket exists, RPC `claim_next_document_job` callable, and prints PASS/FAIL per check.
6. Confirm the frontend's calls to sessions/documents/messages go through the backend (not directly to Supabase REST with a wrong URL) and that sessions created now **survive a backend restart**.

---

## 3. SECTION B — MAKE THE BACKEND STATELESS (nothing important on local disk)

**Problem:** SQLite, Chroma and uploaded files live in `backend/storage`, which Render wipes on every restart/deploy, and which prevents running more than one instance.

1. **Relational data:** remove SQLite usage entirely. Sessions, messages, document metadata, processing status → Supabase Postgres only. Remove/neutralize `init_db()` for SQLite. If SQLAlchemy is used, point it at Supabase Postgres via the **pooled** connection string (async driver, e.g. `postgresql+asyncpg://`) with a small pool (`pool_size` ≈ 5, `max_overflow` ≈ 5, `pool_pre_ping=True`, `pool_recycle` ≈ 1800); otherwise use the Supabase client consistently. Pick whichever is least disruptive after the audit and apply it everywhere. If you add a new env var (e.g. `SUPABASE_DB_URL`), list it in `.env.example`.
2. **Vectors:** remove local Chroma. Use Pinecone only (index `docmind-index`, 384-dim, `BAAI/bge-small-en-v1.5` via fastembed — keep these exactly so existing vectors stay valid).
   - Use **one namespace per user** (e.g. `user_<user_id>`); store `document_id`, `session_id`, `filename`, `chunk_index`, `page` in metadata; filter by `session_id` (and optionally `document_id`) at query time.
   - Vector IDs must be deterministic: `<document_id>#<chunk_index>`.
   - Upsert in **batches of ~100** with retry + exponential backoff.
   - On document delete / session delete: delete that document's vectors by ID (list by ID prefix `<document_id>#` then delete by IDs — verify this against the installed Pinecone SDK; do not rely on delete-by-metadata-filter unless the index type supports it). Also delete the storage object and the DB row. Deletion must be idempotent.
3. **Files:** store uploads in a **private Supabase Storage bucket** (e.g. `documents`), path `<user_id>/<document_id>/<sanitized_filename>`. The DB row keeps `storage_path`. The worker downloads to a temp file (or streams) for processing and **deletes the temp file in a `finally` block**. Never rely on `backend/storage` persisting. Keep `backend/storage` only as scratch/temp and make sure it is created at startup if missing.
4. Add a startup log line stating which stores are active (Postgres / Pinecone / Supabase Storage) so misconfiguration is obvious.
5. Provide a one-off migration note (in `docs/MIGRATION.md`) explaining that old local SQLite/Chroma data is not migrated and users re-upload; do not attempt to preserve ephemeral data.

---

## 4. SECTION C — UPLOAD PIPELINE + BACKGROUND JOB QUEUE (fixes OOM, 502, "stuck at Processing", .docx infinite loop)

**Problem:** parsing, OCR, chunking and embedding run inside the web request/process. A ~2 MB Word file exceeded the 512 MB limit, caused a 502, and left the document stuck at Processing forever. Multiple simultaneous uploads would crash it.

### C1. Upload endpoint (fast and light)
- Validate **before** reading the body: extension allow-list, declared `Content-Length` against `MAX_UPLOAD_MB` (default 10, configurable), and per-user limits (`MAX_DOCS_PER_SESSION`, `MAX_DOCS_PER_USER`, configurable).
- **Stream** the upload to a temp file in small chunks (e.g. 1 MB) while counting bytes; abort with `413` if over the limit. Never `await file.read()` the whole file.
- Validate real file type via magic bytes (PDF `%PDF`, docx/xlsx/pptx are ZIP `PK`, images by header, text by decode attempt), not just extension/mime. Sanitize the filename (strip path separators, limit length).
- Upload the temp file to Supabase Storage, insert the `documents` row with `status='queued'`, delete the temp file, and **return immediately** (`202`/existing success shape) with the document id. The endpoint must never run extraction/embedding itself.
- Keep the existing response shape the frontend expects.

### C2. Status model (maps to the existing timeline — do NOT change the UI)
`queued` → shown as "Upload Complete", `extracting` → "Extraction", `embedding` → "Embedding", `analyzing` → "Analysis", `ready` → "Ready", `failed` → existing failure/error display. Write a small mapping function so the frontend's existing stage component receives exactly what it receives today. Add a `GET` status endpoint (or reuse the existing documents fetch) returning status, error message, and optionally progress.

### C3. Worker
- Create `backend/app/worker.py` with a job loop that calls the `claim_next_document_job` RPC (atomic, `skip locked`), processes one document, and updates `status` at each stage and `updated_at`.
- It must be runnable **two ways without code changes**: embedded in the web process (started from the lifespan when `RUN_EMBEDDED_WORKER=true`, default true for the single free service) **or** as a standalone process (`python -m app.worker`) for a future separate Render Background Worker service.
- Concurrency is controlled by `DOC_WORKER_CONCURRENCY` (default **1** on free/512 MB). Use an `asyncio.Semaphore`; CPU/blocking work runs in a thread (`asyncio.to_thread`) so the event loop (chat, health checks) stays responsive.
- Poll interval with backoff when idle (e.g. 2 s → up to 10 s), no busy loop, no DB hammering.
- **Stuck-job recovery:** on startup and periodically, jobs stuck in a processing state longer than the stale window are re-claimed by the RPC (max 3 attempts); after the 3rd failed attempt mark `failed` with a human-readable `error`. A document must **never** remain in Processing forever.
- Wrap every stage in try/except/finally: on any exception set `status='failed'` with a short user-safe error, log the full traceback, always clean temp files, and always release memory (delete big objects, `gc.collect()` after each document).
- Per-document **timeout** (`DOC_PROCESS_TIMEOUT_SECONDS`, default e.g. 300) so a pathological file can't hold the worker forever.
- Graceful shutdown: on SIGTERM finish or release the current job (reset to `queued` if it cannot finish) so nothing is lost on deploys.

### C4. Memory-safe processing (budget: stay well under 512 MB)
- PDF: iterate **page by page**, extract text, discard the page, never rasterize all pages at once; cap pages via `MAX_PAGES` (configurable) with a clear error if exceeded.
- DOCX: parse paragraphs/tables iteratively (python-docx), don't convert to huge intermediates; fix the infinite-loop bug found in the audit (every code path must end in `ready` or `failed`).
- Images/scans: OCR is isolated in the worker only. Tesseract is not installed on the Render native runtime and `apt-get` isn't available there, so implement `OCR_BACKEND` = `auto` | `tesseract` | `gemini` | `disabled`. `auto` checks `shutil.which("tesseract")`; if missing, fall back to **Gemini vision** for image OCR; if neither is possible, mark the document `failed` with a clear message ("Image OCR is not available") — never loop, never crash. Document in `MIGRATION.md` that Docker deployment is the route if native tesseract is wanted.
- Chunking: stream chunks; embed in **small batches** (e.g. 16–32 chunks) with fastembed, upsert each batch to Pinecone, then drop it. Do not hold all chunks + all embeddings in memory at once. Cap total chunks per document (`MAX_CHUNKS_PER_DOC`).
- Log process RSS (via `psutil`) at the start/end of each stage at INFO level so memory problems are visible in Render logs.
- The embedding model is loaded **once** (singleton), at startup, not per document/request. Only one worker thread may use it at a time if the library isn't thread-safe.
- The summary/keywords ("Analysis" stage) must work from bounded input (e.g. top chunks / truncated text), not the entire document text, to bound LLM token usage and memory.

### C5. Frontend behavior (no visual change)
- After upload, poll the document status with **adaptive backoff** (e.g. 1.5 s → 5 s), stop polling when `ready`/`failed`, stop when the component unmounts, and pause when the tab is hidden. Reuse the existing timeline component and data shape.
- Disable duplicate submissions while an upload is in flight. Show failures through the **existing** error UI/toasts.
- Handle `413` (too large), `429` (rate limited) and `503` using existing error display.

---

## 5. SECTION D — FAST, NON-BLOCKING CHAT PATH

1. Every route handler touching the network must be `async def` and use **async clients** (httpx.AsyncClient, async Supabase/SQLAlchemy, async/`to_thread`-wrapped Pinecone, Gemini, Groq calls). Any unavoidable sync SDK call must be wrapped in `asyncio.to_thread`. No blocking calls on the event loop. Use one shared `httpx.AsyncClient` (created in lifespan, closed on shutdown) with sane timeouts and connection limits.
2. Query embedding with fastembed runs via `asyncio.to_thread` using the preloaded singleton model.
3. **Streaming:** add a streaming chat endpoint (Server-Sent Events) that yields tokens as they are generated, plus keep the existing non-streaming endpoint working. On the frontend, consume the stream **only if** it can render progressively inside the existing chat bubble with no style/layout changes; otherwise leave the frontend on the non-streaming endpoint and mention it in the final report. Save the full assistant message to `messages` when generation completes (and on client disconnect, save what was produced or skip cleanly).
4. **Protect providers and the server:**
   - Global `asyncio.Semaphore` for concurrent LLM calls (`MAX_CONCURRENT_LLM_CALLS`, configurable) and for Pinecone queries.
   - Explicit **timeouts** on every external call, **retries with exponential backoff + jitter** for transient errors (429/5xx), no retry on 4xx.
   - **Provider fallback:** if Gemini fails or times out, fall back to Groq (and vice-versa if that is how it is currently configured), with a clear error only if both fail.
   - **Per-user rate limiting** (e.g. `CHAT_RATE_LIMIT_PER_MIN`, `UPLOAD_RATE_LIMIT_PER_HOUR`; in-memory sliding window is fine for one instance, written so it can move to Redis later). Return `429` with `Retry-After`.
   - Bound context: top-k retrieval (`TOP_K`, default small), truncate chat history to the last N turns / token budget before sending to the LLM, and cap max output tokens.
5. Keep the existing answer-quality behavior (grounded answers, bullet formatting when asked, separate handling of multi-part questions). Do not regress any prompt logic; if you move it, move it unchanged.
6. Do not make a user wait on anything non-essential: persist messages and update `sessions.updated_at` without blocking the stream's first byte where possible.

---

## 6. SECTION E — HEARTBEAT / KEEP-ALIVE (no more 1–2 minute cold starts)

**Problem:** Render's free tier spins the service down after ~15 minutes without inbound traffic, and the next request waits 1–2 minutes. We want the service awake all the time.

Implement a layered approach:

1. **`/health` endpoint:** `GET` **and `HEAD`** (`@app.api_route("/health", methods=["GET","HEAD"])`) — UptimeRobot may use HEAD. It must be instant, with **no** DB / Supabase / Pinecone / LLM calls and no auth. Returns `{"status":"ok"}`. Also exclude it from request logging noise (or log at DEBUG).
2. **`/ready` endpoint:** returns 200 only when startup finished (embedding model loaded, schema check passed, required env vars present); otherwise 503 with a JSON list of what's missing. Used for diagnostics, not for the keep-alive ping.
3. **In-app self-ping (backup keep-alive):** a background asyncio task started in the lifespan that, every `KEEP_ALIVE_INTERVAL_SECONDS` (default **480**, i.e. 8 min — must be < 15 min) plus small random jitter, sends `GET <KEEP_ALIVE_URL>/health` using the shared httpx client with a short timeout. URL comes from `KEEP_ALIVE_URL`, falling back to Render's `RENDER_EXTERNAL_URL`. Enabled only if `KEEP_ALIVE_ENABLED=true` and a URL is available (so it's off locally). It must hit the **public URL** so the request goes through Render's router and counts as inbound traffic. Never let a ping failure crash the app: catch, log at WARNING with a counter, continue. Cancel the task cleanly on shutdown. No DB involvement.
4. **External monitor (primary):** keep the UptimeRobot monitor on `/health` at a **5-minute** interval. Document in `MIGRATION.md` that the in-app ping can't wake a service that is already asleep, so the external monitor is the primary mechanism and the in-app ping is a backup.
5. **Warm start:** load the embedding model, create HTTP clients and DB pool, and run the schema check during startup so the **first real user request is not slow**. Log total startup time.
6. Document honestly in `MIGRATION.md`: free instances still restart on deploys/crashes/maintenance and have monthly instance-hour limits; the reliable fix for no cold starts is a paid always-on instance. The code must work unchanged when the plan is upgraded (heartbeat can then be disabled via `KEEP_ALIVE_ENABLED=false`).

---

## 7. SECTION F — SERVER STARTUP, CONFIG & CONCURRENCY

1. Replace deprecated `@app.on_event("startup"/"shutdown")` with a FastAPI **lifespan** context manager that: creates temp dirs, validates env vars, loads the embedding model, creates shared clients/pools, runs the schema check, starts the embedded worker (if enabled) and keep-alive task, and on shutdown cancels tasks, drains/releases jobs, and closes clients/pools.
2. Centralize configuration in `config.py` with typed defaults and env overrides for every tunable introduced above (`MAX_UPLOAD_MB`, `MAX_PAGES`, `MAX_CHUNKS_PER_DOC`, `DOC_WORKER_CONCURRENCY`, `DOC_PROCESS_TIMEOUT_SECONDS`, `RUN_EMBEDDED_WORKER`, `MAX_CONCURRENT_LLM_CALLS`, `TOP_K`, rate limits, `KEEP_ALIVE_*`, `OCR_BACKEND`, `WEB_CONCURRENCY`, `LOG_LEVEL`, `ALLOWED_ORIGINS`). Existing keys (`GEMINI_API_KEY`, `GROQ_API_KEY`, `PINECONE_API_KEY`, `PINECONE_INDEX_NAME`, Supabase URL + service role key) remain as they are.
3. **Production start command** for Render (document it, and put it in `render.yaml` or the docs): 
   `gunicorn app.main:app -k uvicorn.workers.UvicornWorker -w ${WEB_CONCURRENCY:-1} --timeout 120 --graceful-timeout 30 --keep-alive 75 -b 0.0.0.0:$PORT`
   Default **1 worker on 512 MB** (each worker loads its own embedding model); document sizing guidance: ~2 workers on 1–2 GB, more on larger plans. Add `gunicorn` to requirements. Local dev stays `uvicorn app.main:app --reload`.
4. **CORS:** replace allow-all with `ALLOWED_ORIGINS` (default: the service's own URL + `http://localhost:3000`); since the frontend is served by the same service, same-origin requests work regardless.
5. Add `GZipMiddleware` (skip SSE streaming responses), a request-ID middleware (adds `X-Request-ID`, included in logs), request logging with duration, and global exception handlers that return clean JSON errors (never leak stack traces to clients, always log them).
6. Add a request **body size limit** for non-upload routes and keep upload size enforcement from C1.
7. Make sure static frontend serving (built Next.js) has proper cache headers for hashed assets (`/_next/static/*` long-lived immutable) and `no-cache` for HTML, so repeat visits are fast without stale pages.
8. Structured logging (JSON or consistent key=value) with levels from `LOG_LEVEL`.

---

## 8. SECTION G — AUTH & DATA ISOLATION (needed once many users share the system)

1. Every non-public endpoint verifies the Supabase JWT (signature/expiry via Supabase JWKS or the project JWT secret as already configured) and derives `user_id` from it. Never trust a `user_id` from the client.
2. Every query/delete/read of sessions, documents, messages, storage objects and Pinecone vectors is scoped by that `user_id` (and a session/document the user doesn't own returns 404).
3. Pinecone queries always include the user's namespace; storage paths always start with the user's id; signed URLs (if used) are short-lived.
4. Cache JWT key material (JWKS) in memory with a TTL so auth doesn't add a network call per request.
5. Confirm token refresh still works in the frontend and an expired token yields a clean 401 handled by the existing auth flow.

---

## 9. SECTION H — PERFORMANCE & EFFICIENCY POLISH

- Use database indexes from Section A; list endpoints must be **paginated** and select only needed columns (sessions list, documents list, messages with `limit` + cursor/`before`).
- Avoid N+1 queries; batch where possible.
- Small in-memory TTL cache for hot, rarely-changing reads (e.g. a user's document list for a session while processing) — must be invalidated on writes; optional and safe to skip if risky.
- Reuse connections (shared httpx client, pooled DB, single Pinecone index handle).
- Pinecone query uses `top_k` + metadata filter and returns only needed metadata.
- Debounce/limit frontend polling and avoid refetch storms (no polling when tab hidden, one poller per document list).
- Delete temp files and large objects promptly; call `gc.collect()` after each document.

---

## 10. SECTION I — OBSERVABILITY & LOAD TESTING

1. Add `GET /api/v1/admin/metrics` (or `/metrics`) protected by an `ADMIN_TOKEN` env var, returning: queue depth (queued/processing counts), worker concurrency, in-flight LLM calls, process RSS, uptime, keep-alive success/failure counters, last heartbeat time.
2. Add `backend/tests/load/locustfile.py` (Locust) simulating: login token reuse, create session, upload a small PDF, poll until ready, send 3–5 chat messages, delete session. Parameterize host, user count, spawn rate, and test credentials via env vars. Add `locust` to a **dev-only** requirements file, not production requirements.
3. Add basic automated tests (pytest) for: upload validation (size/type/magic bytes), status mapping, job claim + stale recovery logic (mock), rate limiter, `/health` GET+HEAD, `/ready`.
4. Define success targets in `docs/MIGRATION.md`: no OOM or 502 with N concurrent uploads of ≤ the max size; chat p95 first-token latency under a stated threshold; no document stuck > `DOC_PROCESS_TIMEOUT_SECONDS`×3; no request blocks `/health` for more than ~1 s.

---

## 11. DEFINITION OF DONE (verify each, then report)

- [ ] UI visually identical (no CSS/markup/style changes; only behavior code touched on the frontend).
- [ ] Sessions, messages, documents persist in Supabase and **survive a backend restart**; no Supabase 404s in logs.
- [ ] No SQLite, no local Chroma, no reliance on `backend/storage` persistence.
- [ ] Upload returns immediately; processing happens in the worker; statuses drive the existing timeline; failures show as `failed` with a message; **no document stays in Processing forever** (including `.docx` and images).
- [ ] A ~2 MB Word file and a multi-page PDF process without exceeding ~400 MB RSS (log it).
- [ ] 10+ simultaneous uploads and chats do not crash the service or block `/health`.
- [ ] Chat is async, rate-limited, timeout-protected, with provider fallback (and streaming where it fits the existing UI without visual change).
- [ ] `/health` (GET+HEAD) instant and DB-free; `/ready` accurate; self-ping task works on Render and is off locally; startup is warm (model preloaded).
- [ ] Lifespan replaces `on_event`; graceful shutdown works; CORS restricted; errors are clean JSON.
- [ ] Data isolation verified: user A cannot read/delete user B's session, document, vectors or files.
- [ ] `.env.example`, `docs/AUDIT.md`, `docs/MIGRATION.md`, `schema.sql`, `verify_supabase.py`, Locust file and tests delivered.
- [ ] `build_frontend.py` and the single-service flow still work locally end to end.

## 12. FINAL REPORT FORMAT (what you must send back)

1. A list of every file created/changed/deleted, grouped by section A–I.
2. Every new/changed environment variable, with default and purpose.
3. Anything you could not do or intentionally skipped (especially anything blocked by the "UI must stay identical" rule) and why.
4. Known limitations and recommended next improvements.
5. The **pre-run checklist below**, updated to reflect anything new you added.

---

## 13. PRE-RUN CHECKLIST FOR THE HUMAN (do these BEFORE running or redeploying)

Include this section, updated and accurate, in `docs/MIGRATION.md` and repeat it in your final report.

**A. Supabase (dashboard)**
1. Open **SQL Editor** → run the full updated `backend/schema.sql`. Confirm `sessions`, `documents`, `messages` appear under **Table Editor → public**.
2. **Storage** → create a **private** bucket named `documents` (or the name set in env, e.g. `SUPABASE_STORAGE_BUCKET`).
3. In **Project Settings → API**, confirm the URL, anon key and service role key match your `.env` files. If a direct Postgres connection string is required (`SUPABASE_DB_URL`), copy the **pooled** connection string from **Project Settings → Database**.
4. Confirm the redirect URLs for Google login and password reset include both `http://localhost:3000` and your Render URL.

**B. Local setup (Git Bash, from the repo root)**
```bash
cd backend
python -m venv venv            # skip if it already exists
source venv/Scripts/activate
pip install -r requirements.txt
cp .env.example .env           # then fill in values; skip if .env already exists
python scripts/verify_supabase.py   # every check must say PASS
```
Frontend env stays as it is (`NEXT_PUBLIC_SUPABASE_URL`, `NEXT_PUBLIC_SUPABASE_ANON_KEY`).

**C. Local test run**
```bash
cd backend
uvicorn app.main:app --reload          # backend (and embedded worker)
# in another Git Bash window:
cd frontend && npm install && npm run dev
```
Test: sign in → create session → upload a PDF, a small `.docx`, and an image → watch the timeline reach Ready (or a clear failed message) → chat → restart the backend → confirm sessions and chat history are still there.

**D. Single-service build check**
```bash
cd backend && python build_frontend.py
uvicorn app.main:app
```
Open `http://127.0.0.1:8000` and confirm the full app works served from FastAPI.

**E. Render (dashboard)**
1. Add/update env vars on the **Documind** service: existing keys + any new ones (`SUPABASE_DB_URL` if used, `SUPABASE_STORAGE_BUCKET`, `ALLOWED_ORIGINS`, `KEEP_ALIVE_ENABLED=true`, `KEEP_ALIVE_INTERVAL_SECONDS=480`, `RUN_EMBEDDED_WORKER=true`, `DOC_WORKER_CONCURRENCY=1`, `WEB_CONCURRENCY=1`, `MAX_UPLOAD_MB`, `OCR_BACKEND=auto`, `ADMIN_TOKEN`, `LOG_LEVEL=INFO`).
2. Set the **Start Command** to the gunicorn command from Section F (Root Directory stays `backend`).
3. Push to GitHub → let Render redeploy → check logs for: startup time, "stores active" line, schema check OK, embedding model loaded, keep-alive enabled.
4. Open `/ready` (should be 200) and `/health` (should be instant).

**F. Keep-alive**
1. UptimeRobot: monitor on `https://<your-service>.onrender.com/health`, interval **5 minutes**, confirm it shows Up.
2. Watch Render logs for ~30 minutes: the self-ping lines appear about every 8 minutes and the service never sleeps.

**G. Load test before real users**
```bash
pip install -r requirements-dev.txt
cd backend/tests/load
locust -f locustfile.py --host https://<your-service>.onrender.com
```
Start with 10 users, then 25, then 50. Watch Render's memory graph and the metrics endpoint. If memory approaches the limit or latency climbs, lower `DOC_WORKER_CONCURRENCY`/`MAX_UPLOAD_MB` or upgrade the instance.

**H. Upgrade decision**
If you need zero cold starts and real concurrency, move to a paid always-on Render instance (more RAM), then raise `WEB_CONCURRENCY` and `DOC_WORKER_CONCURRENCY` gradually; later, split the worker into its own Render Background Worker running `python -m app.worker` with `RUN_EMBEDDED_WORKER=false` on the web service.