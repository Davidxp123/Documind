import logging
from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.auth import AuthenticatedUser, get_current_user
from app.models.schemas import SessionCreate, SessionResponse, WorkspaceCreate, WorkspaceResponse
from app.services.pinecone_store import pinecone_store
from app.services.supabase_db import SupabaseDBService

logger = logging.getLogger("docmind.workspaces")
router = APIRouter()


@router.post("/", response_model=WorkspaceResponse)
async def create_workspace(
    payload: WorkspaceCreate,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    return {
        "id": "default",
        "name": payload.name or "Default Workspace",
        "description": payload.description,
    }


@router.get("/", response_model=list[WorkspaceResponse])
async def list_workspaces(current_user: AuthenticatedUser = Depends(get_current_user)):
    return [
        {
            "id": "default",
            "name": "Default Workspace",
            "description": None,
        }
    ]


@router.post("/{workspace_id}/sessions", response_model=SessionResponse)
async def create_workspace_session(
    workspace_id: str,
    payload: SessionCreate,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        session = await SupabaseDBService.create_session(
            user_id=current_user.id,
            name=payload.name.strip() or "New Session",
        )
        return session
    except Exception as exc:
        logger.error("create_workspace_session failed: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to create session")


@router.get("/{workspace_id}/sessions", response_model=list[SessionResponse])
async def list_workspace_sessions(
    workspace_id: str,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        return await SupabaseDBService.list_sessions(
            user_id=current_user.id,
            limit=limit,
            offset=offset,
        )
    except Exception as exc:
        logger.error("list_workspace_sessions failed: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch sessions")


@router.patch("/{workspace_id}/sessions/{session_id}", response_model=SessionResponse)
async def update_workspace_session(
    workspace_id: str,
    session_id: str,
    payload: SessionCreate,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    session = await SupabaseDBService.update_session(
        session_id=session_id,
        user_id=current_user.id,
        name=payload.name.strip() or "Session",
    )
    if not session:
        raise HTTPException(status_code=404, detail="Session not found or access denied")
    return session


@router.delete("/{workspace_id}/sessions/{session_id}")
async def delete_workspace_session(
    workspace_id: str,
    session_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    existing = await SupabaseDBService.get_session(session_id=session_id, user_id=current_user.id)
    if not existing:
        raise HTTPException(status_code=404, detail="Session not found")

    try:
        docs = await SupabaseDBService.list_session_documents(
            session_id=session_id,
            user_id=current_user.id,
            limit=200,
        )
        for doc in docs:
            try:
                await pinecone_store.delete_document_chunks(current_user.id, doc["id"])
            except Exception as vec_err:
                logger.warning("Vector cleanup warning for doc %s: %s", doc["id"], vec_err)

            storage_path = doc.get("storage_path") or (doc.get("metadata") or {}).get("storage_path")
            if storage_path:
                await SupabaseDBService.delete_from_storage(storage_path)
    except Exception as exc:
        logger.warning("Session document cleanup warning for %s: %s", session_id, exc)

    await SupabaseDBService.delete_session(session_id=session_id, user_id=current_user.id)
    return {"message": "Session deleted"}
