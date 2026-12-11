import time
from typing import List, Optional
import psutil


class AppMetrics:
    def __init__(self) -> None:
        self.start_time: float = time.monotonic()
        self.startup_duration_seconds: float = 0.0
        self.embedding_model_loaded: bool = False
        self.schema_check_passed: bool = False
        self.schema_missing_tables: List[str] = []
        self.in_flight_llm_calls: int = 0
        self.keepalive_success: int = 0
        self.keepalive_failure: int = 0
        self.last_heartbeat_at: Optional[str] = None
        self.worker_running: bool = False
        self.worker_active_jobs: int = 0

    @property
    def uptime_seconds(self) -> float:
        return round(time.monotonic() - self.start_time, 2)

    @staticmethod
    def get_rss_mb() -> float:
        try:
            proc = psutil.Process()
            return round(proc.memory_info().rss / (1024 * 1024), 2)
        except Exception:
            return 0.0


metrics = AppMetrics()
