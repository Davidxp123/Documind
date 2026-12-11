import asyncio
import json
import logging
import os
import uuid
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.core.auth import AuthenticatedUser, get_current_user
from app.core.config import settings
from app.core.rate_limit import rate_limiter
from app.models.schemas import ChatMessageResponse, ChatQueryRequest, DocumentResponse
from app.services.file_validation import (
    extract_and_validate_extension,
    sanitize_filename,
    stream_upload_to_temp,
    validate_magic_bytes,
)
from app.services.groq_client import LLMProviderError, groq_client
from app.services.pinecone_store import pinecone_store
from app.services.supabase_db import SupabaseDBService

logger = logging.getLogger("docmind.documents")
router = APIRouter()


class DocumentRenameRequest(BaseModel):
    filename: str


def map_status_to_stage(status: Optional[str]) -> Tuple[int, str]:
    s = (status or "queued").lower().strip()
    if s in ("queued", "pending"):
        return 1, "Upload Complete"
    if s in ("extracting", "processing"):
        return 2, "Extraction"
    if s == "embedding":
        return 3, "Embedding"
    if s == "analyzing":
        return 4, "Analysis"
    if s in ("ready", "completed"):
        return 5, "Ready"
    if s.startswith("failed"):
        return 0, "Failed"
    return 1, "Upload Complete"


def format_doc_response(doc: Dict[str, Any]) -> Dict[str, Any]:
    meta = doc.get("metadata") or {}
    status = doc.get("status", "queued")
    stage, stage_label = map_status_to_stage(status)
    return {
        "id": doc.get("id"),
        "session_id": doc.get("session_id"),
        "workspace_id": "default",
        "filename": doc.get("filename"),
        "file_type": doc.get("file_type") or "",
        "file_size": doc.get("size_bytes") or meta.get("file_size", 0),
        "status": status,
        "stage": stage,
        "stage_label": stage_label,
        "error": doc.get("error"),
        "page_count": doc.get("page_count") or meta.get("page_count", 0),
        "chunk_count": doc.get("chunk_count") or meta.get("chunk_count", 0),
        "summary": doc.get("summary") or meta.get("summary"),
        "keywords": doc.get("keywords") or meta.get("keywords") or [],
        "timeline": meta.get("timeline") or [],
        "entities": meta.get("entities") or [],
        "metadata": meta,
        "created_at": doc.get("created_at"),
    }


