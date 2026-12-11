# DocuMind — Phase 0 Codebase Audit

**Date:** 2026-12-11  
**Scope:** Full-stack audit of `backend/` (FastAPI) and `frontend/` (Next.js) prior to scalability, stability, and speed overhaul.

---

## 1. Local Disk Touchpoints (`backend/storage` & Temp Files)

| Component / File | Path / Usage | Notes |
|---|---|---|
| `backend/app/core/config.py` | `STORAGE_DIR`, `DOCS_DIR` (`storage/docs`), `CHROMA_DIR` (`storage/chroma_db`), `SQLITE_URL` (`storage/sqlite/docmind.db`) | All default to ephemeral `backend/storage/`. |
| `backend/app/main.py` | `lifespan()` calls `os.makedirs` on `DOCS_DIR`, `CHROMA_DIR`, `storage/sqlite` | Creates local persistent-style directories on startup. |
| `backend/app/services/supabase_db.py` | `_get_sqlite_conn()` opens/creates `storage/sqlite/docmind.db` | Silently used as fallback on every Supabase exception. |
| `backend/app/api/v1/endpoints/documents.py` | `upload_document` writes `storage/docs/{doc_id}.{ext}`; `retry_document_processing`, `delete_document`, `workspace_query` read/delete from `storage/docs/` | Uploaded files are never pushed to Supabase Storage; lost on Render restart. |
| `backend/app/api/v1/endpoints/workspaces.py` | `delete_workspace_session` deletes files in `storage/docs/` | Local-disk cleanup only. |
| `backend/app/services/document_processor.py` | PDF OCR fallback writes `f"{file_path}_p{page_num}.png"` | Deleted inside `try` block only (leaked on exception). |
| `backend/app/services/pinecone_store.py` | `cache_dir = os.path.join(settings.STORAGE_DIR, "fastembed_cache")` | Caches `BAAI/bge-small-en-v1.5` ONNX weights on local disk. |

---

## 2. Database, Vector Store & Supabase Usage

| Store | Where Used | Tables / Indexes |
|---|---|---|
| **SQLAlchemy + `aiosqlite`** | `app/core/database.py` (`init_db()`, `get_db()`), `app/models/db_models.py` | `workspaces`, `sessions`, `documents`, `chat_messages`. `init_db()` runs at startup in `main.py`, though endpoints no longer inject `get_db`. |
| **Raw `sqlite3`** | `app/services/supabase_db.py` (`_get_sqlite_conn()`) | `sessions`, `documents`, `chat_messages` in `docmind.db`. |
| **Chroma** | `app/core/config.py` (`CHROMA_DIR`), `app/main.py` (`os.makedirs`) | Directory created at startup, no `chromadb` imports remain in `app/`. |
| **Supabase REST (`supabase-py`)** | `app/core/supabase_client.py`, `app/services/supabase_db.py` | `public.sessions`, `public.documents`, `public.messages` via `supabase_admin` (service role key). |
| **Supabase Auth** | `app/core/auth.py` | `GET {SUPABASE_URL}/auth/v1/user` via `httpx.AsyncClient` on every authenticated request. |
| **Pinecone** | `app/services/pinecone_store.py` | Index `docmind-index` (384-dim, cosine, `BAAI/bge-small-en-v1.5`). Currently uses `workspace_id="default"` metadata filter without per-user namespaces. |

---

## 3. Blocking Calls Inside `async def` Endpoints

Every route handler in `documents.py` and `workspaces.py` is `async def`, yet performs synchronous blocking I/O and CPU work directly on the asyncio event loop:

1. **`upload_document` (`documents.py`)**:
   - `open(file_path, "wb").write(content)` (sync disk write).
   - `SupabaseDBService.create_document(...)` (sync `supabase-py` HTTP call + sync `sqlite3`).
