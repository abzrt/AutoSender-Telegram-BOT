"""Bridge lokal (IP Indonesia) untuk mengeksekusi Take Ownership + Create WO di OSS Incident.

Cara pakai:
  Jalankan `start_oss_bridge.bat` di PC Windows Anda (jaringan Indonesia).
  Script ini melakukan polling ringan ke bot Railway (/api/oss/next) tanpa perlu port forwarding/VPN/ngrok.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

import httpx

from oss_worker import OssIncidentWorker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
)
logger = logging.getLogger("oss-bridge")

RAILWAY_BOT_URL = os.getenv("OSS_RAILWAY_URL", "https://bot-production-a5484be7.up.railway.app").rstrip("/")
BRIDGE_API_KEY = os.getenv("ADING_API_KEY", "ading-wfm-2026-telkom").strip()
POLL_INTERVAL_SEC = float(os.getenv("OSS_BRIDGE_POLL_SEC", "2.0"))


def _detect_local_chrome() -> str:
    if os.getenv("OSS_CHROME_PATH", "").strip():
        return os.getenv("OSS_CHROME_PATH", "").strip()
    for p in (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ):
        if Path(p).exists():
            return p
    return ""


async def main() -> None:
    chrome = _detect_local_chrome()
    if chrome:
        os.environ["OSS_CHROME_PATH"] = chrome
    state_dir = Path(__file__).resolve().parent / ".oss_bridge_state"
    worker = OssIncidentWorker(state_dir)
    headers = {"X-Ading-Key": BRIDGE_API_KEY}

    logger.info("OSS Local Bridge aktif -> polling %s/api/oss/next (Chrome=%s)", RAILWAY_BOT_URL, chrome or "playwright-default")
    async with httpx.AsyncClient(timeout=30.0, headers=headers) as client:
        while True:
            try:
                r = await client.get(f"{RAILWAY_BOT_URL}/api/oss/next")
                if r.status_code == 200:
                    data = r.json() or {}
                    job = data.get("job")
                    if isinstance(job, dict) and job.get("job_id") and job.get("inc"):
                        job_id = str(job["job_id"])
                        inc = str(job["inc"]).strip().upper()
                        logger.info("Menerima job %s -> %s", job_id, inc)
                        try:
                            res = await worker.create_wo_for_incident(inc, use_bridge=False)
                            payload = {"job_id": job_id, **res}
                            logger.info("Job %s selesai: %s", job_id, res.get("message"))
                        except Exception as exc:
                            payload = {"job_id": job_id, "ok": False, "inc": inc, "error": str(exc)}
                            logger.error("Job %s gagal: %s", job_id, exc)
                        await client.post(f"{RAILWAY_BOT_URL}/api/oss/result", json=payload)
                elif r.status_code != 404:
                    logger.warning("Poll HTTP %s: %s", r.status_code, r.text[:160])
            except Exception as exc:
                logger.warning("Poll error (coba lagi): %s", exc)
            await asyncio.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    asyncio.run(main())
