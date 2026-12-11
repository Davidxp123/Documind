import asyncio
import datetime
import logging
import os
import uuid
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import settings
from app.core.supabase_client import get_supabase_admin

logger = logging.getLogger("docmind.db")


def _utcnow_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


class SupabaseDBService:
    """Stateless Supabase Postgres + Storage data access layer (service-role, user_id-scoped)."""

    # ------------------------------------------------------------------
    # Startup Schema Self-Check
    # ------------------------------------------------------------------
    @staticmethod
    def _check_schema_sync() -> Tuple[bool, List[str]]:
        missing: List[str] = []
        try:
            sb = get_supabase_admin()
        except Exception as exc:
            logger.error("Schema self-check skipped: Supabase admin client unavailable: %s", exc)
            return False, ["supabase_client"]

        for table in ("sessions", "documents", "messages"):
            try:
                sb.table(table).select("id").limit(1).execute()
            except Exception as exc:
                missing.append(table)
                logger.error(
                    "SCHEMA CHECK FAILED: Table 'public.%s' is missing or unreachable (%s). "
                    "Run backend/schema.sql in your Supabase SQL Editor to create tables and reload schema cache.",
                    table,
                    exc,
                )
        return len(missing) == 0, missing

    @classmethod
    async def check_schema_health(cls) -> Tuple[bool, List[str]]:
        return await asyncio.to_thread(cls._check_schema_sync)

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------
    @staticmethod
    def _create_session_sync(user_id: str, name: str, session_id: Optional[str] = None) -> Dict[str, Any]:
        s_id = session_id or str(uuid.uuid4())
        now = _utcnow_iso()
        data = {
            "id": s_id,
            "user_id": user_id,
            "name": name,
            "created_at": now,
            "updated_at": now,
        }
        sb = get_supabase_admin()
        res = sb.table("sessions").insert(data).execute()
        if res.data:
            return res.data[0]
        return data

    @classmethod
    async def create_session(cls, user_id: str, name: str, session_id: Optional[str] = None) -> Dict[str, Any]:
        return await asyncio.to_thread(cls._create_session_sync, user_id, name, session_id)

    @staticmethod
    def _list_sessions_sync(user_id: str, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        sb = get_supabase_admin()
        res = (
            sb.table("sessions")
            .select("id,user_id,name,created_at,updated_at")
            .eq("user_id", user_id)
            .order("updated_at", desc=True)
            .range(offset, offset + max(1, limit) - 1)
            .execute()
        )
        return res.data or []

    @classmethod
    async def list_sessions(cls, user_id: str, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        return await asyncio.to_thread(cls._list_sessions_sync, user_id, limit, offset)

    @staticmethod
    def _get_session_sync(session_id: str, user_id: str) -> Optional[Dict[str, Any]]:
        sb = get_supabase_admin()
        res = (
            sb.table("sessions")
            .select("id,user_id,name,created_at,updated_at")
            .eq("id", session_id)
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        if res.data:
            return res.data[0]
        return None

    @classmethod
    async def get_session(cls, session_id: str, user_id: str) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(cls._get_session_sync, session_id, user_id)

    @staticmethod
    def _update_session_sync(session_id: str, user_id: str, name: str) -> Optional[Dict[str, Any]]:
        now = _utcnow_iso()
        sb = get_supabase_admin()
        res = (
            sb.table("sessions")
            .update({"name": name, "updated_at": now})
            .eq("id", session_id)
            .eq("user_id", user_id)
            .execute()
        )
        if res.data:
            return res.data[0]
        return None

    @classmethod
    async def update_session(cls, session_id: str, user_id: str, name: str) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(cls._update_session_sync, session_id, user_id, name)

    @staticmethod
    def _touch_session_sync(session_id: str, user_id: Optional[str] = None) -> None:
        try:
            sb = get_supabase_admin()
            q = sb.table("sessions").update({"updated_at": _utcnow_iso()}).eq("id", session_id)
            if user_id:
                q = q.eq("user_id", user_id)
            q.execute()
        except Exception as exc:
            logger.debug("touch_session failed for %s: %s", session_id, exc)

    @classmethod
    async def touch_session(cls, session_id: str, user_id: Optional[str] = None) -> None:
        await asyncio.to_thread(cls._touch_session_sync, session_id, user_id)

    @staticmethod
    def _delete_session_sync(session_id: str, user_id: str) -> bool:
        existing = SupabaseDBService._get_session_sync(session_id, user_id)
        if not existing:
            return False
        sb = get_supabase_admin()
        sb.table("messages").delete().eq("session_id", session_id).eq("user_id", user_id).execute()
        sb.table("documents").delete().eq("session_id", session_id).eq("user_id", user_id).execute()
        sb.table("sessions").delete().eq("id", session_id).eq("user_id", user_id).execute()
        return True

    @classmethod
    async def delete_session(cls, session_id: str, user_id: str) -> bool:
        return await asyncio.to_thread(cls._delete_session_sync, session_id, user_id)

    # ------------------------------------------------------------------
    # Documents
    # ------------------------------------------------------------------
    @staticmethod
    def _create_document_sync(
        session_id: str,
        user_id: str,
        filename: str,
        file_type: str,
        size_bytes: int,
        storage_path: str,
        doc_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        session = SupabaseDBService._get_session_sync(session_id, user_id)
        if not session:
            SupabaseDBService._create_session_sync(user_id=user_id, name="Sample-1", session_id=session_id)

        d_id = doc_id or str(uuid.uuid4())
        now = _utcnow_iso()
        meta = {
            "file_size": size_bytes,
            "storage_path": storage_path,
            "page_count": 0,
            "summary": "",
            "keywords": [],
            "timeline": [],
            "entities": [],
        }
        data = {
            "id": d_id,
            "user_id": user_id,
            "session_id": session_id,
            "filename": filename,
            "file_type": file_type,
            "size_bytes": size_bytes,
            "storage_path": storage_path,
            "status": "queued",
            "page_count": 0,
            "chunk_count": 0,
            "summary": "",
            "keywords": [],
            "metadata": meta,
            "attempts": 0,
            "created_at": now,
            "updated_at": now,
        }
        sb = get_supabase_admin()
        res = sb.table("documents").insert(data).execute()
        SupabaseDBService._touch_session_sync(session_id, user_id)
        if res.data:
            return res.data[0]
        return data

    @classmethod
    async def create_document(
        cls,
        session_id: str,
        user_id: str,
        filename: str,
        file_type: str,
        size_bytes: int,
        storage_path: str,
        doc_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await asyncio.to_thread(
            cls._create_document_sync,
            session_id,
            user_id,
            filename,
            file_type,
            size_bytes,
            storage_path,
            doc_id,
        )

    @staticmethod
    def _get_document_sync(doc_id: str, user_id: str) -> Optional[Dict[str, Any]]:
        sb = get_supabase_admin()
        res = (
            sb.table("documents")
            .select("*")
            .eq("id", doc_id)
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        if res.data:
            return res.data[0]
        return None

    @classmethod
    async def get_document(cls, doc_id: str, user_id: str) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(cls._get_document_sync, doc_id, user_id)

    @staticmethod
    def _update_document_sync(doc_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not fields:
            return None
        payload = {**fields, "updated_at": _utcnow_iso()}
        sb = get_supabase_admin()
        res = sb.table("documents").update(payload).eq("id", doc_id).execute()
        if res.data:
            return res.data[0]
        return None

    @classmethod
    async def update_document(cls, doc_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(cls._update_document_sync, doc_id, fields)

    @staticmethod
    def _list_session_documents_sync(
        session_id: str, user_id: str, limit: int = 100, offset: int = 0
    ) -> List[Dict[str, Any]]:
        sb = get_supabase_admin()
        res = (
            sb.table("documents")
            .select(
                "id,user_id,session_id,filename,file_type,size_bytes,storage_path,"
                "status,error,page_count,chunk_count,summary,keywords,metadata,created_at,updated_at"
            )
            .eq("session_id", session_id)
            .eq("user_id", user_id)
            .order("created_at", desc=False)
            .range(offset, offset + max(1, limit) - 1)
            .execute()
        )
        return res.data or []

    @classmethod
    async def list_session_documents(
        cls, session_id: str, user_id: str, limit: int = 100, offset: int = 0
    ) -> List[Dict[str, Any]]:
        return await asyncio.to_thread(cls._list_session_documents_sync, session_id, user_id, limit, offset)

    @staticmethod
    def _count_documents_sync(user_id: str, session_id: Optional[str] = None) -> int:
        sb = get_supabase_admin()
        q = sb.table("documents").select("id", count="exact").eq("user_id", user_id)
        if session_id:
            q = q.eq("session_id", session_id)
        res = q.execute()
        return int(res.count or 0)

    @classmethod
    async def count_user_documents(cls, user_id: str) -> int:
        return await asyncio.to_thread(cls._count_documents_sync, user_id, None)

    @classmethod
    async def count_session_documents(cls, session_id: str, user_id: str) -> int:
        return await asyncio.to_thread(cls._count_documents_sync, user_id, session_id)

    @staticmethod
    def _delete_document_sync(doc_id: str, user_id: str) -> bool:
        sb = get_supabase_admin()
        res = sb.table("documents").delete().eq("id", doc_id).eq("user_id", user_id).execute()
        return bool(res.data)

    @classmethod
    async def delete_document(cls, doc_id: str, user_id: str) -> bool:
        return await asyncio.to_thread(cls._delete_document_sync, doc_id, user_id)

    # ------------------------------------------------------------------
    # Messages
    # ------------------------------------------------------------------
    @staticmethod
    def _create_message_sync(
        session_id: str,
        user_id: str,
        role: str,
        content: str,
        sources: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        m_id = str(uuid.uuid4())
        now = _utcnow_iso()
        data = {
            "id": m_id,
            "user_id": user_id,
            "session_id": session_id,
            "role": role,
            "content": content,
            "sources": sources or [],
            "created_at": now,
        }
        sb = get_supabase_admin()
        res = sb.table("messages").insert(data).execute()
        SupabaseDBService._touch_session_sync(session_id, user_id)
        if res.data:
            return res.data[0]
        return data

    @classmethod
    async def create_message(
        cls,
        session_id: str,
        user_id: str,
        role: str,
        content: str,
        sources: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        return await asyncio.to_thread(cls._create_message_sync, session_id, user_id, role, content, sources)

    @staticmethod
    def _list_session_messages_sync(
        session_id: str, user_id: str, limit: int = 50, before: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        sb = get_supabase_admin()
        q = (
            sb.table("messages")
            .select("id,session_id,role,content,sources,created_at")
            .eq("session_id", session_id)
            .eq("user_id", user_id)
        )
        if before:
            q = q.lt("created_at", before)
        res = q.order("created_at", desc=False).limit(max(1, limit)).execute()
        return res.data or []

    @classmethod
    async def list_session_messages(
        cls, session_id: str, user_id: str, limit: int = 50, before: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        return await asyncio.to_thread(cls._list_session_messages_sync, session_id, user_id, limit, before)

    # ------------------------------------------------------------------
    # Worker Queue RPC & Metrics
    # ------------------------------------------------------------------
    @staticmethod
    def _claim_next_document_job_sync(worker_id: str, stale_after_minutes: int) -> Optional[Dict[str, Any]]:
        sb = get_supabase_admin()
        res = sb.rpc(
            "claim_next_document_job",
            {"p_worker": worker_id, "p_stale_after": f"{stale_after_minutes} minutes"},
        ).execute()
        if res.data and len(res.data) > 0:
            return res.data[0]
        return None

    @classmethod
    async def claim_next_document_job(cls, worker_id: str, stale_after_minutes: int) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(cls._claim_next_document_job_sync, worker_id, stale_after_minutes)

    @staticmethod
    def _fail_exhausted_stale_jobs_sync(stale_after_minutes: int) -> int:
        """Mark jobs stuck in processing states with attempts >= 3 as failed."""
        cutoff = (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(minutes=stale_after_minutes)
        ).isoformat()
        sb = get_supabase_admin()
        res = (
            sb.table("documents")
            .update({
                "status": "failed",
                "error": "Document processing exceeded maximum retry attempts after worker interruption.",
                "locked_by": None,
                "locked_at": None,
                "updated_at": _utcnow_iso(),
            })
            .in_("status", ["extracting", "embedding", "analyzing"])
            .gte("attempts", 3)
            .lt("locked_at", cutoff)
            .execute()
        )
        return len(res.data or [])

    @classmethod
    async def fail_exhausted_stale_jobs(cls, stale_after_minutes: int) -> int:
        return await asyncio.to_thread(cls._fail_exhausted_stale_jobs_sync, stale_after_minutes)

    @staticmethod
    def _get_queue_depth_sync() -> Dict[str, int]:
        sb = get_supabase_admin()
        queued = sb.table("documents").select("id", count="exact").eq("status", "queued").execute()
        processing = (
            sb.table("documents")
            .select("id", count="exact")
            .in_("status", ["extracting", "embedding", "analyzing"])
            .execute()
        )
        return {
            "queued": int(queued.count or 0),
            "processing": int(processing.count or 0),
        }

    @classmethod
    async def get_queue_depth(cls) -> Dict[str, int]:
        return await asyncio.to_thread(cls._get_queue_depth_sync)

    # ------------------------------------------------------------------
    # Supabase Storage (Private Bucket)
    # ------------------------------------------------------------------
    @staticmethod
    def _upload_to_storage_sync(storage_path: str, local_file_path: str, content_type: str = "application/octet-stream") -> None:
        sb = get_supabase_admin()
        bucket = settings.SUPABASE_STORAGE_BUCKET
        with open(local_file_path, "rb") as f:
            sb.storage.from_(bucket).upload(
                path=storage_path,
                file=f,
                file_options={"content-type": content_type, "upsert": "true"},
            )

    @classmethod
    async def upload_to_storage(cls, storage_path: str, local_file_path: str, content_type: str = "application/octet-stream") -> None:
        await asyncio.to_thread(cls._upload_to_storage_sync, storage_path, local_file_path, content_type)

    @staticmethod
    def _download_from_storage_sync(storage_path: str, dest_path: str) -> None:
        sb = get_supabase_admin()
        bucket = settings.SUPABASE_STORAGE_BUCKET
        data = sb.storage.from_(bucket).download(storage_path)
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        with open(dest_path, "wb") as f:
            f.write(data)

    @classmethod
    async def download_from_storage(cls, storage_path: str, dest_path: str) -> None:
        await asyncio.to_thread(cls._download_from_storage_sync, storage_path, dest_path)

    @staticmethod
    def _delete_from_storage_sync(storage_path: str) -> None:
        if not storage_path:
            return
        try:
            sb = get_supabase_admin()
            bucket = settings.SUPABASE_STORAGE_BUCKET
            sb.storage.from_(bucket).remove([storage_path])
        except Exception as exc:
            logger.warning("Idempotent storage delete warning for %s: %s", storage_path, exc)

    @classmethod
    async def delete_from_storage(cls, storage_path: str) -> None:
        await asyncio.to_thread(cls._delete_from_storage_sync, storage_path)
