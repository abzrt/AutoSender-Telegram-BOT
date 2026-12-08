"""Rekap lengkap Provisioning (PSB PROVI & REKAP PSB) dari grup Telegram PT SATU & SONIC."""

from __future__ import annotations

import io
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

logger = logging.getLogger("telegram-autosender")

PSB_PROVI_HEADERS = [
    "Tanggal",
    "NIK",
    "Nama Teknisi",
    "Type Order",
    "No.Order",
    "WONUM",
    "Tanggal PI",
    "Nama Costumer",
    "ALAMAT INSTALASI",
    "No.Internet",
    "onu sn",
    "PAKET",
    "CP Pelanggan",
    "STO",
    "Status",
    "QR PELANGGAN",
    "QR ODP",
]

REKAP_PSB_HEADERS = ["NAMA", "CREATE/HSI/MIGRATE", "MODIFY", "ORBIT", "TOTAL"]

ALLOWED_PROVI_REKAP_TECHS: list[dict[str, Any]] = [
    {"nik": "16983839", "name": "ARIFIN", "uid": "1433434314", "sto": "NNK", "aliases": ("ARIFIN",)},
    {"nik": "16040678", "name": "MUHAMMAD RIZQI", "uid": "6920987634", "sto": "NNK", "aliases": ("MUHAMMAD RIZQI", "RIZQI", "RISQI")},
    {"nik": "16013401", "name": "AHMAD SYAHRIZAL RAMADHANI", "uid": "1995363992", "sto": "NNK", "aliases": ("AHMAD SYAHRIZAL RAMADHANI", "SYAHRIZAL", "DHANI", "DANI")},
    {"nik": "16961127", "name": "ANDI MUHAMMAD RAJAB", "uid": "6122512096", "sto": "SNY", "aliases": ("ANDI MUHAMMAD RAJAB", "RAJAB")},
    {"nik": "16060723", "name": "ANJELO", "uid": "5488412744", "sto": "NNK", "aliases": ("ANJELO", "ANJELLO")},
    {"nik": "16031793", "name": "ALIF JUNAIDI", "uid": "8253993618", "sto": "NNK", "aliases": ("ALIF JUNAIDI", "ALIF")},
    {"nik": "16995717", "name": "MUH. NAZAR ALFATH", "uid": "8773965734", "sto": "NNK", "aliases": ("MUH. NAZAR ALFATH", "MUH NAZAR", "NAZAR")},
]


def match_allowed_provi_tech(
    *,
    sender_id: str = "",
    nik: str = "",
    name: str = "",
) -> dict[str, Any] | None:
    """Cocokkan pengirim/NIK/nama terhadap daftar 7 teknisi Provisioning yang diizinkan."""
    sid = str(sender_id or "").strip()
    nk = str(nik or "").strip()
    nm_up = str(name or "").strip().upper()
    for t in ALLOWED_PROVI_REKAP_TECHS:
        if sid and sid == t["uid"]:
            return t
    for t in ALLOWED_PROVI_REKAP_TECHS:
        if nk and nk == t["nik"]:
            return t
    if nm_up:
        for t in ALLOWED_PROVI_REKAP_TECHS:
            for al in t["aliases"]:
                if al in nm_up or nm_up in al:
                    return t
    return None

MONTH_NAMES_ID = {
    1: "Januari",
    2: "Februari",
    3: "Maret",
    4: "April",
    5: "Mei",
    6: "Juni",
    7: "Juli",
    8: "Agustus",
    9: "September",
    10: "Oktober",
    11: "November",
    12: "Desember",
}


def _clean_dash(val: str) -> str:
    s = str(val or "").strip()
    return "" if s in ("-", "—", "N/A", "null", "None") else s


def _ao_prefix_key(no_order: str) -> str:
    """Ambil prefix 20 karakter pertama nomor AO (panjang >= 20) agar typo/terpotong 1-2 karakter di akhir tetap menyatu."""
    s = str(no_order or "").strip().upper()
    return f"AOPREF:{s[:20]}" if (s.startswith("AO") and len(s) >= 20) else ""


def _sn_variants(sn: str) -> list[str]:
    """Hasilkan variasi ONU SN (format vendor ASCII seperti HWTC29657FBB dan format 16-hex 4857544329657FBB)."""
    s = str(sn or "").strip().upper()
    if not s:
        return []
    out = [s]
    if len(s) == 12 and s[:4].isalpha() and all(c in "0123456789ABCDEF" for c in s[4:]):
        hex_pref = "".join(f"{ord(ch):02X}" for ch in s[:4])
        out.append(hex_pref + s[4:])
    elif len(s) == 16 and all(c in "0123456789ABCDEF" for c in s):
        try:
            pref = bytes.fromhex(s[:8]).decode("ascii")
            if pref.isalpha():
                out.append(pref.upper() + s[8:])
        except Exception:
            pass
    return out


def infer_type_order(no_order: str, package: str = "", raw_text: str = "") -> str:
    up_ord = str(no_order or "").strip().upper()
    up_pkg = str(package or "").strip().upper()
    up_txt = str(raw_text or "").upper()
    if "ORBIT" in up_pkg or "ORBIT" in up_txt:
        return "ORBIT"
    if up_ord.startswith("MO") or "MODIFY" in up_txt:
        return "MODIFY"
    if up_ord.startswith("PDA") or "PDA" in up_txt:
        return "PDA"
    if "MIGRATE" in up_txt or "MIGRASI" in up_txt:
        return "MIGRATE"
    if up_ord.startswith(("AO", "SC")):
        return "CREATE"
    return "CREATE"


def extract_sto_from_odp(odp: str) -> str:
    m = re.search(r"\bODP-([A-Z]{2,4})-", str(odp or "").upper())
    return m.group(1) if m else ""