2. **`process_document_background` (`documents.py`)**:
   - Registered on FastAPI `BackgroundTasks` as an `async def` function, but executes **100% synchronous** code with zero `await` or `asyncio.to_thread`:
     - `SupabaseDBService.update_document(...)`
     - `DocumentProcessor.extract_text_and_chunks(...)` (PyMuPDF, `pytesseract`, `python-docx`, `pandas`/`openpyxl`, `python-pptx`)
     - `vector_store.add_document_chunks(...)` (fastembed ONNX inference + Pinecone HTTP upsert)
     - `rag_service.generate_document_insights(...)` (sync `Groq` SDK HTTP call)
   - **Impact:** Blocks the entire event loop (including `/health`, chat, and other uploads) for the entire processing duration.
3. **`workspace_query` (`documents.py`)**:
   - Sync `SupabaseDBService.get_session`, `list_session_documents`, `create_message`.
   - Sync `DocumentProcessor.extract_text_and_chunks` for filename-targeted docs or fallback.
   - Sync `vector_store.query` (fastembed embedding + Pinecone HTTP query).
   - Sync `rag_service.generate_query_answer` (`Groq` SDK HTTP call).
4. **All other CRUD endpoints (`documents.py`, `workspaces.py`)**:
   - Sync `SupabaseDBService.*`, sync `vector_store.delete_document_chunks`, sync `os.remove`.
5. **Auth (`core/auth.py`)**:
   - Creates a new `httpx.AsyncClient` per request and hits Supabase `/auth/v1/user` on every API call (no JWKS caching).

---

## 4. Memory Spikes & Whole-File Loads

- `documents.py:103`: `content = await file.read()` reads the entire upload into RAM before writing to disk. No `Content-Length` or streaming byte limit.
- `document_processor.py`:
  - **PDF**: Iterates pages, but accumulates all page texts in `pages_content` and all chunks in `chunks`. No `MAX_PAGES` cap.
  - **DOCX**: Loads entire `.docx`, builds `text_blocks`, joins into one `full_text` string, then splits into `chunks`.
  - **XLSX/CSV**: Loads entire sheets into `pandas.DataFrame`s.
  - **HTML/TXT**: `f.read()` reads entire file into memory.
- `documents.py:52`: `full_text = "\n".join([p["text"] for p in pages])` duplicates the full document text in memory.
- `pinecone_store.py:50-69`: Embeds **all** chunks at once (`self._embed(documents)`) and builds a full `vectors` list in memory before batching `upsert` in 100s.

---

## 5. Embedding Model Loading

- `backend/app/services/pinecone_store.py:21`: `TextEmbedding(model_name="BAAI/bge-small-en-v1.5", cache_dir=cache_dir)` is instantiated at **module import time** (`pinecone_store = PineconeStore()` at line 115), rather than during FastAPI `lifespan` startup.

---

## 6. Why `.docx` (and Other) Uploads Loop Forever in Processing

1. **Event-loop blocking + OOM / Crash:** `process_document_background` runs synchronously inside the web process without memory bounds or timeouts. A ~2 MB `.docx` or multi-page PDF on Render's 512 MB free tier can trigger OOM or worker timeout/restart while `status == "processing"`.
2. **No stale-job recovery:** Because `status` was set to `"processing"` in DB and there is no `locked_at` / `attempts` / startup recovery, any interrupted job stays `"processing"` forever.
3. **Frontend polling & status mismatch (`WorkspaceClient.tsx`):**
   - `pollDocumentStatus` (lines 364–414) polls every 1.5s and stops when `doc.status === 'completed' || doc.status.startsWith('failed') || count >= 25` (37.5s).
   - If `count >= 25` is reached while the doc is still `"processing"`, the timeline UI jumps to stage 5 ("Ready"), while the document card badge (`doc.status !== 'completed'`) stays stuck on `"Processing"` forever and `handleSend` (line 420) blocks chat with *"One or more documents are still processing"*.
   - Also, `pollDocumentStatus` hardcodes `status === 'processing'` and `status === 'completed'`, rather than distinct backend stages (`queued`, `extracting`, `embedding`, `analyzing`, `ready`, `failed`).

---

## 7. Why Supabase REST Calls Return 404 While Auth Returns 200

