"""Helper Rekap PSB Teknisi -> Google Sheets (per-teknisi sheet berdasarkan NIK)."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("telegram-autosender.gsheet")

PSB_GSHEET_ID = "1KtL_7-V6T_SlKME_BiiK5FRZXSmIEDaQ60yEY8fZZ4g"
PSB_GSHEET_URL = (
    f"https://docs.google.com/spreadsheets/d/{PSB_GSHEET_ID}/edit?gid=1903992337#gid=1903992337"
)


def parse_tech_psb_report(raw_text: str) -> dict[str, str]:
    """Parse laporan Rekap PSB teknisi (mendukung paste ADING maupun format key-value ringkas)."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Laporan kosong. Silakan kirim data order PSB.")

    fields: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^\s*([A-Za-z0-9 _./-]+?)\s*[:=]\s*(.*)$", line)
        if not m:
            continue
        k = re.sub(r"\s+", " ", m.group(1).strip().upper())
        v = m.group(2).strip()
        if k and v and v not in ("-", "--") and k not in fields:
            fields[k] = v

    sc = (
        fields.get("SC")
        or fields.get("NO SC")
        or fields.get("NO. SC")
        or fields.get("NO AO")
        or fields.get("AO")
        or fields.get("NO ORDER")
        or ""
    ).strip()
    wonum = (
        fields.get("WONUM")
        or fields.get("NO WONUM")
        or fields.get("NO WO")
        or fields.get("WO")
        or ""
    ).strip().upper()
    tipe_order = (
        fields.get("TIPE ORDER")
        or fields.get("TYPE ORDER")
        or fields.get("JENIS ORDER")
        or fields.get("TIPE")
        or ""
    ).strip().upper()
    nama_customer = (
        fields.get("NAMA COSTUMER")
        or fields.get("NAMA CUSTOMER")
        or fields.get("CUSTOMER NAME")
        or fields.get("NAMA PELANGGAN")
        or fields.get("PELANGGAN")
        or fields.get("NAMA")
        or ""
    ).strip()
    qr_pelanggan = (
        fields.get("QR PELANGGAN")
        or fields.get("QR DROPCORE")
        or fields.get("QR DC")
        or fields.get("LABEL DC")
        or fields.get("DROPCORE")
        or ""
    ).strip().upper()
    qr_odp = (
        fields.get("QR ODP")
        or fields.get("ODP QR")
        or fields.get("LABEL ODP")
        or ""
    ).strip().upper()

    # Fallback regex jika teknisi menempel teks bebas tanpa label eksplisit
    if not wonum:
        m_wo = re.search(r"\b(WO\d{6,})\b", text, re.IGNORECASE)
        if m_wo:
            wonum = m_wo.group(1).upper()
    if not sc:
        m_sc = re.search(r"\b((?:AO|PDA|MO|DO)[A-Za-z0-9]{10,})\b", text)
        if m_sc:
            sc = m_sc.group(1)

    if not sc and not wonum:
        raise ValueError(
            "Nomor SC / AO atau WONUM tidak ditemukan.\n"
            "Pastikan minimal mencantumkan SC atau WONUM."
        )

    if not tipe_order:
        if sc.upper().startswith("PDA"):
            tipe_order = "PDA"
        elif sc.upper().startswith("MO"):
            tipe_order = "MODIFY"
        else:
            tipe_order = "CREATE"

    return {
        "sc": sc,
        "wonum": wonum,
        "tipe_order": tipe_order,
        "nama_customer": nama_customer,
        "qr_pelanggan": qr_pelanggan,
        "qr_odp": qr_odp,
    }


def _save_local_rekap(state_dir: Path, entry: dict[str, Any]) -> None:
    path = state_dir / "tech_psb_rekap.json"
    items: list[dict[str, Any]] = []
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                items = [x for x in loaded if isinstance(x, dict)]
        except Exception:
            items = []
    items.insert(0, entry)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(items[:300], ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("Gagal menyimpan tech_psb_rekap.json: %s", exc)


async def submit_tech_psb_to_gsheet(
    state_dir: Path,
    tz: Any,
    *,
    nik: str,
    nama_teknisi: str,
    report: dict[str, str],
) -> dict[str, Any]:
    """Catat laporan Rekap PSB teknisi secara lokal dan kirim ke sheet masing-masing di Google Sheets."""
    now = datetime.now(tz)
    tanggal_str = now.strftime("%Y-%m-%d")
    clean_nik = str(nik or "").strip()
    clean_nama = str(nama_teknisi or "").strip()

    payload = {
        "secret": os.getenv("PSB_GSHEET_SECRET", "ading-psb-rekap-2026").strip(),
        "spreadsheet_id": os.getenv("PSB_GSHEET_ID", PSB_GSHEET_ID).strip() or PSB_GSHEET_ID,
        "tanggal": tanggal_str,
        "nik": clean_nik,
        "nama_teknisi": clean_nama,
        "sc": report.get("sc", ""),
        "wonum": report.get("wonum", ""),
        "tipe_order": report.get("tipe_order", "CREATE"),
        "nama_customer": report.get("nama_customer", ""),
        "qr_pelanggan": report.get("qr_pelanggan", ""),
        "qr_odp": report.get("qr_odp", ""),
    }

    webhook_url = os.getenv("PSB_GSHEET_WEBHOOK_URL", "").strip()
    synced = False
    sheet_name = f"{clean_nik} {clean_nama}".strip()
    message = "Tersimpan lokal (PSB_GSHEET_WEBHOOK_URL belum diatur di .env)."

    if webhook_url:
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=25.0) as client:
                resp = await client.post(webhook_url, json=payload)
            if resp.status_code == 200:
                try:
                    data = resp.json()
                except Exception:
                    data = {"ok": "ok" in resp.text.lower()}
                if isinstance(data, dict) and data.get("ok"):
                    synced = True
                    sheet_name = str(data.get("sheet") or sheet_name)
                    message = str(data.get("message") or f"Berhasil masuk ke sheet {sheet_name}")
                else:
                    err = data.get("error") if isinstance(data, dict) else resp.text[:160]
                    message = f"Gagal tulis ke Google Sheet: {err}"
            else:
                message = f"Google Sheet webhook HTTP {resp.status_code}"
        except Exception as exc:
            logger.warning("[GSHEET-PSB] Gagal kirim ke webhook: %s", exc)
            message = f"Gagal koneksi ke Google Sheet: {exc}"

    entry = {
        "recorded_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "tanggal": tanggal_str,
        "nik": clean_nik,
        "nama_teknisi": clean_nama,
        "sheet": sheet_name,
        "synced": synced,
        "message": message,
        **report,
    }
    _save_local_rekap(state_dir, entry)
    return {
        "ok": True,
        "synced": synced,
        "sheet": sheet_name,
        "tanggal": tanggal_str,
        "message": message,
        "report": report,
    }
