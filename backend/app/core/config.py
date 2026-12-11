import os
from typing import List
from dotenv import load_dotenv
from pydantic_settings import BaseSettings, SettingsConfigDict

# Load .env reliably from backend/.env or repo root
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_ENV_BACKEND = os.path.join(_BACKEND_DIR, ".env")
_ENV_ROOT = os.path.join(os.path.dirname(_BACKEND_DIR), ".env")

if os.path.exists(_ENV_BACKEND):
    load_dotenv(dotenv_path=_ENV_BACKEND)
elif os.path.exists(_ENV_ROOT):
    load_dotenv(dotenv_path=_ENV_ROOT)
else:
    load_dotenv()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        case_sensitive=True,
        extra="ignore",
    )

    PROJECT_NAME: str = "DocMind AI Workspace"
    API_V1_STR: str = "/api/v1"

    # --- Supabase ---
    SUPABASE_URL: str = ""
    SUPABASE_SERVICE_ROLE_KEY: str = ""
    SUPABASE_STORAGE_BUCKET: str = "documents"
    SUPABASE_JWT_SECRET: str = ""
    JWKS_CACHE_TTL_SECONDS: int = 3600

    # --- LLM & Vector DB ---
    GEMINI_API_KEY: str = ""
    GROQ_API_KEY: str = ""
    PINECONE_API_KEY: str = ""
    PINECONE_INDEX_NAME: str = "docmind-index"

    # --- Scratch / Temp Paths (ephemeral only) ---
    BASE_DIR: str = _BACKEND_DIR
    STORAGE_DIR: str = os.path.join(_BACKEND_DIR, "storage")
    TEMP_DIR: str = os.path.join(_BACKEND_DIR, "storage", "tmp")
    FASTEMBED_CACHE_DIR: str = os.path.join(_BACKEND_DIR, "storage", "fastembed_cache")

    # --- Upload & Document Limits ---
    MAX_UPLOAD_MB: int = 10
    MAX_DOCS_PER_SESSION: int = 25
    MAX_DOCS_PER_USER: int = 100
    MAX_PAGES: int = 100
    MAX_CHUNKS_PER_DOC: int = 500
    MAX_REQUEST_BODY_BYTES: int = 1_048_576  # 1 MB for non-upload routes
    OCR_BACKEND: str = "auto"  # auto | tesseract | gemini | disabled

    # --- Worker Configuration ---
    RUN_EMBEDDED_WORKER: bool = True
    DOC_WORKER_CONCURRENCY: int = 1
    DOC_PROCESS_TIMEOUT_SECONDS: int = 300
    DOC_STALE_AFTER_MINUTES: int = 10
    WORKER_POLL_MIN_SECONDS: float = 2.0
    WORKER_POLL_MAX_SECONDS: float = 10.0

    # --- Chat & LLM Concurrency / Rate Limits ---
    MAX_CONCURRENT_LLM_CALLS: int = 5
    MAX_CONCURRENT_PINECONE_CALLS: int = 10
    TOP_K: int = 6
    MAX_CHAT_HISTORY_TURNS: int = 6
    MAX_OUTPUT_TOKENS: int = 1024
    LLM_TIMEOUT_SECONDS: float = 30.0
    PINECONE_TIMEOUT_SECONDS: float = 15.0
    CHAT_RATE_LIMIT_PER_MIN: int = 20
    UPLOAD_RATE_LIMIT_PER_HOUR: int = 30

    # --- Keep-Alive (Render Free Tier) ---
    KEEP_ALIVE_ENABLED: bool = False
    KEEP_ALIVE_URL: str = ""
    KEEP_ALIVE_INTERVAL_SECONDS: int = 480
    RENDER_EXTERNAL_URL: str = ""

    # --- Server, CORS & Observability ---
    WEB_CONCURRENCY: int = 1
    LOG_LEVEL: str = "INFO"
    ALLOWED_ORIGINS: str = ""
    ADMIN_TOKEN: str = ""

    @property
    def max_upload_bytes(self) -> int:
        return self.MAX_UPLOAD_MB * 1024 * 1024

    @property
    def allowed_origins_list(self) -> List[str]:
        origins: List[str] = []
        if self.ALLOWED_ORIGINS.strip():
            origins.extend([o.strip().rstrip("/") for o in self.ALLOWED_ORIGINS.split(",") if o.strip()])
        else:
            origins.extend(["http://localhost:3000", "http://127.0.0.1:3000", "http://127.0.0.1:8000"])
        if self.RENDER_EXTERNAL_URL.strip():
            ext = self.RENDER_EXTERNAL_URL.strip().rstrip("/")
            if ext not in origins:
                origins.append(ext)
        return origins

    @property
    def effective_keep_alive_url(self) -> str:
        return (self.KEEP_ALIVE_URL or self.RENDER_EXTERNAL_URL or "").strip().rstrip("/")


settings = Settings()
