import io
import os
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException, UploadFile
from fastapi.testclient import TestClient

from app.api.v1.endpoints.documents import map_status_to_stage
from app.core.auth import AuthenticatedUser, get_current_user
from app.core.metrics import metrics
from app.core.rate_limit import SlidingWindowRateLimiter
from app.main import app
from app.services.file_validation import (
    extract_and_validate_extension,
    sanitize_filename,
    stream_upload_to_temp,
    validate_magic_bytes,
)
from app.worker import DocumentWorker


def test_extension_and_filename_validation():
    assert extract_and_validate_extension("report.PDF") == "pdf"
    assert extract_and_validate_extension("notes.docx") == "docx"
    with pytest.raises(HTTPException) as exc:
        extract_and_validate_extension("malware.exe")
    assert exc.value.status_code == 400

    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename("my<bad>file?.pdf") == "my_bad_file_.pdf"
    long_name = "a" * 200 + ".pdf"
    assert len(sanitize_filename(long_name, max_length=120)) <= 120


def test_magic_bytes_validation():
    with tempfile.TemporaryDirectory() as tmpdir:
        pdf_ok = os.path.join(tmpdir, "ok.pdf")
        with open(pdf_ok, "wb") as f:
            f.write(b"%PDF-1.4\n...")
        validate_magic_bytes(pdf_ok, "pdf")

        pdf_bad = os.path.join(tmpdir, "bad.pdf")
        with open(pdf_bad, "wb") as f:
            f.write(b"NOT_A_PDF")
        with pytest.raises(HTTPException) as exc:
            validate_magic_bytes(pdf_bad, "pdf")
        assert exc.value.status_code == 400

        docx_ok = os.path.join(tmpdir, "ok.docx")
        with open(docx_ok, "wb") as f:
            f.write(b"PK\x03\x04...")
        validate_magic_bytes(docx_ok, "docx")

        png_ok = os.path.join(tmpdir, "ok.png")
        with open(png_ok, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n...")
        validate_magic_bytes(png_ok, "png")


class _FakeUploadFile:
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    async def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)


@pytest.mark.asyncio
async def test_stream_upload_size_limit():
    upload = _FakeUploadFile(b"x" * 2048)
    with tempfile.TemporaryDirectory() as tmpdir:
        dest = os.path.join(tmpdir, "big.txt")
        with pytest.raises(HTTPException) as exc:
            await stream_upload_to_temp(upload, dest, max_bytes=1024, chunk_size=512)
        assert exc.value.status_code == 413
        assert not os.path.exists(dest)


def test_status_mapping():
    assert map_status_to_stage("queued") == (1, "Upload Complete")
    assert map_status_to_stage("extracting") == (2, "Extraction")
    assert map_status_to_stage("embedding") == (3, "Embedding")
    assert map_status_to_stage("analyzing") == (4, "Analysis")
    assert map_status_to_stage("ready") == (5, "Ready")
    assert map_status_to_stage("failed") == (0, "Failed")
    # Legacy compatibility
    assert map_status_to_stage("pending") == (1, "Upload Complete")
    assert map_status_to_stage("processing") == (2, "Extraction")
    assert map_status_to_stage("completed") == (5, "Ready")


@pytest.mark.asyncio
async def test_rate_limiter():
    rl = SlidingWindowRateLimiter()
    allowed1, retry1 = await rl.check("user1", limit=2, window_seconds=60)
    allowed2, retry2 = await rl.check("user1", limit=2, window_seconds=60)
    allowed3, retry3 = await rl.check("user1", limit=2, window_seconds=60)
    assert allowed1 is True and retry1 == 0
    assert allowed2 is True and retry2 == 0
    assert allowed3 is False and retry3 >= 1


@pytest.mark.asyncio
async def test_worker_claim_and_stale_recovery_mock():
    with patch("app.worker.SupabaseDBService.fail_exhausted_stale_jobs", new_callable=AsyncMock) as mock_fail, \
         patch("app.worker.SupabaseDBService.claim_next_document_job", new_callable=AsyncMock) as mock_claim:
        mock_fail.return_value = 1
        mock_claim.return_value = None

        worker = DocumentWorker()
        worker.request_stop()
        await worker.run()

        mock_fail.assert_awaited_once()


def test_health_and_ready_endpoints():
    with patch("app.main.pinecone_store.init"), \
         patch("app.main.SupabaseDBService.check_schema_health", new_callable=AsyncMock) as mock_schema, \
         patch("app.main.settings.RUN_EMBEDDED_WORKER", False):
        mock_schema.return_value = (False, ["sessions"])
        with TestClient(app) as client:
            r_get = client.get("/health")
            assert r_get.status_code == 200
            assert r_get.json() == {"status": "ok"}

            r_head = client.head("/health")
            assert r_head.status_code == 200

            metrics.embedding_model_loaded = False
            metrics.schema_check_passed = False
            r_not_ready = client.get("/ready")
            assert r_not_ready.status_code == 503
            assert r_not_ready.json()["ready"] is False

            metrics.embedding_model_loaded = True
            metrics.schema_check_passed = True
            metrics.schema_missing_tables = []
            with patch("app.main.settings.SUPABASE_URL", "https://x.supabase.co"), \
                 patch("app.main.settings.SUPABASE_SERVICE_ROLE_KEY", "key"), \
                 patch("app.main.settings.PINECONE_API_KEY", "pkey"), \
                 patch("app.main.settings.GROQ_API_KEY", "gkey"):
                r_ready = client.get("/ready")
                assert r_ready.status_code == 200
                assert r_ready.json()["ready"] is True


def test_user_data_isolation():
    async def _fake_user_a():
        return AuthenticatedUser(id="user-a", email="a@example.com")

    app.dependency_overrides[get_current_user] = _fake_user_a
    try:
        with patch("app.main.pinecone_store.init"), \
             patch("app.main.SupabaseDBService.check_schema_health", new_callable=AsyncMock) as mock_schema, \
             patch("app.main.settings.RUN_EMBEDDED_WORKER", False), \
             patch("app.api.v1.endpoints.documents.SupabaseDBService.get_document", new_callable=AsyncMock) as mock_get_doc:
            mock_schema.return_value = (True, [])
            mock_get_doc.return_value = None  # Owned by user-b -> not returned for user-a

            with TestClient(app) as client:
                resp = client.delete("/api/v1/documents/doc-owned-by-b")
                assert resp.status_code == 404
                mock_get_doc.assert_awaited_once_with("doc-owned-by-b", user_id="user-a")
    finally:
        app.dependency_overrides.clear()
