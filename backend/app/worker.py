import asyncio
import gc
import logging
import os
import signal
import socket
import uuid
from typing import Any, Dict, Optional

from app.core.config import settings
from app.core.logging_config import configure_logging
from app.core.metrics import metrics
from app.services.document_processor import DocumentProcessor
from app.services.file_validation import sanitize_filename
from app.services.insights_extractor import insights_extractor
from app.services.pinecone_store import pinecone_store
from app.services.supabase_db import SupabaseDBService

logger = logging.getLogger("docmind.worker")


def _process_extract_and_embed_sync(
    doc_id: str,
    user_id: str,
    session_id: str,
    filename: str,
    file_type: str,
    local_path: str,
) -> Dict[str, Any]:
    """
    Synchronous streaming extraction + batched embedding/upsert.
    Runs inside a worker thread via asyncio.to_thread.
    """
    logger.info("Stage=extracting start doc=%s rss_mb=%.2f", doc_id, metrics.get_rss_mb())
    total_chunks = 0
    page_count = 1
    sample_text = ""
    moved_to_embedding = False

    for batch, pages_so_far, sample_so_far in DocumentProcessor.iter_chunk_batches(
        file_path=local_path,
        file_type=file_type,
        filename=filename,
        batch_size=24,
        max_chunks=settings.MAX_CHUNKS_PER_DOC,
    ):
        page_count = max(page_count, pages_so_far)
        sample_text = sample_so_far

        if not moved_to_embedding:
            logger.info("Stage=extracting end doc=%s pages=%d rss_mb=%.2f", doc_id, page_count, metrics.get_rss_mb())
            logger.info("Stage=embedding start doc=%s rss_mb=%.2f", doc_id, metrics.get_rss_mb())
            SupabaseDBService._update_document_sync(doc_id, {"status": "embedding"})
            moved_to_embedding = True

        upserted = pinecone_store.upsert_chunk_batch(
            user_id=user_id,
            session_id=session_id,
            doc_id=doc_id,
            filename=filename,
            chunks=batch,
            start_chunk_index=total_chunks,
        )
        total_chunks += upserted
        del batch

    logger.info("Stage=embedding end doc=%s chunks=%d rss_mb=%.2f", doc_id, total_chunks, metrics.get_rss_mb())
    return {
        "page_count": page_count,
        "chunk_count": total_chunks,
        "sample_text": sample_text,
    }


async def process_document_job(job: Dict[str, Any]) -> None:
    doc_id = job["id"]
    user_id = job["user_id"]
    session_id = job["session_id"]
    filename = job.get("filename") or "document"
    file_type = job.get("file_type") or "txt"
    storage_path = job.get("storage_path") or ""
    size_bytes = job.get("size_bytes") or 0

    safe_name = sanitize_filename(filename)
    os.makedirs(settings.TEMP_DIR, exist_ok=True)
    local_path = os.path.join(settings.TEMP_DIR, f"{doc_id}_{safe_name}")

    try:
        if not storage_path:
            raise ValueError("Missing storage_path for document.")

        logger.info("Job claimed doc=%s user=%s file=%s rss_mb=%.2f", doc_id, user_id, filename, metrics.get_rss_mb())
        await SupabaseDBService.download_from_storage(storage_path, local_path)

        # Extraction + Batched Embedding (bounded by timeout)
        result = await asyncio.wait_for(
            asyncio.to_thread(
                _process_extract_and_embed_sync,
                doc_id,
                user_id,
                session_id,
                filename,
                file_type,
                local_path,
            ),
            timeout=settings.DOC_PROCESS_TIMEOUT_SECONDS,
        )

        # Analysis Stage (bounded input)
        logger.info("Stage=analyzing start doc=%s rss_mb=%.2f", doc_id, metrics.get_rss_mb())
        await SupabaseDBService.update_document(doc_id, status="analyzing")

        sample_text = result.get("sample_text") or ""
        try:
            insights = await asyncio.wait_for(
                asyncio.to_thread(insights_extractor.generate_document_insights, sample_text),
                timeout=60.0,
            )
        except Exception as ins_err:
            logger.warning("Insights fallback for %s: %s", doc_id, ins_err)
            insights = {
                "summary": f"Document {filename} processed successfully ({result['page_count']} pages).",
                "keywords": [file_type.upper(), "Document"],
                "timeline": [],
                "entities": [],
            }

        summary = insights.get("summary") or f"Document {filename} processed."
        keywords = insights.get("keywords") or [file_type.upper()]
        timeline = insights.get("timeline") or []
        entities = insights.get("entities") or []
        page_count = max(1, int(result.get("page_count") or 1))
        chunk_count = int(result.get("chunk_count") or 0)

        meta = {
            "file_size": size_bytes,
            "storage_path": storage_path,
            "page_count": page_count,
            "chunk_count": chunk_count,
            "summary": summary,
            "keywords": keywords,
            "timeline": timeline,
            "entities": entities,
        }

        await SupabaseDBService.update_document(
            doc_id,
            status="ready",
            error=None,
            page_count=page_count,
            chunk_count=chunk_count,
            summary=summary,
            keywords=keywords,
            metadata=meta,
            locked_by=None,
            locked_at=None,
        )
        await SupabaseDBService.touch_session(session_id, user_id)
        logger.info("Stage=ready doc=%s pages=%d chunks=%d rss_mb=%.2f", doc_id, page_count, chunk_count, metrics.get_rss_mb())

    except asyncio.CancelledError:
        logger.warning("Worker cancelled while processing doc=%s; releasing job back to queued", doc_id)
        try:
            await SupabaseDBService.update_document(
                doc_id,
                status="queued",
                locked_by=None,
                locked_at=None,
            )
        except Exception as rel_err:
            logger.error("Failed to release doc=%s on shutdown: %s", doc_id, rel_err)
        raise

    except asyncio.TimeoutError:
        msg = f"Document processing timed out after {settings.DOC_PROCESS_TIMEOUT_SECONDS}s."
        logger.error("Processing timeout doc=%s", doc_id)
        await SupabaseDBService.update_document(
            doc_id,
            status="failed",
            error=msg,
            locked_by=None,
            locked_at=None,
        )

    except Exception as exc:
        logger.exception("Processing failed doc=%s: %s", doc_id, exc)
        safe_err = str(exc).strip() or "Document processing failed."
        if len(safe_err) > 300:
            safe_err = safe_err[:297] + "..."
        try:
            await SupabaseDBService.update_document(
                doc_id,
                status="failed",
                error=safe_err,
                locked_by=None,
                locked_at=None,
            )
        except Exception as db_err:
            logger.error("Failed to persist failure status for doc=%s: %s", doc_id, db_err)

    finally:
        if os.path.exists(local_path):
            try:
                os.remove(local_path)
            except OSError:
                pass
        gc.collect()