- Auth calls `GET {SUPABASE_URL}/auth/v1/user` (Supabase Auth service, always provisioned).
- Data calls go to PostgREST `/rest/v1/sessions`, `/rest/v1/documents`, `/rest/v1/messages`.
- PostgREST returns **404** when those tables do not exist in the `public` schema of the Supabase project (or PostgREST's schema cache has not been reloaded).
- Because `SupabaseDBService` wraps every Supabase call in `try ... except Exception:` and silently falls back to local SQLite (`_get_sqlite_conn()`), the 404s are hidden locally and all data is written to ephemeral `docmind.db`, vanishing on every Render restart/deploy.
- Additionally, `backend/schema.sql` is out of sync with the target persistence & worker needs:
  - `documents` lacks `user_id`, `size_bytes`, `storage_path`, `error`, `page_count`, `chunk_count`, `summary`, `keywords`, `attempts`, `locked_by`, `locked_at`, `updated_at`.
  - `messages` lacks `user_id`.
  - `sessions` uses `name` (which the frontend `WorkspaceClient.tsx` expects as `session.name` — must be preserved or mapped).

---

## 8. Current Startup, CORS, `/health`, Keep-Alive

- **Startup (`main.py`):** Already uses `@asynccontextmanager async def lifespan(app: FastAPI)`. Creates `storage/` subdirs, calls `await init_db()` (SQLite), and starts `keepalive_worker` if `RENDER_EXTERNAL_URL` is set (default 600s, using `urllib.request` in `to_thread`).
- **CORS (`main.py:82-88`):** `allow_origins=["*"]`, `allow_credentials=True` (unsafe wildcard).
- **`/health` (`main.py:91-94`):** `GET` and `HEAD`, returns `{"status": "ok"}`, no DB/external calls. No `/ready` endpoint exists yet.

---

## 9. Frontend API Contracts (Must Remain Backward-Compatible)

All frontend API calls live in `frontend/src/app/workspace/[workspaceId]/WorkspaceClient.tsx` using `API_BASE = process.env.NEXT_PUBLIC_API_URL ?? '/api'`:

| Method & Path | Request | Response Shape Expected by Frontend |
|---|---|---|
| `GET /api/workspaces/{workspaceId}/sessions` | — | `Array<{ id, name, workspace_id?, created_at?, updated_at? }>` |
| `POST /api/workspaces/{workspaceId}/sessions` | `{ name }` | `{ id, name, workspace_id?, created_at?, updated_at? }` |
| `PATCH /api/workspaces/{workspaceId}/sessions/{sessionId}` | `{ name }` | `{ id, name, ... }` |
| `DELETE /api/workspaces/{workspaceId}/sessions/{sessionId}` | — | `{ message }` |
| `GET /api/documents/session/{sessionId}/documents` | — | `Array<{ id, session_id, workspace_id, filename, file_type, file_size, status, page_count, summary, keywords, timeline, entities, metadata, created_at }>` |
| `GET /api/documents/session/{sessionId}/messages` | — | `Array<{ id, session_id, role, content, sources, citations, created_at, timestamp }>` |
| `POST /api/documents/upload` | `FormData(workspace_id, session_id, file)` | `{ message, doc: DocumentResponse }` |
| `POST /api/documents/{docId}/retry` | — | `{ message, status }` |
| `PATCH /api/documents/{docId}/rename` | `{ filename }` | `DocumentResponse` |
| `DELETE /api/documents/{docId}` | — | `{ message }` |
| `POST /api/documents/query` | `{ workspace_id, session_id, query, doc_ids }` | `{ answer, results: { documents, metadatas } }` |

**Note on `sessions.name` vs `sessions.title`:** The frontend reads `session.name` everywhere. Keeping `name` in `public.sessions` (or mapping `title` ↔ `name` cleanly) avoids breaking the frontend. Keeping `name` in `schema.sql` (with `title` not needed, or `name text not null default 'New Session'`) is cleanest and 100% compatible with existing queries.