@router.post("/upload")
async def upload_document(
    request: Request,
    workspace_id: str = Form("default"),
    session_id: str = Form(...),
    file: UploadFile = File(...),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    # 1. Per-user upload rate limit
    allowed, retry_after = await rate_limiter.check(
        f"upload:{current_user.id}",
        limit=settings.UPLOAD_RATE_LIMIT_PER_HOUR,
        window_seconds=3600,
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Upload rate limit exceeded. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )

    # 2. Validate Content-Length before reading body
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > settings.max_upload_bytes + (512 * 1024):
                raise HTTPException(
                    status_code=413,
                    detail=f"File exceeds maximum allowed size of {settings.MAX_UPLOAD_MB} MB.",
                )
        except ValueError:
            pass

    # 3. Validate extension & sanitize filename
    raw_name = file.filename or "document.txt"
    ext = extract_and_validate_extension(raw_name)
    safe_name = sanitize_filename(raw_name)

    # 4. Enforce per-session and per-user document limits
    session_count = await SupabaseDBService.count_session_documents(session_id, current_user.id)
    if session_count >= settings.MAX_DOCS_PER_SESSION:
        raise HTTPException(
            status_code=400,
            detail=f"Session document limit reached ({settings.MAX_DOCS_PER_SESSION} documents max).",
        )
    user_count = await SupabaseDBService.count_user_documents(current_user.id)
    if user_count >= settings.MAX_DOCS_PER_USER:
        raise HTTPException(
            status_code=400,
            detail=f"Account document limit reached ({settings.MAX_DOCS_PER_USER} documents max).",
        )

    doc_id = str(uuid.uuid4())
    os.makedirs(settings.TEMP_DIR, exist_ok=True)
    temp_path = os.path.join(settings.TEMP_DIR, f"{doc_id}_{safe_name}")
    storage_path = f"{current_user.id}/{doc_id}/{safe_name}"

    try:
        # 5. Stream upload to temp file in 1 MB chunks
        size_bytes = await stream_upload_to_temp(
            file,
            temp_path,
            max_bytes=settings.max_upload_bytes,
            chunk_size=1024 * 1024,
        )

        # 6. Validate real file type via magic bytes
        await asyncio.to_thread(validate_magic_bytes, temp_path, ext)

        # 7. Upload to private Supabase Storage bucket
        content_type = file.content_type or "application/octet-stream"
        await SupabaseDBService.upload_to_storage(storage_path, temp_path, content_type=content_type)

        # 8. Insert queued document record
        doc = await SupabaseDBService.create_document(
            session_id=session_id,
            user_id=current_user.id,
            filename=safe_name,
            file_type=ext,
            size_bytes=size_bytes,
            storage_path=storage_path,
            doc_id=doc_id,
        )
        return {
            "message": "Upload started",
            "doc": format_doc_response(doc),
        }
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


@router.get("/{doc_id}/status")
async def get_document_status(
    doc_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    doc = await SupabaseDBService.get_document(doc_id, user_id=current_user.id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    formatted = format_doc_response(doc)
    return {
        "id": formatted["id"],
        "status": formatted["status"],
        "stage": formatted["stage"],
        "stage_label": formatted["stage_label"],
        "error": formatted["error"],
        "page_count": formatted["page_count"],
        "chunk_count": formatted["chunk_count"],
    }


@router.post("/{doc_id}/retry")
async def retry_document_processing(
    doc_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    doc = await SupabaseDBService.get_document(doc_id, user_id=current_user.id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    await SupabaseDBService.update_document(
        doc_id,
        status="queued",
        error=None,
        attempts=0,
        locked_by=None,
        locked_at=None,
    )
    return {"message": "Document re-processing queued", "status": "queued"}


@router.patch("/{doc_id}/rename", response_model=DocumentResponse)
async def rename_document(
    doc_id: str,
    payload: DocumentRenameRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    doc = await SupabaseDBService.get_document(doc_id, user_id=current_user.id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    new_name = sanitize_filename(payload.filename.strip()) if payload.filename.strip() else ""
    if new_name:
        updated = await SupabaseDBService.update_document(doc_id, filename=new_name)
        return format_doc_response(updated or doc)
    return format_doc_response(doc)


@router.get("/workspace/{workspace_id}", response_model=list[DocumentResponse])
async def list_workspace_documents(
    workspace_id: str,
    limit: int = Query(50, ge=1, le=200),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    sessions = await SupabaseDBService.list_sessions(user_id=current_user.id, limit=limit)
    results = await asyncio.gather(
        *[
            SupabaseDBService.list_session_documents(session_id=s["id"], user_id=current_user.id)
            for s in sessions
        ],
        return_exceptions=True,
    )
    all_docs: List[Dict[str, Any]] = []
    for res in results:
        if isinstance(res, list):
            all_docs.extend(format_doc_response(d) for d in res)
    return all_docs


@router.delete("/{doc_id}")
async def delete_document(
    doc_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    doc = await SupabaseDBService.get_document(doc_id, user_id=current_user.id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    await pinecone_store.delete_document_chunks(current_user.id, doc_id)

    storage_path = doc.get("storage_path") or (doc.get("metadata") or {}).get("storage_path")
    if storage_path:
        await SupabaseDBService.delete_from_storage(storage_path)

    await SupabaseDBService.delete_document(doc_id, user_id=current_user.id)
    return {"message": "Document deleted"}


async def _prepare_query_context(
    payload: ChatQueryRequest,
    user_id: str,
) -> Tuple[List[str], List[str], List[Dict[str, Any]], List[Dict[str, str]], List[Dict[str, str]]]:
    if not payload.session_id:
        raise HTTPException(status_code=400, detail="session_id is required")

    session = await SupabaseDBService.get_session(payload.session_id, user_id=user_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found or unauthorized")

    session_docs, recent_messages = await asyncio.gather(
        SupabaseDBService.list_session_documents(session_id=payload.session_id, user_id=user_id),
        SupabaseDBService.list_session_messages(
            session_id=payload.session_id,
            user_id=user_id,
            limit=settings.MAX_CHAT_HISTORY_TURNS * 2,
        ),
    )

    scoped_docs = session_docs
    if payload.doc_ids:
        allowed_ids = set(payload.doc_ids)
        scoped_docs = [d for d in session_docs if d["id"] in allowed_ids]

    query_lower = payload.query.strip().lower()
    targeted_docs = []
    for doc in scoped_docs:
        fname = (doc.get("filename") or "").lower()
        base_name = os.path.splitext(fname)[0]
        if fname and (fname in query_lower or (len(base_name) > 2 and base_name in query_lower)):
            targeted_docs.append(doc)

    snippets: List[str] = []
    seen_keys = set()
    documents: List[str] = []
    metadatas: List[Dict[str, Any]] = []

    vector_doc_ids = [d["id"] for d in scoped_docs] if scoped_docs else None
    if vector_doc_ids:
        # Prioritize targeted docs if user explicitly named them
        query_doc_ids = [d["id"] for d in targeted_docs] if targeted_docs else vector_doc_ids
        vec_res = await pinecone_store.query(
            user_id=user_id,
            session_id=payload.session_id,
            query_text=payload.query,
            top_k=settings.TOP_K,
            doc_ids=query_doc_ids,
        )
        raw_docs = vec_res.get("documents") or []
        raw_metas = vec_res.get("metadatas") or []
        if raw_docs and isinstance(raw_docs[0], list):
            raw_docs = raw_docs[0]
        if raw_metas and isinstance(raw_metas[0], list):
            raw_metas = raw_metas[0]

        documents = [t if isinstance(t, str) else str(t) for t in raw_docs[: settings.TOP_K]]
        metadatas = list(raw_metas[: settings.TOP_K])

        for idx, text_value in enumerate(documents):
            meta = metadatas[idx] if idx < len(metadatas) else {}
            page = meta.get("page", "?")
            doc_filename = meta.get("filename", "Document")
            key = f"{doc_filename}_{page}_{text_value[:40]}"
            if key not in seen_keys:
                seen_keys.add(key)
                snippets.append(f"[{doc_filename} - Page {page}]: {text_value[:600].replace(chr(10), ' ')}")

    # Summary fallback if vector search returned no snippets
    if not snippets and scoped_docs:
        for doc in scoped_docs[:4]:
            summary = doc.get("summary") or (doc.get("metadata") or {}).get("summary")
            if summary:
                snippets.append(f"[{doc['filename']} - Summary]: {summary[:600]}")

    citations: List[Dict[str, Any]] = []
    for meta in metadatas[:4]:
        if isinstance(meta, dict) and "filename" in meta:
            citations.append(
                {
                    "doc_id": meta.get("document_id") or meta.get("doc_id"),
                    "filename": meta.get("filename"),
                }
            )
    for doc in targeted_docs:
        if not any(c.get("filename") == doc["filename"] for c in citations):
            citations.append({"doc_id": doc["id"], "filename": doc["filename"]})

    history = [
        {"role": m["role"], "content": m["content"]}
        for m in recent_messages
        if m.get("role") in ("user", "assistant") and m.get("content")
    ]
    return snippets, documents, metadatas, citations, history


async def _persist_chat_turn(
    session_id: str,
    user_id: str,
    query: str,
    answer: str,
    citations: List[Dict[str, Any]],
) -> None:
    try:
        await SupabaseDBService.create_message(
            session_id=session_id,
            user_id=user_id,
            role="user",
            content=query,
        )
        await SupabaseDBService.create_message(
            session_id=session_id,
            user_id=user_id,
            role="assistant",
            content=answer,
            sources=citations,
        )
    except Exception as exc:
        logger.error("Failed to persist chat messages for session %s: %s", session_id, exc)


@router.post("/query")
async def workspace_query(
    payload: ChatQueryRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    allowed, retry_after = await rate_limiter.check(
        f"chat:{current_user.id}",
        limit=settings.CHAT_RATE_LIMIT_PER_MIN,
        window_seconds=60,
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Chat rate limit exceeded. Please slow down.",
            headers={"Retry-After": str(retry_after)},
        )

    snippets, documents, metadatas, citations, history = await _prepare_query_context(
        payload, current_user.id
    )

    try:
        answer = await groq_client.generate_answer_async(payload.query, snippets, history=history)
    except LLMProviderError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    # Persist asynchronously without delaying the HTTP response
    asyncio.create_task(
        _persist_chat_turn(payload.session_id, current_user.id, payload.query, answer, citations)
    )

    return {"answer": answer, "results": {"documents": documents, "metadatas": metadatas}}


@router.post("/query/stream")
async def workspace_query_stream(
    payload: ChatQueryRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    allowed, retry_after = await rate_limiter.check(
        f"chat:{current_user.id}",
        limit=settings.CHAT_RATE_LIMIT_PER_MIN,
        window_seconds=60,
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Chat rate limit exceeded. Please slow down.",
            headers={"Retry-After": str(retry_after)},
        )

    snippets, _documents, _metadatas, citations, history = await _prepare_query_context(
        payload, current_user.id
    )

    async def event_generator():
        chunks: List[str] = []
        try:
            async for token in groq_client.stream_answer_async(payload.query, snippets, history=history):
                chunks.append(token)
                yield f"data: {json.dumps({'token': token})}\n\n"
            yield f"data: {json.dumps({'done': True, 'citations': citations})}\n\n"
        except asyncio.CancelledError:
            # Client disconnected mid-stream
            pass
        except Exception as exc:
            logger.error("Streaming query error: %s", exc)
            yield f"data: {json.dumps({'error': 'AI service temporarily unavailable. Please try again.'})}\n\n"
        finally:
            full_answer = "".join(chunks).strip()
            if full_answer and payload.session_id:
                asyncio.create_task(
                    _persist_chat_turn(
                        payload.session_id,
                        current_user.id,
                        payload.query,
                        full_answer,
                        citations,
                    )
                )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/session/{session_id}/messages", response_model=list[ChatMessageResponse])
async def list_session_messages(
    session_id: str,
    limit: int = Query(50, ge=1, le=200),
    before: Optional[str] = Query(None),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    messages = await SupabaseDBService.list_session_messages(
        session_id=session_id,
        user_id=current_user.id,
        limit=limit,
        before=before,
    )
    return [
        {
            "id": m["id"],
            "session_id": m["session_id"],
            "role": m["role"],
            "content": m["content"],
            "sources": m.get("sources") or [],
            "citations": m.get("sources") or [],
            "created_at": m.get("created_at"),
            "timestamp": m.get("created_at"),
        }
        for m in messages
    ]


@router.get("/session/{session_id}/documents", response_model=list[DocumentResponse])
async def list_session_documents(
    session_id: str,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    docs = await SupabaseDBService.list_session_documents(
        session_id=session_id,
        user_id=current_user.id,
        limit=limit,
        offset=offset,
    )
    return [format_doc_response(d) for d in docs]
