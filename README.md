# DocuMind

**A full-stack Retrieval-Augmented Generation (RAG) workspace for document intelligence.**

Upload documents into isolated workspaces, get instant summaries, keywords, timelines and entities, and chat with your files through answers grounded strictly in their content, with citations.

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![Next.js](https://img.shields.io/badge/Next.js-15-000000?logo=nextdotjs&logoColor=white)
![TypeScript](https://img.shields.io/badge/TypeScript-5-3178C6?logo=typescript&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-orchestration-1C3C3C)
![Pinecone](https://img.shields.io/badge/Pinecone-vector%20DB-000000)

<!-- Add a screenshot or demo GIF here, e.g.:
![DocuMind workspace](docs/screenshot.png)
-->

---

## Table of Contents

- [Features](#features)
- [Architecture](#architecture)
- [Tech Stack](#tech-stack)
- [Project Structure](#project-structure)
- [Getting Started](#getting-started)
- [Configuration](#configuration)
- [Deployment](#deployment)

---

## Features

- **Session-based workspaces:** create, rename and delete sessions to keep document collections and conversations isolated per project.
- **Multi-format ingestion:** PDF, DOCX, XLSX/XLS/CSV, PPTX, HTML, images (PNG, JPG, WEBP, BMP, TIFF) and plain text through a single upload flow.
- **OCR fallback:** scanned PDF pages and images are processed with Tesseract when native text extraction falls short.
- **Semantic search:** document chunks are embedded locally and stored in a Pinecone serverless index for similarity retrieval.
- **Grounded, cited answers:** responses are generated only from retrieved context (via Groq) and reference the source file and page, slide or sheet.
- **Automatic insights:** every document receives an executive summary, keywords, a timeline and named entities.
- **Graceful degradation:** if the LLM or vector store is unavailable, the app falls back to local extractive summarization and keyword-frequency heuristics instead of failing.
- **Persistent chat history:** conversations are stored per session and restored on return.

---

## Architecture

```mermaid
flowchart LR
    subgraph Ingestion
        A[Upload] --> B[Text extraction<br/>+ OCR fallback]
        B --> C[Chunking]
        C --> D[Local embeddings<br/>bge-small-en-v1.5]
        D --> E[(Pinecone)]
        B --> F[Insights via Groq<br/>summary / keywords / timeline / entities]
    end

    subgraph Query
        Q[User question] --> R[Filename-targeted extraction<br/>+ vector search<br/>+ direct-file fallback]
        E --> R
        R --> G[Groq: grounded answer<br/>with citations]
        G --> H[(Chat history)]
    end
```

**Ingestion**

1. A document is uploaded to a workspace session, stored on disk and queued for background processing.
2. Text is extracted per format (with OCR fallback) and split into overlapping chunks.
3. Chunks are embedded locally and upserted into Pinecone, scoped by workspace and document ID.
4. The full text is summarized into insights via Groq, with a local NLP fallback.

**Query**

1. A question is answered by combining filename-targeted extraction, vector similarity search and a direct-file fallback into one context set.
2. The context is passed to Groq to produce a grounded, cited answer.
3. The question and answer are saved to the session's chat history.

Both pipelines are orchestrated with **LangGraph**.

---

## Tech Stack

| Layer | Technologies |
| --- | --- |
| **Frontend** | Next.js 15 (App Router), React 19, TypeScript, Tailwind CSS, Zustand, TanStack Query, react-dropzone, react-markdown, Recharts, hls.js |
| **Backend** | FastAPI (async), Uvicorn, SQLAlchemy (async) with SQLite (aiosqlite), LangGraph |
| **AI / Retrieval** | Groq (answer generation, insight extraction), Pinecone (serverless vector store), sentence-transformers `BAAI/bge-small-en-v1.5` (local embeddings), LangChain `RecursiveCharacterTextSplitter` |
| **Document Parsing** | PyMuPDF, python-docx, pandas + openpyxl, python-pptx, BeautifulSoup, Pillow + Tesseract OCR |

---

## Project Structure

```
documind/
├── backend/
│   ├── app/
│   │   ├── api/v1/
│   │   │   ├── api.py                 # Router aggregation
│   │   │   └── endpoints/
│   │   │       ├── workspaces.py      # Workspace and session CRUD
│   │   │       └── documents.py       # Upload, query, document CRUD
│   │   ├── core/
│   │   │   ├── config.py              # Settings and env loading
│   │   │   └── database.py            # Async engine and schema migration
│   │   ├── graph/
│   │   │   ├── state.py               # LangGraph state definitions
│   │   │   ├── nodes.py               # Graph node functions
│   │   │   └── workflow.py            # Compiled query and ingestion graphs
│   │   ├── models/
│   │   │   ├── db_models.py           # SQLAlchemy ORM models
│   │   │   └── schemas.py             # Pydantic schemas
│   │   ├── services/
│   │   │   ├── document_processor.py  # Format-specific extraction and chunking
│   │   │   ├── pinecone_store.py      # Vector store client
│   │   │   ├── groq_client.py         # LLM answer generation
│   │   │   ├── insights_extractor.py  # Summary, keywords, timeline, entities
│   │   │   └── rag_service.py         # Bridges API layer to LangGraph pipelines
│   │   └── main.py                    # FastAPI entrypoint
│   ├── storage/                       # Uploaded files and SQLite DB (gitignored)
│   └── requirements.txt
├── frontend/
│   ├── src/
│   │   ├── app/                       # Landing, about, pricing, product pages
│   │   │   └── workspace/[workspaceId]/page.tsx   # Main workspace UI
│   │   └── components/                # Navbar, background video, landing sections
│   └── package.json
├── build_frontend.py                  # Builds and syncs static frontend into backend/public
└── README.md
```

---

## Getting Started

### Prerequisites

- Python 3.11+
- Node.js 18+
- A [Groq](https://console.groq.com/) API key
- A [Pinecone](https://www.pinecone.io/) API key
- [Tesseract OCR](https://github.com/tesseract-ocr/tesseract) installed and available on your `PATH` (required for scanned PDFs and images)

### Backend

```bash
cd backend
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

Create `backend/.env`:

```env
GROQ_API_KEY=your_groq_api_key
PINECONE_API_KEY=your_pinecone_api_key
PINECONE_INDEX_NAME=docmind-index
```

Start the server:

```bash
uvicorn app.main:app --reload
```

API: `http://localhost:8000` | Interactive docs: `http://localhost:8000/docs`

### Frontend

```bash
cd frontend
npm install
npm run dev
```

App: `http://localhost:3000`

> **Note:** the frontend currently expects the backend at a fixed base URL. Configure it through your own environment variable, for example `NEXT_PUBLIC_API_URL`.

---

## Configuration

| Variable | Required | Description |
| --- | --- | --- |
| `GROQ_API_KEY` | Yes | Groq API key for answer generation and insights |
| `PINECONE_API_KEY` | Yes | Pinecone API key |
| `PINECONE_INDEX_NAME` | No | Pinecone index name (default: `docmind-index`) |
| `SUPABASE_URL` | Production | Supabase project URL |
| `SUPABASE_SERVICE_ROLE_KEY` | Production | Supabase service role secret |
| `GEMINI_API_KEY` | No | Legacy fallback key |
| `KEEPALIVE_INTERVAL_SECONDS` | No | Keep-alive ping interval in seconds (default: `600`, keep under `900`) |
| `PYTHON_VERSION` | Recommended (Render) | Set to `3.12.8` for reliable PyMuPDF, sentence-transformers and PyTorch Linux wheels |

---

## Deployment

DocuMind deploys as a **single [Render](https://render.com) web service**: FastAPI serves both the API and the pre-built static Next.js frontend from `backend/public/`.

### Release workflow

1. Build and sync the frontend (compiles Next.js with `output: 'export'` and copies `frontend/out/` into `backend/public/`):

   ```bash
   python build_frontend.py
   ```

2. Commit and push; Render detects the change and redeploys automatically:

   ```bash
   git add backend/public
   git commit -m "build: update static frontend"
   git push origin main
   ```

### Render service settings

| Setting | Value |
| --- | --- |
| Root Directory | `backend` |
| Environment | `Python 3` |
| Build Command | `pip install -r requirements.txt` |
| Start Command | `uvicorn app.main:app --host 0.0.0.0 --port $PORT` |
| Health Check Path | `/health` |

Set the environment variables from the [Configuration](#configuration) table in the Render dashboard under the **Environment** tab.

### Keep-alive on the free tier

Render defines `RENDER_EXTERNAL_URL` automatically, and the built-in heartbeat pings `{RENDER_EXTERNAL_URL}/health` every 10 minutes. However, the free tier suspends instances after 15 minutes of inactivity, and a sleeping instance cannot wake itself. As a backup, use a free external monitor such as [UptimeRobot](https://uptimerobot.com) or [cron-job.org](https://cron-job.org) to hit `/health` every 5 to 10 minutes.