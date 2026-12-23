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
PSB_GSHEET_MAIN_URL = (
    "https://docs.google.com/spreadsheets/d/1gFxcbTxFACI7W_9Z-c6LZT9xf-ufswW4qEZuyeIdbcU/edit?gid=0#gid=0"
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


NNK_SNY_TECH_PROFILES: list[tuple[str, str, tuple[str, ...]]] = [
    ("16983839", "ARIFIN", ("ARIFIN",)),
    ("16013401", "AHMAD SYAHRIZAL RAMADHANI", ("DANI", "DHANI", "RAMADHANI", "SYAHRIZAL")),
    ("16040678", "MUHAMMAD RISQI", ("RISQI", "RIZQI")),
    ("16060723", "ANJELO MARTIN WEO", ("ANJELO", "ANJELLO")),
    ("16995717", "MUH. NAZAR ALFATH", ("NAZAR", "ALFATH")),
    ("16031793", "ALIF JUNAIDI", ("ALIF", "JUNAIDI")),
    ("16961127", "ANDI MUHAMMAD RAJAB", ("RAJAB",)),
]


def resolve_nnk_sny_technician(
    nama_tim: str,
    *,
    entity_user_ids: list[int] | None = None,
    tech_users: dict[str, dict[str, str]] | None = None,
) -> tuple[str, str]:
    """Cocokkan NAMA TIM ADING ke (nik, nama) khusus teknisi NNK & SNY."""
    for uid in entity_user_ids or []:
        info = (tech_users or {}).get(str(uid))
        if isinstance(info, dict):
            u_sto = str(info.get("sto") or "").strip().upper()
            u_nik = str(info.get("nik") or "").strip()
            u_name = str(info.get("name") or "").strip()
            if u_nik and u_sto in ("NNK", "SNY"):
                return u_nik, u_name or u_nik

    clean_tim = re.sub(r"\([^)]*\)", " ", nama_tim or "").strip().upper()
    clean_tim = re.sub(r"[^A-Z0-9\s]", " ", clean_tim)
    words = set(w for w in clean_tim.split() if len(w) >= 2)
    if not words:
        return "", ""

    for nik, full_name, aliases in NNK_SNY_TECH_PROFILES:
        if any(a in words for a in aliases):
            return nik, full_name

    for _uid, info in (tech_users or {}).items():
        if not isinstance(info, dict):
            continue
        if str(info.get("sto") or "").strip().upper() not in ("NNK", "SNY"):
            continue
        u_nik = str(info.get("nik") or "").strip()
        u_name = str(info.get("name") or "").strip()
        u_words = set(re.sub(r"[^A-Z0-9\s]", " ", u_name.upper()).split())
        if u_nik and words and words.issubset(u_words):
            return u_nik, u_name
    return "", ""


def parse_ading_done_for_gsheet(text: str) -> dict[str, str] | None:
    """Parse semua pesan update ADING grup (DONE maupun non-DONE) khusus STO NNK/SNY."""
    if not text or not text.strip():
        return None
    fields: dict[str, str] = {}
    for raw_line in text.splitlines():
        m = re.match(r"^\s*([A-Za-z0-9 _./-]+?)\s*:\s*(.*)$", raw_line)
        if not m:
            continue
        k = re.sub(r"\s+", " ", m.group(1).strip().upper())
        v = m.group(2).strip()
        if k and k not in fields:
            fields[k] = v

    nama_tim = (fields.get("NAMA TIM") or fields.get("TEKNISI") or "").strip()
    if not nama_tim or nama_tim in ("-", "--"):
        return None

    sto = (fields.get("STO") or "").strip().upper()
    if sto and sto not in ("NNK", "SNY"):
        return None

    try:
        report = parse_tech_psb_report(text)
    except ValueError:
        return None

    return {
        **report,
        "sto": sto,
        "status": (fields.get("STATUS") or "").strip().upper(),
        "is_done": _is_ading_done_status(fields.get("STATUS") or "", text),
        "nama_tim": nama_tim,
    }


def _is_ading_done_status(status: str, raw_text: str = "") -> bool:
    st = str(status or "").strip().upper()
    if st == "DONE":
        return True
    first_line = next((ln.strip().upper() for ln in (raw_text or "").splitlines() if ln.strip()), "")
    return first_line == "DONE" or first_line.startswith("DONE ")


def _order_dedup_key(parsed: dict[str, Any]) -> str:
    """Kunci deduplikasi order: prioritaskan nomor SC agar WONUM berbeda untuk SC sama tidak dobel."""
    sc = str(parsed.get("sc") or "").strip().upper()
    if sc and sc not in ("-", "--"):
        return sc
    return str(parsed.get("wonum") or "").strip().upper()


def _should_replace_order(existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
    """Aturan prioritas duplikat: DONE selalu menang atas non-DONE; jika sama, pilih yang ada QR / lebih baru."""
    ex_done = bool(existing.get("is_done"))
    ca_done = bool(candidate.get("is_done"))
    if ca_done != ex_done:
        return ca_done
    ex_qr = bool(str(existing.get("qr_pelanggan") or "").strip())
    ca_qr = bool(str(candidate.get("qr_pelanggan") or "").strip())
    if ca_qr != ex_qr:
        return ca_qr
    return str(candidate.get("dt") or "") >= str(existing.get("dt") or "")


def _load_ading_gsheet_synced(state_dir: Path) -> dict[str, Any]:
    path = state_dir / "ading_gsheet_synced.json"
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            return loaded
    except Exception:
        pass
    return {}


def _save_ading_gsheet_synced(state_dir: Path, data: dict[str, Any]) -> None:
    path = state_dir / "ading_gsheet_synced.json"
    try:
        if len(data) > 1000:
            for old_k in list(data.keys())[:-1000]:
                data.pop(old_k, None)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("Gagal menyimpan ading_gsheet_synced.json: %s", exc)


async def sync_ading_done_to_gsheet(
    state_dir: Path,
    tz: Any,
    text: str,
    *,
    entity_user_ids: list[int] | None = None,
    tech_users: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any] | None:
    """Jika ada update ADING dari teknisi NNK/SNY, kirim ke Google Sheet NIK tersebut (prioritas DONE jika SC dobel)."""
    parsed = parse_ading_done_for_gsheet(text)
    if not parsed:
        return None

    nik, tech_name = resolve_nnk_sny_technician(
        parsed.get("nama_tim", ""),
        entity_user_ids=entity_user_ids,
        tech_users=tech_users,
    )
    if not nik:
        return None

    order_key = _order_dedup_key(parsed)
    if not order_key:
        return None

    is_done = bool(parsed.get("is_done"))
    synced_map = _load_ading_gsheet_synced(state_dir)
    prev = synced_map.get(order_key)
    if isinstance(prev, dict):
        prev_done = bool(prev.get("is_done", True))
        # Jika sudah pernah masuk sebagai DONE, atau sama-sama non-DONE, lewati
        if prev_done or not is_done:
            return None

    # Tandai lebih dulu agar edit/event berulang tidak menulis baris dobel
    synced_map[order_key] = {
        "nik": nik,
        "tech": tech_name,
        "is_done": is_done,
        "time": datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S"),
    }
    _save_ading_gsheet_synced(state_dir, synced_map)

    res = await submit_tech_psb_to_gsheet(
        state_dir,
        tz,
        nik=nik,
        nama_teknisi=tech_name,
        report={
            "sc": parsed.get("sc", ""),
            "wonum": parsed.get("wonum", ""),
            "tipe_order": parsed.get("tipe_order", "CREATE"),
            "nama_customer": parsed.get("nama_customer", ""),
            "qr_pelanggan": parsed.get("qr_pelanggan", ""),
            "qr_odp": parsed.get("qr_odp", ""),
        },
    )
    if not res.get("synced"):
        if prev is not None:
            synced_map[order_key] = prev
        else:
            synced_map.pop(order_key, None)
        _save_ading_gsheet_synced(state_dir, synced_map)
    return {**res, "nik": nik, "nama_teknisi": tech_name, "sto": parsed.get("sto") or "", "is_done": is_done}


async def clear_all_tech_psb_gsheets(state_dir: Path) -> dict[str, Any]:
    """Hapus semua baris data (kecuali header baris 1) di seluruh tab teknisi NNK & SNY."""
    webhook_url = os.getenv("PSB_GSHEET_WEBHOOK_URL", "").strip()
    if not webhook_url:
        raise RuntimeError("PSB_GSHEET_WEBHOOK_URL belum diatur di .env.")
    secret = os.getenv("PSB_GSHEET_SECRET", "ading-psb-rekap-2026").strip()
    sheet_id = os.getenv("PSB_GSHEET_ID", PSB_GSHEET_ID).strip() or PSB_GSHEET_ID

    cleared: list[str] = []
    failed: list[str] = []
    async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
        for nik, full_name, _aliases in NNK_SNY_TECH_PROFILES:
            payload = {
                "secret": secret,
                "spreadsheet_id": sheet_id,
                "action": "replace_rows",
                "nik": nik,
                "nama_teknisi": full_name,
                "rows": [],
            }
            try:
                resp = await client.post(webhook_url, json=payload)
                data = resp.json() if resp.status_code == 200 else {}
                if isinstance(data, dict) and data.get("ok"):
                    cleared.append(str(data.get("sheet") or f"{nik} {full_name}"))
                else:
                    failed.append(f"{nik} {full_name}")
            except Exception as exc:
                logger.warning("[GSHEET-PSB] Gagal hapus sheet %s: %s", nik, exc)
                failed.append(f"{nik} {full_name}")

    _save_ading_gsheet_synced(state_dir, {})
    return {"cleared": cleared, "failed": failed}


def _resolve_gsheet_date_range(tz: Any, range_mode: str) -> tuple[datetime, datetime, str]:
    """Konversi range_mode ('YYYY-MM-DD..YYYY-MM-DD' atau 'YYYY-MM') ke (start_dt, end_dt, label)."""
    from datetime import timedelta

    mode = str(range_mode or "").strip()
    m_pair = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})", mode)
    if m_pair:
        d1 = datetime.strptime(m_pair.group(1), "%Y-%m-%d").replace(tzinfo=tz)
        d2 = datetime.strptime(m_pair.group(2), "%Y-%m-%d").replace(tzinfo=tz)
        if d1 > d2:
            d1, d2 = d2, d1
        lbl = d1.strftime("%d/%m/%Y") if d1 == d2 else f"{d1.strftime('%d/%m/%Y')} - {d2.strftime('%d/%m/%Y')}"
        return d1, d2 + timedelta(days=1), lbl

    m_ym = re.fullmatch(r"(\d{4})-(\d{2})", mode)
    if m_ym:
        yy, mm = int(m_ym.group(1)), int(m_ym.group(2))
        d1 = datetime(yy, mm, 1, tzinfo=tz)
        d2 = datetime(yy + 1, 1, 1, tzinfo=tz) if mm == 12 else datetime(yy, mm + 1, 1, tzinfo=tz)
        return d1, d2, d1.strftime("%m/%Y")

    raise ValueError(f"Format rentang tanggal tidak didukung: {range_mode}")


