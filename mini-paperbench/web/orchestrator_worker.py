"""독립 실행 오케스트레이터 워커(k8s/41-orchestrator.yaml).

웹 Pod를 다중 복제본(replicas >= 2)으로 수평 확장할 때 작업 진행 루프(orchestrator.tick)가
겹쳐 실행되지 않도록 웹 프로세스와 분리해 단일 복제본으로 돌린다.
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import time
from pathlib import Path

from web import auth, db, orchestrator, records, store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("orchestrator-worker")

TICK_SEC = float(os.environ.get("ORCHESTRATOR_TICK_SEC", "5"))
HEARTBEAT_PATH = Path(os.environ.get("ORCHESTRATOR_HEARTBEAT", "/tmp/orchestrator_heartbeat"))

_stop = False


def _handle_stop(signum, _frame) -> None:
    global _stop
    log.info("received signal %s, shutting down cleanly", signum)
    _stop = True


def _init_db_until_ready() -> None:
    while not _stop:
        try:
            db.engine()
            admin = auth.ensure_accounts()
            for job_id in store.import_legacy(admin["id"] if admin else None):
                job = store.load(job_id)
                records.backfill(job)
                store.save(job)
                log.info("job %s imported from job.json", job_id)
            log.info("database ready (%s)", db.url().split("@")[-1])
            return
        except Exception as e:
            db.reset()
            log.warning("database not ready yet: %s", str(e).splitlines()[0][:200])
            time.sleep(10)


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    _init_db_until_ready()
    log.info("orchestrator worker started (tick=%.1fs)", TICK_SEC)
    while not _stop:
        t0 = time.time()
        try:
            orchestrator.tick()
            HEARTBEAT_PATH.write_text(f"{time.time():.3f}\n", encoding="utf-8")
        except Exception:
            log.exception("orchestrator tick failed")
        elapsed = time.time() - t0
        sleep_for = max(0.5, TICK_SEC - elapsed)
        end = time.time() + sleep_for
        while not _stop and time.time() < end:
            time.sleep(min(0.5, end - time.time()))
    log.info("orchestrator worker stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
