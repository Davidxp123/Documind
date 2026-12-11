#!/usr/bin/env python3
"""
Verify Supabase configuration, tables, storage bucket, and worker RPC.
Run from backend/:
    python scripts/verify_supabase.py
"""
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from supabase import create_client


def main() -> int:
    backend_dir = Path(__file__).resolve().parents[1]
    env_file = backend_dir / ".env"
    if env_file.exists():
        load_dotenv(env_file)
    else:
        load_dotenv()

    all_passed = True

    def report(name: str, ok: bool, detail: str = "") -> None:
        nonlocal all_passed
        status = "PASS" if ok else "FAIL"
        if not ok:
            all_passed = False
        suffix = f" - {detail}" if detail else ""
        print(f"[{status}] {name}{suffix}")

    supabase_url = os.getenv("SUPABASE_URL", "").strip()
    service_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    bucket_name = os.getenv("SUPABASE_STORAGE_BUCKET", "documents").strip() or "documents"

    report("Env: SUPABASE_URL", bool(supabase_url))
    report("Env: SUPABASE_SERVICE_ROLE_KEY", bool(service_key))

    if not supabase_url or not service_key:
        print("\nCannot continue without SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY.")
        return 1

    try:
        sb = create_client(supabase_url, service_key)
        report("Supabase client init", True)
    except Exception as exc:
        report("Supabase client init", False, str(exc))
        return 1

    # Check tables
    for table in ("sessions", "documents", "messages"):
        try:
            sb.table(table).select("id").limit(1).execute()
            report(f"Table: public.{table}", True)
        except Exception as exc:
            report(
                f"Table: public.{table}",
                False,
                f"{exc} (run backend/schema.sql in Supabase SQL Editor)",
            )

    # Check storage bucket
    try:
        buckets = sb.storage.list_buckets()
        bucket_names = [
            b.name if hasattr(b, "name") else b.get("name")
            for b in (buckets or [])
        ]
        if bucket_name in bucket_names:
            report(f"Storage bucket: {bucket_name}", True)
        else:
            report(
                f"Storage bucket: {bucket_name}",
                False,
                f"Bucket not found (available: {bucket_names}). Create a private bucket named '{bucket_name}' in Supabase Storage.",
            )
    except Exception as exc:
        report(f"Storage bucket: {bucket_name}", False, str(exc))

    # Check RPC claim_next_document_job
    try:
        sb.rpc(
            "claim_next_document_job",
            {"p_worker": "verify_supabase_probe", "p_stale_after": "10 minutes"},
        ).execute()
        report("RPC: claim_next_document_job", True)
    except Exception as exc:
        report(
            "RPC: claim_next_document_job",
            False,
            f"{exc} (run backend/schema.sql in Supabase SQL Editor)",
        )

    print("\nOverall:", "PASS" if all_passed else "FAIL")
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())
