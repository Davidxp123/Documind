<p align="center">
  <img src="gemini-svg.svg" alt="DocuMind — Chat with your documents. Grounded answers, cited sources, built to scale." width="100%" />
</p>
<!-- Glowing Cyber-Cyan Accent Divider -->
<p align="center">
  <img src="https://capsule-render.vercel.app/api?type=soft&height=4&color=0:090D16,25:6366F1,50:22D3EE,75:6366F1,100:090D16" width="100%" />
</p>

<!-- Terminal Typing Sub-header -->
<p align="center">
  <img src="https://readme-typing-svg.demolab.com/?font=JetBrains+Mono&weight=600&size=16&duration=3200&pause=700&color=38BDF8&center=true&vCenter=true&width=760&height=42&lines=Chat+with+your+documents+%E2%80%94+answers+you+can+verify;Every+claim+cites+the+exact+file%2C+page%2C+or+slide;Automatic+insights%3A+summaries%2C+keywords%2C+timelines%2C+entities;Distraction-free+workspace+%E2%80%94+accurate+answers+in+seconds" alt="DocuMind animated highlights" />
</p>
<div align="center">

# 
A RAG workspace that turns uploaded files into searchable knowledge, automatic insights and conversations that always point back to the source.

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![Next.js](https://img.shields.io/badge/Next.js-15-000000?logo=nextdotjs&logoColor=white)
![Supabase](https://img.shields.io/badge/Supabase-Auth%20%7C%20Postgres%20%7C%20Storage-3ECF8E?logo=supabase&logoColor=white)
![Pinecone](https://img.shields.io/badge/Pinecone-vector%20DB-000000)

[Features](#features) · [How it works](#how-it-works) · [Getting started](#getting-started) · [Configuration](#configuration) · [Deployment](#deployment)

</div>

<!-- ![DocuMind workspace](docs/screenshot.png) -->

---

## Why DocuMind

- **Answers you can verify.** Every response is generated only from your documents and cites the file and the page, slide or sheet it came from.
- **Instant uploads.** Files are accepted immediately and processed in the background, with a live status timeline.
- **Isolated by design.** Documents, vectors and conversations are scoped per user and per session.
- **Stateless and resilient.** No data lives on the server's disk, so restarts and redeploys lose nothing and the service can scale out.

## Features

- **Session workspaces:** create, rename and delete sessions to keep projects separate.
- **Multi-format ingestion:** PDF, DOCX, XLSX/CSV, PPTX, HTML, plain text and images.
- **OCR:** scanned pages and images via Tesseract, with a Gemini vision fallback.
- **Automatic insights:** summary, keywords, timeline and named entities for every document.
- **Streaming chat:** tokens arrive as they are generated, with persistent history.
- **Fault tolerance:** provider fallback, retries with backoff, per-user rate limits and stuck-job recovery.

---

## How it works

**Ingestion** runs in the background so uploads never block the API.

```mermaid
flowchart LR
    A([Upload]) --> B[Object storage<br/>Supabase Storage]
    B --> C[Job queue<br/>Postgres]
    C --> D[Worker<br/>extract, chunk, embed]
    D --> E[(Vector index<br/>Pinecone)]
    D --> F[(Status and insights<br/>Postgres)]

    classDef edge fill:#E8F0FE,stroke:#4285F4,color:#111
    classDef store fill:#E6F4EA,stroke:#34A853,color:#111
    classDef work fill:#F3E8FD,stroke:#9334E6,color:#111
    class A edge
    class B,E,F store
    class C,D work
```

**Query** retrieves only what is relevant, then generates a cited answer.

```mermaid
flowchart LR
    Q([Question]) --> R[Retrieve<br/>top-k chunks]
    R --> L[Generate<br/>Groq, Gemini fallback]
    L --> S([Streamed answer<br/>with citations])
    S --> H[(Chat history<br/>Postgres)]

    classDef edge fill:#E8F0FE,stroke:#4285F4,color:#111
    classDef store fill:#E6F4EA,stroke:#34A853,color:#111
    classDef work fill:#F3E8FD,stroke:#9334E6,color:#111
    class Q,S edge
    class H store
    class R,L work
```

The API and worker are stateless. Files, metadata and vectors live in managed services, and the worker claims jobs atomically so multiple workers can run safely.

### Design highlights

| Concern | Approach |
| --- | --- |
| **Responsiveness** | Uploads are streamed to storage and queued. Parsing and embedding never run in the request path. |
| **Memory safety** | Page-by-page parsing, batched embedding, size and page caps, and per-document timeouts. |
| **Reliability** | Atomic job claiming, attempt limits and stale-job recovery. Every document ends as `ready` or `failed`. |
| **Scalability** | The worker runs embedded or as a standalone service, switched by an environment variable. |
| **Availability** | Lightweight `/health` endpoint, in-app keep-alive and external uptime monitoring. |

---

## Tech Stack

| Layer | Technologies |
| --- | --- |
| **Frontend** | Next.js 15, React 19, TypeScript, Tailwind CSS, Zustand, TanStack Query |
| **Backend** | FastAPI (async), Gunicorn / Uvicorn, LangGraph |
| **Data** | Supabase Postgres, Storage and Auth, Pinecone serverless |
| **AI** | Groq, Gemini, `fastembed` with `BAAI/bge-small-en-v1.5` (384-dim) |
| **Parsing** | PyMuPDF, python-docx, pandas, python-pptx, BeautifulSoup, Tesseract |

---

## Getting Started

**Prerequisites:** Python 3.12, Node.js 18+, a Supabase project, a Pinecone serverless index (`docmind-index`, 384 dimensions, cosine) and a Groq API key.

1. **Prepare Supabase.** Run `backend/schema.sql` in the SQL editor and create a private storage bucket named `documents`.
2. **Configure.** Copy `backend/.env.example` to `backend/.env` and fill in your keys. Add the Supabase URL and anon key to the frontend environment.
3. **Verify.** Run `backend/scripts/verify_supabase.py`. Every check should pass.
4. **Run.** Start the FastAPI backend and the Next.js frontend. For a production-style setup, build the frontend into the backend with `build_frontend.py` and serve everything from one service.

The API is documented interactively at `/docs`.

---

## Configuration

The full list lives in `backend/.env.example`. The essentials:

| Variable | Description |
| --- | --- |
| `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` | Supabase project and server-side key |
| `SUPABASE_STORAGE_BUCKET` | Private bucket for uploads (default `documents`) |
| `PINECONE_API_KEY`, `PINECONE_INDEX_NAME` | Vector store credentials and index |
| `GROQ_API_KEY`, `GEMINI_API_KEY` | Primary LLM and fallback / vision OCR |
| `ALLOWED_ORIGINS` | Allowed CORS origins |
| `MAX_UPLOAD_MB` | Maximum upload size |
| `RUN_EMBEDDED_WORKER`, `DOC_WORKER_CONCURRENCY` | Worker mode and parallelism |
| `KEEP_ALIVE_ENABLED`, `KEEP_ALIVE_INTERVAL_SECONDS` | In-app keep-alive (interval must stay under 900) |
| `OCR_BACKEND` | `auto`, `tesseract`, `gemini` or `disabled` |

---

## Deployment

DocuMind ships as a single service, tuned for **Render**: the API serves the built frontend, with the backend as the root directory and Gunicorn running Uvicorn workers.

| Endpoint | Purpose |
| --- | --- |
| `/health` | Instant liveness check (GET and HEAD) for uptime monitors |
| `/ready` | Reports readiness: model loaded, schema verified, configuration present |
| `/admin/metrics` | Queue depth, memory and keep-alive stats (requires `ADMIN_TOKEN`) |

**Staying awake.** Free instances sleep after about 15 minutes of inactivity. Point an external monitor at `/health` every 5 minutes. The in-app keep-alive is a backup and cannot wake a sleeping service. A paid always-on instance removes cold starts entirely.

**Scaling.** Add memory, then raise `WEB_CONCURRENCY` and `DOC_WORKER_CONCURRENCY`. When ready, run the worker as its own service (`python -m app.worker`) and set `RUN_EMBEDDED_WORKER=false` on the web service.

---

## Project Structure

```
documind/
├── backend/
│   ├── app/
│   │   ├── api/v1/       # Routes
│   │   ├── core/         # Config, auth, rate limiting
│   │   ├── graph/        # LangGraph workflows
│   │   ├── services/     # Parsing, vector store, LLM, insights
│   │   ├── worker.py     # Background job worker
│   │   └── main.py       # Entrypoint and lifespan
│   ├── scripts/          # Setup verification
│   └── schema.sql        # Database schema
├── frontend/             # Next.js app
└── build_frontend.py     # Bundles the frontend into the backend
```

---

## Security

- Supabase JWT verification on every protected route, with identity derived server-side.
- Per-user scoping across sessions, files, messages and vector namespaces, plus Row Level Security as defense in depth.
- Uploads validated by size, extension and file signature; private storage bucket.
- Restricted CORS, clean error responses and secrets kept in environment variables.