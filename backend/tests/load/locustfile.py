"""
Locust load test for DocuMind.

Usage:
    pip install -r requirements-dev.txt
    cd backend/tests/load
    LOCUST_AUTH_TOKEN=<supabase-jwt> locust -f locustfile.py --host https://your-service.onrender.com
"""
import os
import time
import uuid

from locust import HttpUser, between, task

# Minimal valid 1-page PDF bytes
SAMPLE_PDF = (
    b"%PDF-1.4\n1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj\n"
    b"2 0 obj<< /Type /Pages /Kids [3 0 R] /Count 1 >>endobj\n"
    b"3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R >>endobj\n"
    b"4 0 obj<< /Length 44 >>stream\nBT /F1 12 Tf 10 100 Td (DocuMind Load Test) Tj ET\nendstream\nendobj\n"
    b"xref\n0 5\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n"
    b"0000000115 00000 n \n0000000202 00000 n \ntrailer<< /Size 5 /Root 1 0 R >>\nstartxref\n295\n%%EOF\n"
)


class DocuMindUser(HttpUser):
    wait_time = between(1, 3)

    def on_start(self):
        self.token = os.getenv("LOCUST_AUTH_TOKEN", "")
        if not self.token:
            supabase_url = os.getenv("SUPABASE_URL", "").rstrip("/")
            anon_key = os.getenv("SUPABASE_ANON_KEY", "")
            email = os.getenv("LOCUST_TEST_EMAIL", "")
            password = os.getenv("LOCUST_TEST_PASSWORD", "")
            if supabase_url and anon_key and email and password:
                resp = self.client.post(
                    f"{supabase_url}/auth/v1/token?grant_type=password",
                    headers={"apikey": anon_key, "Content-Type": "application/json"},
                    json={"email": email, "password": password},
                    name="supabase_login",
                )
                if resp.status_code == 200:
                    self.token = resp.json().get("access_token", "")
        self.headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}

    @task
    def end_to_end_session_flow(self):
        if not self.token:
            self.client.get("/health")
            return

        # 1. Create session
        s_name = f"load-{uuid.uuid4().hex[:6]}"
        resp = self.client.post(
            "/api/v1/workspaces/default/sessions",
            json={"name": s_name},
            headers=self.headers,
            name="create_session",
        )
        if resp.status_code != 200:
            return
        session_id = resp.json()["id"]

        try:
            # 2. Upload small PDF
            files = {"file": ("load_test.pdf", SAMPLE_PDF, "application/pdf")}
            data = {"workspace_id": "default", "session_id": session_id}
            up_resp = self.client.post(
                "/api/v1/documents/upload",
                data=data,
                files=files,
                headers=self.headers,
                name="upload_pdf",
            )
            if up_resp.status_code not in (200, 202):
                return
            doc_id = up_resp.json()["doc"]["id"]

            # 3. Poll until ready or failed (max 60s)
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                st = self.client.get(
                    f"/api/v1/documents/{doc_id}/status",
                    headers=self.headers,
                    name="poll_status",
                )
                if st.status_code == 200:
                    status = st.json().get("status", "")
                    if status in ("ready", "completed", "failed"):
                        break
                time.sleep(2)

            # 4. Send 3 chat messages
            for q in (
                "What does this document say?",
                "Summarize the key point briefly.",
                "Give me a 1-sentence overview.",
            ):
                self.client.post(
                    "/api/v1/documents/query",
                    json={
                        "workspace_id": "default",
                        "session_id": session_id,
                        "query": q,
                        "doc_ids": [doc_id],
                    },
                    headers=self.headers,
                    name="chat_query",
                )
        finally:
            # 5. Delete session
            self.client.delete(
                f"/api/v1/workspaces/default/sessions/{session_id}",
                headers=self.headers,
                name="delete_session",
            )