def parse_pt_satu_message(
    text: str,
    msg_dt: datetime | None = None,
    *,
    sender_id: str = "",
    sender_name: str = "",
    sender_is_bot: bool = False,
    msg_id: int | None = None,
    reply_to_msg_id: int | None = None,
) -> dict[str, Any] | None:
    """Parse pesan order / laporan WO (termasuk reply) dari grup TEAM PT 1 NUNUKAN."""
    raw = str(text or "")
    if not raw.strip():
        return None
    has_order_hint = (
        "TASK ASSIGNED" in raw.upper()
        or "AO/SC" in raw.upper()
        or "VALINS ID" in raw.upper()
        or bool(re.search(r"\bWO\d{5,}\b", raw, re.I))
        or bool(re.search(r"\b(?:AO[A-Za-z0-9]{6,}|SC\d{6,}|MO\d{6,})\b", raw))
        or bool(re.search(r"^\s*([0-9A-F]{16}|(?:ZTEG|HWTC|FHTT|ALCL|GPON)[A-Z0-9]{8,14})\s*$", raw, re.MULTILINE))
    )
    if not has_order_hint and not reply_to_msg_id:
        return None

    def _field(pattern: str) -> str:
        m = re.search(pattern, raw, re.IGNORECASE | re.MULTILINE)
        return m.group(1).strip() if m else ""

    ao_wo_line = _field(r"AO/SC\s*\|\s*WO\s*:\s*([^\r\n]+)")
    no_order = ""
    wonum = ""
    if ao_wo_line:
        parts = [p.strip() for p in ao_wo_line.split("|") if p.strip()]
        for p in parts:
            if re.fullmatch(r"WO\d{5,}", p, re.IGNORECASE) and not wonum:
                wonum = p.upper()
            elif not no_order:
                no_order = p
    if not wonum:
        wm = re.search(r"\b(WO\d{5,})\b", raw, re.IGNORECASE)
        if wm:
            wonum = wm.group(1).upper()
    if not no_order:
        om = re.search(r"\b(AO[A-Za-z0-9]+|SC\d+|MO\d+)\b", raw)
        if om:
            no_order = om.group(1)

    tech_raw = _field(r"Teknisi\s*:\s*([^\r\n]+)")
    nama_teknisi = tech_raw
    nik = ""
    tm = re.match(r"^(.*?)\s*\((\d{4,})\)", tech_raw)
    if tm:
        nama_teknisi = tm.group(1).strip()
        nik = tm.group(2).strip()
    if not nama_teknisi and sender_name and not sender_is_bot:
        nama_teknisi = sender_name.strip()

    nama_cust = _clean_dash(_field(r"(?:Nama\s+(?:Pelanggan|Costumer|Customer)|(?:Customer|Costumer)\s+Name)\s*:\s*([^\r\n]+)"))
    no_inet = _clean_dash(_field(r"(?:Id\s+Pelanggan|No\.?\s*Internet|Internet)\s*:\s*([^\r\n]+)"))
    odp = _clean_dash(_field(r"(?:Summary\s+)?ODP\s*:\s*([^\r\n]+)")).upper()
    if not odp:
        odp_m = re.search(r"\b(ODP-[A-Z0-9]+-[A-Z0-9]+/\d+)\b", raw, re.IGNORECASE)
        if odp_m:
            odp = odp_m.group(1).upper()
    paket = _clean_dash(_field(r"(?:Package|Paket)\s*:\s*([^\r\n]+)"))
    alamat_m = re.search(
        r"Alamat(?:\s+Instalasi)?\s*:\s*([\s\S]*?)(?=\r?\n\s*(?:[◾▪•👉🗓📆📍📝🕵]|No\.?\s*HP|CP|Contact|Booking|Koordinat|Kordinat|ODP\s*:|Catatan|Assigned|\r?\n)|\Z)",
        raw,
        re.IGNORECASE,
    )
    alamat = _clean_dash(" ".join(ln.strip() for ln in alamat_m.group(1).splitlines() if ln.strip())) if alamat_m else ""
    cp = _clean_dash(_field(r"(?:No\.?\s*HP|CP(?:\s+Pelanggan)?|Contact(?:\s+Number)?)\s*:\s*([^\r\n]+)"))
    booking_date = _clean_dash(_field(r"(?:Booking\s+Date|Tanggal\s+PI|Tgl\s+PI)\s*:\s*([^\r\n]+)"))
    status_booking = _clean_dash(_field(r"(?:Status\s+Booking|Status)\s*:\s*([^\r\n]+)"))
    onu_sn_pt1 = _clean_dash(_field(r"(?:ONU\s*SN|SN\s*ONT|SN)\s*:\s*([^\r\n]+)")).upper()
    if not onu_sn_pt1:
        sn_line_m = re.search(
            r"^\s*([0-9A-F]{16}|(?:ZTEG|HWTC|FHTT|ALCL|GPON)[A-Z0-9]{8,14})\s*$",
            raw,
            re.MULTILINE,
        )
        if sn_line_m:
            onu_sn_pt1 = sn_line_m.group(1).strip().upper()
    valins_raw_pt1 = _clean_dash(_field(r"Valins\s+ID\s*:\s*([^\r\n]+)"))
    vid_m_pt1 = re.search(r"\b(\d{5,})\b", valins_raw_pt1)
    valins_id_pt1 = vid_m_pt1.group(1) if vid_m_pt1 else valins_raw_pt1.split("|")[0].strip()
    ip_olt_pt1 = _clean_dash(_field(r"IP\s+OLT\s*:\s*([^\r\n]+)"))
    slot_pt1 = _clean_dash(_field(r"Slot\s*:\s*([^\r\n]+)"))
    port_pt1 = _clean_dash(_field(r"Port\s*:\s*([^\r\n]+)"))
    olt_key_pt1 = f"{ip_olt_pt1}:{slot_pt1}:{port_pt1}" if (ip_olt_pt1 and slot_pt1 and port_pt1) else ""
    qr_odp_pt1 = _clean_dash(_field(r"QR[\s\-]*(?:Code\s+)?ODP\s*:\s*([^\r\n]+)"))
    qr_pel_pt1 = _clean_dash(_field(r"QR[\s\-]*(?:Code\s+)?(?:Pelanggan|Dropcore)\s*:\s*([^\r\n]+)"))

    if not (wonum or no_order or nama_cust or valins_id_pt1 or onu_sn_pt1 or qr_odp_pt1 or qr_pel_pt1):
        return None

    sto = extract_sto_from_odp(odp)
    if not sto:
        sm = re.search(r"\b(NNK|SNY|MLN|TPE)\b", raw.upper())
        sto = sm.group(1) if sm else ""

    tanggal_str = msg_dt.strftime("%d/%m/%Y") if msg_dt else ""
    type_order = infer_type_order(no_order, paket, raw) if (no_order or paket) else ""

    return {
        "tanggal": tanggal_str,
        "nik": nik,
        "nama_teknisi": nama_teknisi.upper() if nama_teknisi else "",
        "type_order": type_order,
        "no_order": no_order,
        "wonum": wonum,
        "tanggal_pi": booking_date,
        "nama_costumer": nama_cust,
        "alamat_instalasi": alamat,
        "no_internet": no_inet,
        "onu_sn": onu_sn_pt1,
        "paket": paket,
        "cp_pelanggan": cp,
        "sto": sto,
        "status": status_booking,
        "qr_pelanggan": qr_pel_pt1,
        "qr_odp": qr_odp_pt1,
        "_odp": odp,
        "_valins_id": valins_id_pt1,
        "_olt_key": olt_key_pt1,
        "_msg_id": msg_id,
        "_reply_to_id": reply_to_msg_id,
        "_sender_id": "" if sender_is_bot else str(sender_id or "").strip(),
        "_sender_name": "" if sender_is_bot else str(sender_name or "").strip(),
        "_ts": msg_dt.timestamp() if msg_dt else 0.0,
    }