class DocumentWorker:
    def __init__(self) -> None:
        self.worker_id = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self._sem = asyncio.Semaphore(max(1, settings.DOC_WORKER_CONCURRENCY))
        self._stop_event = asyncio.Event()
        self._active_tasks: set[asyncio.Task] = set()

    def request_stop(self) -> None:
        self._stop_event.set()

    async def _run_job(self, job: Dict[str, Any]) -> None:
        async with self._sem:
            metrics.worker_active_jobs += 1
            try:
                await process_document_job(job)
            finally:
                metrics.worker_active_jobs = max(0, metrics.worker_active_jobs - 1)

    async def run(self) -> None:
        logger.info(
            "Document worker started worker_id=%s concurrency=%d",
            self.worker_id,
            settings.DOC_WORKER_CONCURRENCY,
        )
        metrics.worker_running = True
        poll_interval = settings.WORKER_POLL_MIN_SECONDS
        stale_check_counter = 0

        try:
            # Recover/fail exhausted stale jobs on startup
            try:
                failed_count = await SupabaseDBService.fail_exhausted_stale_jobs(settings.DOC_STALE_AFTER_MINUTES)
                if failed_count:
                    logger.warning("Marked %d exhausted stale jobs as failed on startup", failed_count)
            except Exception as exc:
                logger.warning("Startup stale job check skipped: %s", exc)

            while not self._stop_event.is_set():
                try:
                    # Periodically mark exhausted stale jobs (>3 attempts) as failed
                    stale_check_counter += 1
                    if stale_check_counter >= 30:
                        stale_check_counter = 0
                        await SupabaseDBService.fail_exhausted_stale_jobs(settings.DOC_STALE_AFTER_MINUTES)

                    # Only claim if a concurrency slot is available
                    if len(self._active_tasks) < max(1, settings.DOC_WORKER_CONCURRENCY):
                        job = await SupabaseDBService.claim_next_document_job(
                            self.worker_id,
                            settings.DOC_STALE_AFTER_MINUTES,
                        )
                        if job:
                            poll_interval = settings.WORKER_POLL_MIN_SECONDS
                            task = asyncio.create_task(self._run_job(job))
                            self._active_tasks.add(task)
                            task.add_done_callback(self._active_tasks.discard)
                            continue

                    # Backoff when idle
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=poll_interval)
                    except asyncio.TimeoutError:
                        pass
                    poll_interval = min(settings.WORKER_POLL_MAX_SECONDS, poll_interval * 1.5)

                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.warning("Worker poll loop error: %s", exc)
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=settings.WORKER_POLL_MAX_SECONDS)
                    except asyncio.TimeoutError:
                        pass
        finally:
            metrics.worker_running = False
            if self._active_tasks:
                logger.info("Waiting for %d active worker job(s) to stop/release...", len(self._active_tasks))
                for t in list(self._active_tasks):
                    t.cancel()
                await asyncio.gather(*self._active_tasks, return_exceptions=True)
            logger.info("Document worker stopped worker_id=%s", self.worker_id)


async def _run_standalone() -> None:
    configure_logging()
    os.makedirs(settings.TEMP_DIR, exist_ok=True)
    pinecone_store.init()
    worker = DocumentWorker()

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, worker.request_stop)
            except NotImplementedError:
                pass

    await worker.run()


if __name__ == "__main__":
    try:
        asyncio.run(_run_standalone())
    except KeyboardInterrupt:
        pass