async def sync_ading_group_to_gsheet_range(
    state_dir: Path,
    tz: Any,
    group_id: int,
    *,
    range_mode: str,
    tech_users: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Rekap & timpa seluruh tab GSheet Teknisi (NNK & SNY) untuk rentang tanggal custom, prioritas DONE jika SC dobel."""
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id = int(os.getenv("TG_API_ID") or 0)
    api_hash = os.getenv("TG_API_HASH") or ""
    sess = os.getenv("TG_STRING_SESSION") or ""
    if not (api_id and api_hash and sess):
        raise RuntimeError("Kredensial Telethon (TG_API_ID/HASH/SESSION) belum diatur.")
    webhook_url = os.getenv("PSB_GSHEET_WEBHOOK_URL", "").strip()
    if not webhook_url:
        raise RuntimeError("PSB_GSHEET_WEBHOOK_URL belum diatur di .env.")

    start_dt, end_dt, period_label = _resolve_gsheet_date_range(tz, range_mode)
    dedup_orders: dict[str, dict[str, Any]] = {}
    scanned = 0

    async with TelegramClient(StringSession(sess), api_id, api_hash) as client:
        await client.get_dialogs(limit=250)
        async for m in client.iter_messages(group_id, limit=6000):
            if not m.date:
                continue
            dt_local = m.date.astimezone(tz)
            if dt_local >= end_dt:
                continue
            if dt_local < start_dt:
                break
            scanned += 1
            txt = m.message or ""
            if not txt.strip():
                continue
            parsed = parse_ading_done_for_gsheet(txt)
            if not parsed:
                continue
            nik, tname = resolve_nnk_sny_technician(parsed.get("nama_tim", ""), tech_users=tech_users)
            if not nik:
                continue
            okey = _order_dedup_key(parsed)
            if not okey:
                continue
            cand = {
                "tanggal": dt_local.strftime("%Y-%m-%d"),
                "dt": dt_local.strftime("%Y-%m-%d %H:%M:%S"),
                "nik": nik,
                "nama_teknisi": tname,
                "okey": okey,
                "is_done": bool(parsed.get("is_done")),
                "sc": parsed.get("sc", ""),
                "wonum": parsed.get("wonum", ""),
                "tipe_order": parsed.get("tipe_order", "CREATE"),
                "nama_customer": parsed.get("nama_customer", ""),
                "qr_pelanggan": parsed.get("qr_pelanggan", ""),
                "qr_odp": parsed.get("qr_odp", ""),
            }
            existing = dedup_orders.get(okey)
            if existing is None or _should_replace_order(existing, cand):
                dedup_orders[okey] = cand

    by_nik: dict[str, list[dict[str, Any]]] = {nik: [] for nik, _n, _a in NNK_SNY_TECH_PROFILES}
    for item in dedup_orders.values():
        by_nik.setdefault(item["nik"], []).append(item)

    secret = os.getenv("PSB_GSHEET_SECRET", "ading-psb-rekap-2026").strip()
    sheet_id = os.getenv("PSB_GSHEET_ID", PSB_GSHEET_ID).strip() or PSB_GSHEET_ID
    per_tech: list[dict[str, Any]] = []
    total_written = 0
    total_done = 0
    total_non_done = 0
    failed = 0
    synced_map: dict[str, Any] = {}

    async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
        for nik, full_name, _aliases in NNK_SNY_TECH_PROFILES:
            items = sorted(by_nik.get(nik, []), key=lambda x: x["dt"])
            rows = [
                [
                    it["tanggal"],
                    it["nik"],
                    it["nama_teknisi"],
                    it["sc"],
                    it["wonum"],
                    it["tipe_order"],
                    it["nama_customer"],
                    it["qr_pelanggan"],
                    it["qr_odp"],
                ]
                for it in items
            ]
            done_cnt = sum(1 for it in items if it["is_done"])
            non_done_cnt = len(items) - done_cnt
            payload = {
                "secret": secret,
                "spreadsheet_id": sheet_id,
                "action": "replace_rows",
                "nik": nik,
                "nama_teknisi": full_name,
                "rows": rows,
            }
            ok = False
            try:
                resp = await client.post(webhook_url, json=payload)
                data = resp.json() if resp.status_code == 200 else {}
                ok = bool(isinstance(data, dict) and data.get("ok"))
            except Exception as exc:
                logger.warning("[GSHEET-PSB] Gagal replace_rows %s: %s", nik, exc)

            if ok:
                total_written += len(items)
                total_done += done_cnt
                total_non_done += non_done_cnt
                for it in items:
                    synced_map[it["okey"]] = {
                        "nik": nik,
                        "tech": full_name,
                        "is_done": it["is_done"],
                        "time": it["dt"],
                    }
            else:
                failed += 1
            per_tech.append(
                {
                    "nik": nik,
                    "nama": full_name,
                    "count": len(items),
                    "done": done_cnt,
                    "non_done": non_done_cnt,
                    "ok": ok,
                }
            )

    _save_ading_gsheet_synced(state_dir, synced_map)
    return {
        "period_label": period_label,
        "scanned": scanned,
        "total_written": total_written,
        "total_done": total_done,
        "total_non_done": total_non_done,
        "failed": failed,
        "per_tech": per_tech,
    }


async def sync_recent_ading_group_to_gsheet(
    state_dir: Path,
    tz: Any,
    group_id: int,
    *,
    days: int = 3,
    tech_users: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Sinkronkan update ADING (NNK & SNY) beberapa hari terakhir yang belum masuk ke Google Sheet teknisi (prioritas DONE)."""
    from datetime import timedelta
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id = int(os.getenv("TG_API_ID") or 0)
    api_hash = os.getenv("TG_API_HASH") or ""
    sess = os.getenv("TG_STRING_SESSION") or ""
    if not (api_id and api_hash and sess):
        raise RuntimeError("Kredensial Telethon (TG_API_ID/HASH/SESSION) belum diatur.")

    cutoff = datetime.now(tz) - timedelta(days=max(1, days))
    found: dict[str, dict[str, Any]] = {}
    async with TelegramClient(StringSession(sess), api_id, api_hash) as client:
        await client.get_dialogs(limit=250)
        async for m in client.iter_messages(group_id, limit=800):
            if not m.date:
                continue
            dt_local = m.date.astimezone(tz)
            if dt_local < cutoff:
                break
            txt = m.message or ""
            if not txt.strip():
                continue
            parsed = parse_ading_done_for_gsheet(txt)
            if not parsed:
                continue
            nik, tname = resolve_nnk_sny_technician(parsed.get("nama_tim", ""), tech_users=tech_users)
            if not nik:
                continue
            okey = _order_dedup_key(parsed)
            if not okey:
                continue
            cand = {
                "tanggal": dt_local.strftime("%Y-%m-%d"),
                "dt": dt_local.strftime("%Y-%m-%d %H:%M:%S"),
                "nik": nik,
                "nama_teknisi": tname,
                "okey": okey,
                "is_done": bool(parsed.get("is_done")),
                "sc": parsed.get("sc", ""),
                "wonum": parsed.get("wonum", ""),
                "tipe_order": parsed.get("tipe_order", "CREATE"),
                "nama_customer": parsed.get("nama_customer", ""),
                "qr_pelanggan": parsed.get("qr_pelanggan", ""),
                "qr_odp": parsed.get("qr_odp", ""),
            }
            existing = found.get(okey)
            if existing is None or _should_replace_order(existing, cand):
                found[okey] = cand

    synced_map = _load_ading_gsheet_synced(state_dir)
    sent = 0
    skipped = 0
    failed = 0
    for item in sorted(found.values(), key=lambda x: x["dt"]):
        prev = synced_map.get(item["okey"])
        if isinstance(prev, dict):
            prev_done = bool(prev.get("is_done", True))
            if prev_done or not item["is_done"]:
                skipped += 1
                continue
        res = await submit_tech_psb_to_gsheet(
            state_dir,
            tz,
            nik=item["nik"],
            nama_teknisi=item["nama_teknisi"],
            report={
                "sc": item["sc"],
                "wonum": item["wonum"],
                "tipe_order": item["tipe_order"],
                "nama_customer": item["nama_customer"],
                "qr_pelanggan": item["qr_pelanggan"],
                "qr_odp": item["qr_odp"],
            },
        )
        if res.get("synced"):
            sent += 1
            synced_map[item["okey"]] = {
                "nik": item["nik"],
                "tech": item["nama_teknisi"],
                "is_done": item["is_done"],
                "time": item["dt"],
            }
        else:
            failed += 1
    _save_ading_gsheet_synced(state_dir, synced_map)
    return {"total_found": len(found), "sent": sent, "skipped": skipped, "failed": failed}