def parse_sonic_valins_message(text: str, msg_dt: datetime | None = None) -> dict[str, Any] | None:
    """Parse pesan Valins dari grup SONIC."""
    raw = str(text or "")
    if not raw.strip():
        return None
    if "VALINS ID" not in raw.upper() and "SUMMARY ODP" not in raw.upper() and "QR-CODE ODP" not in raw.upper():
        return None

    def _field(pattern: str) -> str:
        m = re.search(pattern, raw, re.IGNORECASE | re.MULTILINE)
        return m.group(1).strip() if m else ""

    valins_raw = _clean_dash(_field(r"Valins\s+ID\s*:\s*([^\r\n]+)"))
    vid_m = re.search(r"\b(\d{5,})\b", valins_raw)
    valins_id = vid_m.group(1) if vid_m else valins_raw.split("|")[0].strip()
    odp = _clean_dash(_field(r"(?:Summary\s+)?ODP\s*:\s*([^\r\n]+)")).upper()
    if not odp:
        odp_m = re.search(r"\b(ODP-[A-Z0-9]+-[A-Z0-9]+/\d+)\b", raw, re.IGNORECASE)
        if odp_m:
            odp = odp_m.group(1).upper()
    time_str = _clean_dash(_field(r"Time\s*:\s*([^\r\n]+)"))
    onu_sn = _clean_dash(_field(r"ONU\s+SN\s*:\s*([^\r\n]+)")).upper()
    if not onu_sn:
        sn_line_m = re.search(
            r"^\s*([0-9A-F]{16}|(?:ZTEG|HWTC|FHTT|ALCL|GPON)[A-Z0-9]{8,14})\s*$",
            raw,
            re.MULTILINE | re.IGNORECASE,
        )
        if sn_line_m:
            onu_sn = sn_line_m.group(1).strip().upper()
    if not onu_sn:
        sn_inline_m = re.search(r"\b((?:ZTEG|HWTC|FHTT|ALCL)[A-Z0-9]{8,14})\b", raw, re.IGNORECASE)
        if sn_inline_m:
            onu_sn = sn_inline_m.group(1).strip().upper()
    wonum_m = re.search(r"\b(WO\d{5,})\b", raw, re.IGNORECASE)
    wonum = wonum_m.group(1).upper() if wonum_m else ""
    order_m = re.search(r"\b(AO[A-Za-z0-9]{6,}|SC\d{6,}|MO\d{6,})\b", raw)
    no_order = order_m.group(1) if order_m else ""
    nama_cust = _clean_dash(_field(r"(?:Nama\s+(?:Pelanggan|Costumer|Customer)|(?:Customer|Costumer)\s+Name)\s*:\s*([^\r\n]+)"))
    if not nama_cust and (wonum or no_order):
        m_nc = re.search(r"(?:WO\d{5,}[^\r\n]*)\r?\n([A-Za-z][A-Za-z .'\-]{2,60})\r?\n\s*(?:[_=\-]{3,}|\r?\n)", raw)
        if m_nc:
            cand_nc = m_nc.group(1).strip()
            if not re.match(r"^(?:Valins|Summary|Panel|IP\s+OLT|Slot|Port|Time|ONU|Teknisi|ODP)\b", cand_nc, re.IGNORECASE):
                nama_cust = cand_nc
    no_inet = _clean_dash(_field(r"(?:Id\s+Pelanggan|No\.?\s*Internet|Internet)\s*:\s*([^\r\n]+)"))
    if not no_inet and wonum:
        m_ni = re.search(r"\bWO\d{5,}\s*[/|]\s*(1\d{10,12})\b", raw, re.IGNORECASE)
        if m_ni:
            no_inet = m_ni.group(1)
    ip_olt = _clean_dash(_field(r"IP\s+OLT\s*:\s*([^\r\n]+)"))
    slot = _clean_dash(_field(r"Slot\s*:\s*([^\r\n]+)"))
    port = _clean_dash(_field(r"Port\s*:\s*([^\r\n]+)"))
    olt_key = f"{ip_olt}:{slot}:{port}" if (ip_olt and slot and port) else ""

    # Parse QR-Code ODP (baris setelah header QR-Code ODP)
    qr_odp = ""
    qr_odp_m = re.search(r"QR-Code\s+ODP\s*\r?\n\s*([A-Za-z0-9_-]+)", raw, re.IGNORECASE)
    if qr_odp_m:
        cand = _clean_dash(qr_odp_m.group(1).strip())
        if cand and not cand.lower().startswith("qr-code"):
            qr_odp = cand

    # Parse QR-Code Dropcore (nomor port -> kode QR)
    dropcore_by_port: dict[str, str] = {}
    dropcore_codes: list[str] = []
    dc_m = re.search(r"QR-Code\s+Dropcore\s*\r?\n([\s\S]*?)(?:\r?\n\s*-{3,}|\Z)", raw, re.IGNORECASE)
    if dc_m:
        for ln in dc_m.group(1).splitlines():
            pm = re.match(r"^\s*(\d+)\.\s*([A-Za-z0-9_-]+)\s*$", ln)
            if pm:
                port_no, code = pm.group(1), pm.group(2).strip()
                dropcore_by_port[port_no] = code
                if code not in dropcore_codes:
                    dropcore_codes.append(code)

    # Parse tabel port_odp|onu_id|onu_sn|sip1|sip2|no_hsi|... untuk mencocokkan no_internet -> port & onu_sn
    hsi_map: dict[str, tuple[str, str]] = {}
    sn_set: set[str] = set()
    if onu_sn:
        sn_set.add(onu_sn)
    for ln in raw.splitlines():
        if "|" in ln and re.match(r"^\s*\d+\|", ln):
            cols = [c.strip() for c in ln.split("|")]
            port_no = cols[0] if len(cols) > 0 else ""
            row_sn = cols[2].upper() if len(cols) > 2 else ""
            row_hsi = cols[5] if len(cols) > 5 else ""
            if row_sn and row_sn != "NONE":
                sn_set.add(row_sn)
            if row_hsi:
                hsi_map[row_hsi] = (port_no, row_sn)

    if not odp and not valins_id:
        return None

    return {
        "valins_id": valins_id,
        "odp": odp,
        "olt_key": olt_key,
        "time": time_str,
        "onu_sn": onu_sn,
        "wonum": wonum,
        "no_order": no_order,
        "nama_costumer": nama_cust,
        "no_internet": no_inet,
        "sn_set": sorted(sn_set),
        "qr_odp": qr_odp,
        "dropcore_by_port": dropcore_by_port,
        "dropcore_codes": dropcore_codes,
        "hsi_map": hsi_map,
        "_ts": msg_dt.timestamp() if msg_dt else 0.0,
    }


