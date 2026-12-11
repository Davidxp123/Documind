import logging
from typing import Optional
from supabase import create_client, Client
from app.core.config import settings

logger = logging.getLogger("docmind.supabase")

supabase_admin: Optional[Client] = None


def init_supabase_admin() -> Optional[Client]:
    global supabase_admin
    if supabase_admin is not None:
        return supabase_admin

    if settings.SUPABASE_URL and settings.SUPABASE_SERVICE_ROLE_KEY:
        try:
            supabase_admin = create_client(settings.SUPABASE_URL, settings.SUPABASE_SERVICE_ROLE_KEY)
            logger.info("Supabase Admin Client initialized")
        except Exception as exc:
            logger.error("Failed to initialize Supabase Admin Client: %s", exc)
            supabase_admin = None
    else:
        logger.warning("SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY not configured")
    return supabase_admin


def get_supabase_admin() -> Client:
    if supabase_admin is None:
        init_supabase_admin()
    if supabase_admin is None:
        raise RuntimeError(
            "Supabase Admin Client is not initialized. Verify SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY."
        )
    return supabase_admin