def _load_tech_lookups(state_dir: Path | None) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    nik_by_name: dict[str, str] = {}
    tech_by_uid: dict[str, dict[str, str]] = {}
    if not state_dir:
        return nik_by_name, tech_by_uid
    ta_path = state_dir / "tech_access.json"
    if ta_path.exists():
        try:
            data = json.loads(ta_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for uid, v in data.items():
                    if isinstance(v, dict):
                        nm = str(v.get("name") or "").strip().upper()
                        nk = str(v.get("nik") or "").strip()
                        if nm and nk:
                            nik_by_name[nm] = nk
                        if nm or nk:
                            tech_by_uid[str(uid).strip()] = {"name": nm, "nik": nk}
        except Exception:
            pass
    return nik_by_name, tech_by_uid


def merge_pt1_and_sonic(
    pt1_rows: list[dict[str, Any]],
    sonic_rows: list[dict[str, Any]],
    *,
    nik_lookup: dict[str, str] | None = None,
    uid_lookup: dict[str, dict[str, str]] | None = None,
    allowed_only: bool = True,
) -> list[dict[str, Any]]:
    """Gabungkan multi-pesan WO di TEAM PT 1 NUNUKAN, lalu lengkapi kolom kosong dari SONIC PT.1 NUNUKAN."""
    fill_fields = (
        "tanggal",
        "nik",
        "nama_teknisi",
        "type_order",
        "no_order",
        "wonum",
        "tanggal_pi",
        "nama_costumer",
        "alamat_instalasi",
        "no_internet",
        "onu_sn",
        "paket",
        "cp_pelanggan",
        "sto",
        "status",
        "qr_pelanggan",
        "qr_odp",
        "_odp",
        "_valins_id",
        "_olt_key",
    )
    by_order: dict[str, dict[str, Any]] = {}
    alias_to_key: dict[str, str] = {}
    msg_id_to_key: dict[int, str] = {}
    for row in sorted(pt1_rows, key=lambda x: float(x.get("_ts") or 0)):
        item = dict(row)
        # Resolve pengirim grup TEAM PT 1 NUNUKAN ke tech_access.json jika tersedia
        sid = str(item.get("_sender_id") or "").strip()
        if sid and uid_lookup and sid in uid_lookup:
            uinfo = uid_lookup[sid]
            if not item.get("nama_teknisi") and uinfo.get("name"):
                item["nama_teknisi"] = uinfo["name"]
            if not item.get("nik") and uinfo.get("nik"):
                item["nik"] = uinfo["nik"]

        ord_key = str(item.get("no_order") or "").strip().upper()
        ao_pref = _ao_prefix_key(ord_key)
        wo_key = str(item.get("wonum") or "").strip().upper()
        rep_id = item.get("_reply_to_id")
        if ord_key and ord_key in alias_to_key:
            key = alias_to_key[ord_key]
        elif wo_key and wo_key in alias_to_key:
            key = alias_to_key[wo_key]
        elif ao_pref and ao_pref in alias_to_key:
            key = alias_to_key[ao_pref]
        elif ord_key or wo_key:
            key = ord_key or wo_key
        elif isinstance(rep_id, int) and rep_id in msg_id_to_key:
            key = msg_id_to_key[rep_id]
        elif item.get("nama_costumer"):
            key = f"{item.get('nama_costumer')}:{item.get('tanggal')}".upper()
        else:
            # Reply/pesan terpisah tanpa WO & tanpa parent WO yang dikenal: skip buat baris baru
            continue

        if ord_key:
            alias_to_key[ord_key] = key
        if ao_pref:
            alias_to_key[ao_pref] = key
        if wo_key:
            alias_to_key[wo_key] = key
        mid = item.get("_msg_id")
        if isinstance(mid, int):
            msg_id_to_key[mid] = key

        prev = by_order.get(key)
        if prev is None:
            vlist = [str(item.get("_valins_id")).strip()] if item.get("_valins_id") else []
            item["_valins_ids"] = vlist
            by_order[key] = item
        else:
            for fk in fill_fields:
                if not prev.get(fk) and item.get(fk):
                    prev[fk] = item[fk]
            # Jika versi AO yang lebih lengkap (misal 25 char vs 24 char typo) masuk, pakai yang lebih lengkap
            if item.get("no_order") and prev.get("no_order") and len(str(item["no_order"])) > len(str(prev["no_order"])):
                prev["no_order"] = item["no_order"]
            new_vid = str(item.get("_valins_id") or "").strip()
            if new_vid:
                prev["_valins_id"] = new_vid
                vlist = prev.setdefault("_valins_ids", [])
                if new_vid not in vlist:
                    vlist.append(new_vid)

    sonic_by_valins: dict[str, list[dict[str, Any]]] = {}
    sonic_by_wonum: dict[str, list[dict[str, Any]]] = {}
    sonic_by_order: dict[str, list[dict[str, Any]]] = {}
    sonic_by_inet: dict[str, list[dict[str, Any]]] = {}
    sonic_by_customer: dict[str, list[dict[str, Any]]] = {}
    sonic_by_sn: dict[str, list[dict[str, Any]]] = {}
    sonic_by_hsi: dict[str, list[dict[str, Any]]] = {}
    sonic_by_odp_olt: dict[tuple[str, str], list[dict[str, Any]]] = {}
    sonic_by_odp: dict[str, list[dict[str, Any]]] = {}
    for s in sonic_rows:
        vid = str(s.get("valins_id") or "").strip()
        if vid:
            sonic_by_valins.setdefault(vid, []).append(s)
        s_wo = str(s.get("wonum") or "").strip().upper()
        if s_wo:
            sonic_by_wonum.setdefault(s_wo, []).append(s)
        s_ord = str(s.get("no_order") or "").strip().upper()
        if s_ord:
            sonic_by_order.setdefault(s_ord, []).append(s)
            s_pref = _ao_prefix_key(s_ord)
            if s_pref:
                sonic_by_order.setdefault(s_pref, []).append(s)
        s_inet = str(s.get("no_internet") or "").strip()
        if s_inet:
            sonic_by_inet.setdefault(s_inet, []).append(s)
        s_cust = str(s.get("nama_costumer") or "").strip().upper()
        if s_cust:
            sonic_by_customer.setdefault(s_cust, []).append(s)
        for sn_val in (s.get("sn_set") or ([s.get("onu_sn")] if s.get("onu_sn") else [])):
            for sn_u in _sn_variants(str(sn_val or "")):
                sonic_by_sn.setdefault(sn_u, []).append(s)
        odp = str(s.get("odp") or "").upper()
        olt_k = str(s.get("olt_key") or "").strip()
        if odp and olt_k:
            sonic_by_odp_olt.setdefault((odp, olt_k), []).append(s)
        if odp:
            sonic_by_odp.setdefault(odp, []).append(s)
        for hsi in (s.get("hsi_map") or {}):
            sonic_by_hsi.setdefault(str(hsi).strip(), []).append(s)

    merged: list[dict[str, Any]] = []
    for row in sorted(by_order.values(), key=lambda x: float(x.get("_ts") or 0)):
        if not row.get("nik") and nik_lookup:
            row["nik"] = nik_lookup.get(str(row.get("nama_teknisi") or "").upper(), "")

        allowed_t = match_allowed_provi_tech(
            sender_id=str(row.get("_sender_id") or ""),
            nik=str(row.get("nik") or ""),
            name=str(row.get("nama_teknisi") or ""),
        )
        if allowed_only and allowed_t is None:
            continue
        if allowed_t is not None:
            row["nik"] = allowed_t["nik"]
            row["nama_teknisi"] = allowed_t["name"]
            if not row.get("sto"):
                row["sto"] = allowed_t["sto"]

        vid_list: list[str] = [str(v).strip() for v in (row.get("_valins_ids") or []) if str(v).strip()]
        vid = str(row.get("_valins_id") or "").strip()
        if vid and vid not in vid_list:
            vid_list.append(vid)
        sn_cur = str(row.get("onu_sn") or "").strip().upper()
        wo_cur = str(row.get("wonum") or "").strip().upper()
        ord_cur = str(row.get("no_order") or "").strip().upper()
        cust_cur = str(row.get("nama_costumer") or "").strip().upper()
        inet = str(row.get("no_internet") or "").strip()
        odp = str(row.get("_odp") or "").upper()
        olt_k = str(row.get("_olt_key") or "").strip()
        pt_ts = float(row.get("_ts") or 0)

        # Tahap 1: Cari di SONIC (SS2) via AO (termasuk prefix 20 char untuk typo) / WO / Id Pelanggan / Nama Pelanggan
        ord_pref = _ao_prefix_key(ord_cur)
        bridge_cands = (
            (sonic_by_order.get(ord_cur, []) if ord_cur else [])
            or (sonic_by_order.get(ord_pref, []) if ord_pref else [])
            or (sonic_by_wonum.get(wo_cur, []) if wo_cur else [])
            or (sonic_by_inet.get(inet, []) if inet else [])
            or (sonic_by_customer.get(cust_cur, []) if cust_cur else [])
        )
        for bc in bridge_cands:
            bvid = str(bc.get("valins_id") or "").strip()
            if bvid and bvid not in vid_list:
                vid_list.append(bvid)
            if not sn_cur and bc.get("onu_sn"):
                sn_cur = str(bc["onu_sn"]).strip().upper()
                row["onu_sn"] = sn_cur
            if not row.get("no_order") and bc.get("no_order"):
                row["no_order"] = str(bc["no_order"]).strip()
            if not row.get("wonum") and bc.get("wonum"):
                row["wonum"] = str(bc["wonum"]).strip().upper()
            if not row.get("nama_costumer") and bc.get("nama_costumer"):
                row["nama_costumer"] = str(bc["nama_costumer"]).strip()
            if not row.get("no_internet") and bc.get("no_internet"):
                row["no_internet"] = str(bc["no_internet"]).strip()

        # Tahap 2: Prioritas 1. Semua Valins ID (utamakan teks Valins APK yang punya QR ODP/Dropcore) -> 2. ONU SN (ASCII & Hex) -> 3. No.Internet -> 4. ODP+OLT -> 5. ODP
        valins_cands: list[dict[str, Any]] = []
        for v_id in vid_list:
            valins_cands.extend(sonic_by_valins.get(v_id, []))
        if valins_cands:
            qr_cands = [c for c in valins_cands if c.get("qr_odp") or c.get("dropcore_codes")]
            if qr_cands:
                valins_cands = qr_cands
        sn_cands: list[dict[str, Any]] = []
        for sn_v in _sn_variants(sn_cur):
            sn_cands.extend(sonic_by_sn.get(sn_v, []))
        candidates = (
            valins_cands
            or sn_cands
            or (sonic_by_hsi.get(inet, []) if inet else [])
            or (sonic_by_odp_olt.get((odp, olt_k), []) if (odp and olt_k) else [])
            or (sonic_by_odp.get(odp, []) if odp else [])
        )
        matched_sonic: dict[str, Any] | None = None
        if candidates:
            qr_pref = [c for c in candidates if c.get("qr_odp") or c.get("dropcore_codes")]
            pool = qr_pref or candidates
            matched_sonic = min(pool, key=lambda c: abs(float(c.get("_ts") or 0) - pt_ts))

        if matched_sonic:
            hsi_map: dict[str, tuple[str, str]] = matched_sonic.get("hsi_map") or {}
            port_no, port_sn = hsi_map.get(inet, ("", ""))
            if not row.get("onu_sn"):
                row["onu_sn"] = port_sn or matched_sonic.get("onu_sn") or ""
            if not row.get("qr_odp"):
                row["qr_odp"] = matched_sonic.get("qr_odp") or ""
            if not row.get("qr_pelanggan"):
                drop_by_port: dict[str, str] = matched_sonic.get("dropcore_by_port") or {}
                drop_codes: list[str] = matched_sonic.get("dropcore_codes") or []
                if port_no and port_no in drop_by_port:
                    row["qr_pelanggan"] = drop_by_port[port_no]
                elif len(drop_codes) == 1:
                    row["qr_pelanggan"] = drop_codes[0]
                elif drop_codes:
                    row["qr_pelanggan"] = ", ".join(drop_codes)
            if not row.get("tanggal_pi") and matched_sonic.get("time"):
                t_raw = str(matched_sonic["time"])
                tm = re.match(r"(\d{4})-(\d{2})-(\d{2})", t_raw)
                row["tanggal_pi"] = f"{tm.group(3)}/{tm.group(2)}/{tm.group(1)}" if tm else t_raw
            if not row.get("sto") and matched_sonic.get("odp"):
                row["sto"] = extract_sto_from_odp(matched_sonic["odp"])
        merged.append(row)
    return merged


def build_provi_rekap_xlsx(
    rows: list[dict[str, Any]],
    period_title: str = "",
    *,
    start_dt: datetime | None = None,
    end_dt: datetime | None = None,
) -> bytes:
    """Bangun file Excel (.xlsx) berisi tab PSB PROVI (17 kolom) & REKAP PSB."""
    wb = Workbook()
    ws = wb.active
    ws.title = "PSB PROVI"

    title_font = Font(bold=True, size=12)
    hdr_font = Font(bold=True, color="FFFFFF")
    hdr_fill = PatternFill("solid", fgColor="1F4E78")

    ws.append([period_title or datetime.now().strftime("%B %Y")])
    ws["A1"].font = title_font
    ws.append(PSB_PROVI_HEADERS)
    for col_idx in range(1, len(PSB_PROVI_HEADERS) + 1):
        cell = ws.cell(row=2, column=col_idx)
        cell.font = hdr_font
        cell.fill = hdr_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    field_keys = [
        "tanggal",
        "nik",
        "nama_teknisi",
        "type_order",
        "no_order",
        "wonum",
        "tanggal_pi",
        "nama_costumer",
        "alamat_instalasi",
        "no_internet",
        "onu_sn",
        "paket",
        "cp_pelanggan",
        "sto",
        "status",
        "qr_pelanggan",
        "qr_odp",
    ]
    for r in rows:
        ws.append([str(r.get(k) or "") for k in field_keys])

    ws.freeze_panes = "A3"
    last_row = max(ws.max_row, 3)
    ws.auto_filter.ref = f"A2:Q{last_row}"
    status_dv = DataValidation(
        type="list",
        formula1='"OGP,SURVEY,IKR OKE,IKR NOK,ACTCOMP,PS,SALDO,FALLOUT,K. PELANGGAN,K. TEKNIS,KENDALA SISTEM,KENDALA CUACA,VALIDASI,INTEGRASI"',
        allow_blank=True,
    )
    ws.add_data_validation(status_dv)
    status_dv.add(f"O3:O{last_row}")
    for col in ws.columns:
        max_len = max((len(str(c.value or "")) for c in col), default=10)
        ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 3, 12), 42)

    # Tab 2: REKAP PSB (per teknisi)
    ws_recap = wb.create_sheet("REKAP PSB")
    ws_recap.append(REKAP_PSB_HEADERS)
    for col_idx in range(1, len(REKAP_PSB_HEADERS) + 1):
        cell = ws_recap.cell(row=1, column=col_idx)
        cell.font = hdr_font
        cell.fill = hdr_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    counts: dict[str, dict[str, int]] = {}
    for r in rows:
        nm = str(r.get("nama_teknisi") or "").strip().upper()
        if not nm:
            continue
        tp = str(r.get("type_order") or "").strip().upper()
        bucket = counts.setdefault(nm, {"create": 0, "modify": 0, "orbit": 0})
        if tp == "ORBIT":
            bucket["orbit"] += 1
        elif tp == "MODIFY":
            bucket["modify"] += 1
        else:
            bucket["create"] += 1

    tot_c = tot_m = tot_o = 0
    for nm in sorted(counts):
        b = counts[nm]
        tot = b["create"] + b["modify"] + b["orbit"]
        tot_c += b["create"]
        tot_m += b["modify"]
        tot_o += b["orbit"]
        ws_recap.append([nm, b["create"], b["modify"], b["orbit"], tot])
    ws_recap.append(["TOTAL", tot_c, tot_m, tot_o, tot_c + tot_m + tot_o])
    for col_idx in range(1, len(REKAP_PSB_HEADERS) + 1):
        ws_recap.cell(row=ws_recap.max_row, column=col_idx).font = Font(bold=True)
    for col in ws_recap.columns:
        max_len = max((len(str(c.value or "")) for c in col), default=10)
        ws_recap.column_dimensions[col[0].column_letter].width = min(max(max_len + 3, 14), 32)

    # Tab 3: REKAP HARIAN (per tanggal untuk audit kelengkapan per hari)
    ws_daily = wb.create_sheet("REKAP HARIAN")
    daily_hdrs = ["Tanggal", "Jumlah Order", "Valins Terisi", "Keterangan"]
    ws_daily.append(daily_hdrs)
    for col_idx in range(1, len(daily_hdrs) + 1):
        cell = ws_daily.cell(row=1, column=col_idx)
        cell.font = hdr_font
        cell.fill = hdr_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    by_day: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        t = str(r.get("tanggal") or "").strip()
        if t:
            by_day.setdefault(t, []).append(r)

    day_keys: list[str] = []
    if start_dt and end_dt:
        cur_d = start_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        last_d = (end_dt - timedelta(seconds=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        while cur_d <= last_d:
            day_keys.append(cur_d.strftime("%d/%m/%Y"))
            cur_d += timedelta(days=1)
    for k in sorted(by_day):
        if k not in day_keys:
            day_keys.append(k)

    for dk in day_keys:
        items = by_day.get(dk, [])
        valins_cnt = sum(1 for it in items if it.get("onu_sn") or it.get("qr_odp"))
        note = "Ada order" if items else "Tidak ada order di grup"
        ws_daily.append([dk, len(items), valins_cnt, note])
    for col in ws_daily.columns:
        max_len = max((len(str(c.value or "")) for c in col), default=10)
        ws_daily.column_dimensions[col[0].column_letter].width = min(max(max_len + 3, 14), 32)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _match_dialog_id(
    dialogs: list[Any],
    env_val: str,
    keywords: tuple[str, ...],
    *,
    exclude: tuple[str, ...] = (),
) -> int | None:
    if env_val.strip().lstrip("-").isdigit():
        return int(env_val.strip())
    for kw in keywords:
        for d in dialogs:
            title = str(getattr(d, "name", "") or getattr(d, "title", "") or "").upper()
            if exclude and any(ex in title for ex in exclude):
                continue
            if kw in title:
                return int(d.id)
    return None


def parse_custom_rekap_range(raw: str) -> str:
    """Parse input rentang tanggal/bulan user menjadi format range_mode ('YYYY-MM-DD..YYYY-MM-DD' atau 'YYYY-MM')."""
    txt = str(raw or "").strip()
    if not txt:
        raise ValueError("Rentang tanggal tidak boleh kosong.")

    # Format 1 bulan penuh: MM/YYYY, MM-YYYY, atau YYYY-MM
    m_my = re.fullmatch(r"(\d{1,2})[/-](\d{4})", txt)
    if m_my:
        mm, yy = int(m_my.group(1)), int(m_my.group(2))
        datetime(yy, mm, 1)
        return f"{yy:04d}-{mm:02d}"
    m_ym = re.fullmatch(r"(\d{4})[/-](\d{1,2})", txt)
    if m_ym:
        yy, mm = int(m_ym.group(1)), int(m_ym.group(2))
        datetime(yy, mm, 1)
        return f"{yy:04d}-{mm:02d}"

    # Format tanggal (1 tanggal atau rentang 2 tanggal): DD/MM/YYYY, DD-MM-YYYY, atau YYYY-MM-DD
    tokens = re.findall(r"\d{4}[/-]\d{1,2}[/-]\d{1,2}|\d{1,2}[/-]\d{1,2}[/-]\d{4}", txt)
    if not tokens or len(tokens) > 2:
        raise ValueError(
            "Format tanggal tidak dikenali. Contoh: 01/11/2026 - 15/11/2026, 05/11/2026, atau 11/2026"
        )

    def _to_date(tok: str) -> datetime:
        parts = re.split(r"[/-]", tok)
        if len(parts[0]) == 4:
            return datetime(int(parts[0]), int(parts[1]), int(parts[2]))
        return datetime(int(parts[2]), int(parts[1]), int(parts[0]))

    d1 = _to_date(tokens[0])
    d2 = _to_date(tokens[1]) if len(tokens) == 2 else d1
    if d1 > d2:
        d1, d2 = d2, d1
    return f"{d1.strftime('%Y-%m-%d')}..{d2.strftime('%Y-%m-%d')}"


async def fetch_and_build_provi_rekap(
    state_dir: Path,
    tz: Any,
    range_mode: str = "today",
) -> tuple[bytes, str, dict[str, Any]]:
    """Ambil data dari grup PT SATU & SONIC via Telethon lalu hasilkan file .xlsx."""
    api_id_raw = os.getenv("TG_API_ID", "").strip()
    api_hash = os.getenv("TG_API_HASH", "").strip()
    session_str = os.getenv("TG_STRING_SESSION", "").strip()
    if not (api_id_raw and api_hash and session_str):
        raise RuntimeError("Kredensial Telethon (TG_API_ID / TG_API_HASH / TG_STRING_SESSION) belum diisi.")

    from telethon import TelegramClient
    from telethon.sessions import StringSession

    now_dt = datetime.now(tz)
    today_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    if range_mode == "yesterday":
        start_dt = today_start - timedelta(days=1)
        end_dt = today_start
        period_lbl = start_dt.strftime("%d %B %Y")
        fn_tag = start_dt.strftime("%Y%m%d")
    elif range_mode == "7d":
        start_dt = today_start - timedelta(days=6)
        end_dt = now_dt + timedelta(seconds=1)
        period_lbl = f"{start_dt.strftime('%d/%m/%Y')} - {now_dt.strftime('%d/%m/%Y')}"
        fn_tag = f"7d_{now_dt.strftime('%Y%m%d')}"
    elif range_mode == "month":
        start_dt = today_start.replace(day=1)
        end_dt = now_dt + timedelta(seconds=1)
        period_lbl = f"{MONTH_NAMES_ID.get(now_dt.month, now_dt.strftime('%B'))} {now_dt.year}"
        fn_tag = now_dt.strftime("%Y%m")
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\.\d{4}-\d{2}-\d{2}", str(range_mode or "").strip()):
        s_str, e_str = str(range_mode).strip().split("..", 1)
        d_s = datetime.strptime(s_str, "%Y-%m-%d")
        d_e = datetime.strptime(e_str, "%Y-%m-%d")
        if d_s > d_e:
            d_s, d_e = d_e, d_s
        start_dt = today_start.replace(year=d_s.year, month=d_s.month, day=d_s.day)
        end_dt = today_start.replace(year=d_e.year, month=d_e.month, day=d_e.day) + timedelta(days=1)
        period_lbl = (
            d_s.strftime("%d/%m/%Y")
            if d_s == d_e
            else f"{d_s.strftime('%d/%m/%Y')} - {d_e.strftime('%d/%m/%Y')}"
        )
        fn_tag = d_s.strftime("%Y%m%d") if d_s == d_e else f"{d_s.strftime('%Y%m%d')}_{d_e.strftime('%Y%m%d')}"
    elif range_mode == "prev_month" or re.fullmatch(r"\d{4}-\d{2}", str(range_mode or "").strip()):
        if range_mode == "prev_month":
            first_this = today_start.replace(day=1)
            prev_last = first_this - timedelta(days=1)
            target_y, target_m = prev_last.year, prev_last.month
        else:
            y_s, m_s = str(range_mode).strip().split("-", 1)
            target_y, target_m = int(y_s), int(m_s)
        start_dt = today_start.replace(year=target_y, month=target_m, day=1)
        end_dt = (start_dt + timedelta(days=32)).replace(day=1)
        period_lbl = f"{MONTH_NAMES_ID.get(target_m, start_dt.strftime('%B'))} {target_y}"
        fn_tag = f"{target_y}{target_m:02d}"
    else:
        start_dt = today_start
        end_dt = now_dt + timedelta(seconds=1)
        period_lbl = now_dt.strftime("%d/%m/%Y")
        fn_tag = now_dt.strftime("%Y%m%d")

    pt1_rows: list[dict[str, Any]] = []
    sonic_rows: list[dict[str, Any]] = []
    pt1_title = "-"
    sonic_title = "-"

    client = TelegramClient(StringSession(session_str), int(api_id_raw), api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError("Sesi Telethon belum terotorisasi.")
        dialogs = await client.get_dialogs(limit=150)
        pt1_id = _match_dialog_id(
            dialogs,
            os.getenv("PROVI_PT1_GROUP", ""),
            ("TEAM PT 1 NUNUKAN", "TEAM PT.1 NUNUKAN", "PT 1 NUNUKAN", "PT SATU", "PT1"),
            exclude=("SONIC",),
        )
        sonic_id = _match_dialog_id(
            dialogs,
            os.getenv("PROVI_SONIC_GROUP", ""),
            ("SONIC PT.1 NUNUKAN", "SONIC PT 1 NUNUKAN", "SONIC PT.1", "SONIC PT 1", "SONIC"),
        )
        if pt1_id is None and sonic_id is None:
            raise RuntimeError("Grup TEAM PT 1 NUNUKAN maupun SONIC PT.1 NUNUKAN tidak ditemukan di daftar grup Telethon.")

        scanned_counts = {"pt1": 0, "sonic": 0}
        sender_cache: dict[int, tuple[str, bool]] = {}

        async def _collect(chat_id: int | None, is_pt1: bool) -> str:
            if chat_id is None:
                return "-"
            ent = await client.get_entity(chat_id)
            title = str(getattr(ent, "title", "") or chat_id)
            # Mulai tepat dari end_dt (offset_date) agar tidak terpotong pesan bulan baru.
            # Perluas jendela [-3 hari, +5 hari] untuk menangkap teks Valins APK (QR-Code ODP & Dropcore) yang dikirim beda hari,
            # sementara order TASK ASSIGNED di TEAM PT 1 tetap dibatasi ketat pada [start_dt, end_dt).
            fetch_start = start_dt - timedelta(days=3)
            fetch_end = end_dt + timedelta(days=5)
            key_scan = "pt1" if is_pt1 else "sonic"
            async for msg in client.iter_messages(chat_id, offset_date=fetch_end, limit=25000):
                mdt = getattr(msg, "date", None)
                if not mdt:
                    continue
                if mdt.tzinfo is None:
                    mdt = mdt.replace(tzinfo=dt_timezone.utc)
                local_dt = mdt.astimezone(tz)
                if local_dt < fetch_start:
                    break
                if local_dt >= fetch_end:
                    continue
                scanned_counts[key_scan] += 1
                txt = getattr(msg, "message", "") or getattr(msg, "raw_text", "") or ""
                if not txt.strip():
                    continue
                if is_pt1:
                    up_txt = txt.upper()
                    if "VALINS ID" in up_txt or "QR-CODE ODP" in up_txt or "QR-CODE DROPCORE" in up_txt:
                        parsed_v = parse_sonic_valins_message(txt, local_dt)
                        if parsed_v:
                            sonic_rows.append(parsed_v)
                    if local_dt < start_dt or local_dt >= end_dt:
                        continue
                    s_id = getattr(msg, "sender_id", None)
                    s_name = ""
                    s_is_bot = False
                    if isinstance(s_id, int) and s_id > 0:
                        if s_id not in sender_cache:
                            try:
                                snd = await msg.get_sender()
                                fn = " ".join(
                                    p for p in (getattr(snd, "first_name", "") or "", getattr(snd, "last_name", "") or "") if p
                                ).strip()
                                sender_cache[s_id] = (fn, bool(getattr(snd, "bot", False)))
                            except Exception:
                                sender_cache[s_id] = ("", False)
                        s_name, s_is_bot = sender_cache[s_id]
                    parsed = parse_pt_satu_message(
                        txt,
                        local_dt,
                        sender_id=str(s_id or ""),
                        sender_name=s_name,
                        sender_is_bot=s_is_bot,
                        msg_id=getattr(msg, "id", None),
                        reply_to_msg_id=getattr(msg, "reply_to_msg_id", None),
                    )
                    if parsed:
                        pt1_rows.append(parsed)
                else:
                    parsed = parse_sonic_valins_message(txt, local_dt)
                    if parsed:
                        sonic_rows.append(parsed)
            return title

        pt1_title = await _collect(pt1_id, True)
        sonic_title = await _collect(sonic_id, False)
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

    nik_lookup, uid_lookup = _load_tech_lookups(state_dir)
    merged = merge_pt1_and_sonic(pt1_rows, sonic_rows, nik_lookup=nik_lookup, uid_lookup=uid_lookup)
    xlsx_bytes = build_provi_rekap_xlsx(merged, period_title=period_lbl, start_dt=start_dt, end_dt=end_dt)
    filename = f"REKAP_PSB_PROVI_{fn_tag}.xlsx"
    active_days = sorted({str(r.get("tanggal") or "") for r in merged if r.get("tanggal")})
    stats = {
        "total": len(merged),
        "pt1_count": len(pt1_rows),
        "sonic_count": len(sonic_rows),
        "scanned_pt1": scanned_counts["pt1"],
        "scanned_sonic": scanned_counts["sonic"],
        "active_days": len(active_days),
        "pt1_title": pt1_title,
        "sonic_title": sonic_title,
        "period": period_lbl,
    }
    return xlsx_bytes, filename, stats
