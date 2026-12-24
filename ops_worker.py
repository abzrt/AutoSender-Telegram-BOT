"""Worker integrasi Lensa Ops (https://ops.tacc.id/) untuk Assign/Reassign WO Provisioning & INC Assurance.

Alur API ops.tacc.id (Laravel + Inertia):
1. GET  /login                     -> cookie XSRF-TOKEN + laravel_session
2. POST /process-login             -> {username, password, logintype: "sso", remember: true} -> redirect /otp-verification
3. GET  /otp-verification          -> refresh XSRF-TOKEN
4. POST /verify-otp                -> {token: "<6-digit Google Authenticator OTP>"}
5. Simpan cookie sesi ke <state_dir>/ops_session.json + keep-alive berkala ke GET /api/session_login
6. Assign / Reassign Manual (/reassign-manual):
   - POST /api/reassign-manual/ff          -> {q: "<WONUM / INC>"} -> detail order + Work Zone (STO)
   - POST /api/reassign-manual/getTeknisi  -> {sto: "<Work Zone>"} -> daftar teknisi [{value, label}]
   - POST /api/reassign-manual/reassign    -> {data: <order_json>, nik: "<value>"} -> eksekusi assign/reassign
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import struct
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from cred_store import load_service_credential, save_service_credential

logger = logging.getLogger("telegram-autosender.ops")

OPS_BASE_URL = "https://ops.tacc.id"
LENSACORE_BASE_URL = "https://lensa-one.tacc.id:8024"
LENSACORE_WIDGET_ID = "w_dispatch_list"


def generate_totp_code(secret_b32: str, *, for_time: int | None = None, step: int = 30, digits: int = 6) -> str:
    """Hitung kode 6 digit TOTP (RFC 6238 / Google Authenticator) jika OPS_TOTP_SECRET diisi."""
    cleaned = re.sub(r"[^A-Z2-7]", "", (secret_b32 or "").upper())
    if not cleaned:
        return ""
    pad = "=" * (-len(cleaned) % 8)
    key = base64.b32decode(cleaned + pad)
    counter = int((for_time if for_time is not None else time.time()) // step)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return str(code_int).zfill(digits)


def extract_order_sto(order_data: dict[str, Any]) -> str:
    """Ambil Work Zone / STO dari objek hasil /api/reassign-manual/ff."""
    if not isinstance(order_data, dict):
        return ""
    for key in ("Work Zone", "work_zone", "workzone", "WORKZONE", "STO", "sto"):
        val = order_data.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    for key, val in order_data.items():
        if "work" in str(key).lower() and "zone" in str(key).lower() and val:
            return str(val).strip()
    return ""


def format_ops_order_summary_html(query_text: str, order_data: dict[str, Any], sto: str) -> str:
    """Format ringkasan detail order/tiket ops.tacc.id menjadi HTML rapi untuk Telegram."""
    priority_keys = (
        "Order Code",
        "WONUM",
        "Wonum",
        "wonum",
        "parent_wonum",
        "Incident",
        "Ticket ID",
        "external_id",
        "ticket_id",
        "SC Order No",
        "scorderno",
        "Work Zone",
        "work_zone",
        "STO",
        "sto",
        "Service Number",
        "service_num",
        "servicenum",
        "No Internet",
        "Customer Name",
        "customer_type",
        "customer_segment",
        "Contact Number",
        "Address",
        "Service Address",
        "Status",
        "status",
        "detail_status",
        "booking_date",
        "bookingdate",
        "Status Date",
        "Assigned",
        "Technician",
        "Teknisi",
        "chief",
        "chief_name",
        "Labor",
        "labor",
        "summary",
        "description",
    )
    lines = [
        f"<b>📋 Detail Order Lensa Ops</b> (<code>{html.escape(query_text)}</code>)",
        f"🏢 STO / Work Zone: <code>{html.escape(sto or '-')}</code>",
        "",
    ]
    shown: set[str] = set()
    field_lines: list[str] = []
    for k in priority_keys:
        if k in order_data and order_data[k] not in (None, ""):
            val = str(order_data[k]).strip()
            if len(val) > 120:
                val = val[:117] + "..."
            field_lines.append(f"• <b>{html.escape(str(k))}:</b> <code>{html.escape(val)}</code>")
            shown.add(k)

    # Tambahkan field penting lain jika ringkasan masih sedikit
    if len(field_lines) < 8:
        for k, v in order_data.items():
            if str(k).startswith("_") or k in shown or v in (None, "") or isinstance(v, (dict, list)):
                continue
            val = str(v).strip()
            if not val:
                continue
            if len(val) > 100:
                val = val[:97] + "..."
            field_lines.append(f"• <b>{html.escape(str(k))}:</b> <code>{html.escape(val)}</code>")
            shown.add(k)
            if len(field_lines) >= 12:
                break

    lines.extend(field_lines or ["<i>Data order ditemukan.</i>"])
    return "\n".join(lines)


class OpsAssignWorker:
    """Persistent HTTP session worker untuk https://ops.tacc.id/ (Login + Google Authenticator OTP + Assign Manual)."""

    def __init__(self, state_dir: Path) -> None:
        self.state_file = state_dir / "ops_session.json"
        self._locks: dict[int, asyncio.Lock] = {}
        self._clients: dict[int, httpx.AsyncClient] = {}
        self._otp_future: asyncio.Future[str] | None = None
        self.waiting_for_otp: bool = False
        self.session_active: bool = False
        self.last_keepalive_at: str = "-"
        self._disconnect_notified: bool = False
        self._lc_token: str = ""
        self._lc_token_exp: float = 0.0
        self._lc_allowed_areas: list[str] = []

    def _now_wita(self) -> datetime:
        return datetime.now(timezone(timedelta(hours=8)))

    def _get_lock(self) -> asyncio.Lock:
        lid = id(asyncio.get_running_loop())
        lock = self._locks.get(lid)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[lid] = lock
        return lock

    def _credentials(self) -> tuple[str, str, str, str]:
        saved_u, saved_p = load_service_credential(self.state_file.parent, "ops")
        user = saved_u or os.getenv("OPS_USER", "").strip()
        pwd = saved_p or os.getenv("OPS_PASS", "").strip()
        login_type = os.getenv("OPS_LOGIN_TYPE", "sso").strip().lower() or "sso"
        totp_secret = os.getenv("OPS_TOTP_SECRET", "").strip()
        if not user or not pwd:
            raise RuntimeError(
                "Kredensial Lensa Ops belum diatur. Set environment variable OPS_USER dan OPS_PASS."
            )
        return user, pwd, login_type, totp_secret

    def set_credentials(self, new_pass: str, new_user: str | None = None) -> tuple[str, str]:
        """Perbarui password (dan opsional NIK/user) Lensa Ops / TACC lalu reset sesi lama."""
        saved_u, _ = load_service_credential(self.state_file.parent, "ops")
        eff_user = (new_user or "").strip() or saved_u or os.getenv("OPS_USER", "").strip()
        user, pwd = save_service_credential(
            self.state_file.parent,
            "ops",
            user=eff_user,
            password=new_pass,
            env_user="OPS_USER",
            env_pass="OPS_PASS",
        )
        self.session_active = False
        self._lc_token = ""
        self._lc_token_exp = 0.0
        self._clients.clear()
        try:
            if self.state_file.exists():
                self.state_file.unlink()
        except Exception:
            pass
        return user, pwd

    def get_status(self) -> dict[str, Any]:
        return {
            "session_active": self.session_active,
            "waiting_for_otp": self.waiting_for_otp,
            "last_keepalive_at": self.last_keepalive_at,
        }

    def submit_otp(self, code: str) -> bool:
        """Terima kode OTP 6 digit Google Authenticator dari perintah /otpops Telegram."""
        clean = re.sub(r"\D+", "", code or "")
        if len(clean) < 6:
            return False
        if self._otp_future and not self._otp_future.done():
            self._otp_future.set_result(clean[:6])
            return True
        return False

    def _get_client(self) -> httpx.AsyncClient:
        lid = id(asyncio.get_running_loop())
        client = self._clients.get(lid)
        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                base_url=OPS_BASE_URL,
                timeout=30.0,
                follow_redirects=False,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"
                    ),
                },
            )
            self._load_cookies_into_client(client)
            self._clients[lid] = client
        return client

    def _load_cookies_into_client(self, client: httpx.AsyncClient) -> None:
        if not self.state_file.exists():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for item in raw:
                    name = item.get("name")
                    value = item.get("value")
                    domain = item.get("domain") or "ops.tacc.id"
                    path = item.get("path") or "/"
                    if name and value is not None:
                        client.cookies.set(str(name), str(value), domain=str(domain), path=str(path))
        except Exception as exc:
            logger.warning("[OPS] Gagal memuat ops_session.json: %s", exc)

    def _save_cookies_from_client(self, client: httpx.AsyncClient) -> None:
        try:
            items: list[dict[str, str]] = []
            for cookie in client.cookies.jar:
                items.append(
                    {
                        "name": cookie.name,
                        "value": cookie.value or "",
                        "domain": cookie.domain or "ops.tacc.id",
                        "path": cookie.path or "/",
                    }
                )
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(json.dumps(items, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.warning("[OPS] Gagal menyimpan ops_session.json: %s", exc)

    def _xsrf_headers(self, client: httpx.AsyncClient, referer: str = f"{OPS_BASE_URL}/reassign-manual") -> dict[str, str]:
        raw_xsrf = client.cookies.get("XSRF-TOKEN", "")
        return {
            "X-XSRF-TOKEN": urllib.parse.unquote(raw_xsrf),
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json",
            "Referer": referer,
        }

    async def _is_session_authenticated(self, client: httpx.AsyncClient) -> bool:
        try:
            resp = await client.get("/reassign-manual")
            if resp.status_code == 200 and "/login" not in str(resp.url).lower():
                return True
            return False
        except Exception:
            return False

    async def _perform_login_and_otp(
        self,
        client: httpx.AsyncClient,
        notify_otp_cb: Callable[[str], Awaitable[None]] | None,
    ) -> None:
        user, pwd, login_type, totp_secret = self._credentials()
        client.cookies.clear()

        r_login_page = await client.get("/login")
        r_login_page.raise_for_status()

        r_login = await client.post(
            "/process-login",
            json={
                "username": user,
                "password": pwd,
                "logintype": login_type,
                "remember": True,
            },
            headers=self._xsrf_headers(client, referer=f"{OPS_BASE_URL}/login"),
        )
        loc = str(r_login.headers.get("location") or "").lower()
        if r_login.status_code >= 500:
            raise RuntimeError(
                f"Server login Lensa Ops / SSO sedang gangguan (HTTP {r_login.status_code}). Coba lagi beberapa saat."
            )
        if r_login.status_code in (401, 422) or ("/login" in loc and "/otp" not in loc):
            raise RuntimeError(
                f"Login Lensa Ops gagal untuk NIK {user} (logintype={login_type}). Periksa OPS_USER / OPS_PASS."
            )

        # Jika diarahkan ke halaman OTP Google Authenticator
        if "/otp" in loc or not await self._is_session_authenticated(client):
            r_otp_page = await client.get("/otp-verification")
            if r_otp_page.status_code in (301, 302, 303) and "/login" in str(r_otp_page.headers.get("location") or "").lower():
                raise RuntimeError(f"Login Lensa Ops ditolak (kembali ke /login) untuk NIK {user}.")

            otp_code = ""
            if totp_secret:
                srv_ts: int | None = None
                srv_date = r_otp_page.headers.get("date")
                if srv_date:
                    try:
                        srv_ts = int(parsedate_to_datetime(srv_date).timestamp())
                    except Exception:
                        srv_ts = None
                otp_code = generate_totp_code(totp_secret, for_time=srv_ts)
            if not otp_code:
                loop = asyncio.get_running_loop()
                self._otp_future = loop.create_future()
                self.waiting_for_otp = True
                try:
                    if notify_otp_cb:
                        await notify_otp_cb(
                            "🔐 <b>Lensa Ops (ops.tacc.id) Membutuhkan Kode OTP!</b>\n\n"
                            "Buka <b>Google Authenticator → Lensa Ops</b>, lalu kirim perintah:\n"
                            "<code>/otpops 123456</code>\n\n"
                            "<i>(Batas waktu 3 menit. Setelah berhasil, sesi akan disimpan otomatis di server.)</i>"
                        )
                    otp_code = await asyncio.wait_for(self._otp_future, timeout=180)
                finally:
                    self.waiting_for_otp = False
                    self._otp_future = None

            r_verify = await client.post(
                "/verify-otp",
                json={"token": otp_code},
                headers=self._xsrf_headers(client, referer=f"{OPS_BASE_URL}/otp-verification"),
            )
            v_loc = str(r_verify.headers.get("location") or "").lower()
            if r_verify.status_code in (401, 422) or "/otp" in v_loc or "/login" in v_loc:
                raise RuntimeError("Kode OTP Google Authenticator ditolak / kadaluarsa. Coba lagi dengan kode terbaru.")

            if not await self._is_session_authenticated(client):
                raise RuntimeError("Verifikasi OTP Lensa Ops belum menghasilkan sesi aktif. Coba lagi.")

        self._save_cookies_from_client(client)
        self.session_active = True
        self._disconnect_notified = False
        self.last_keepalive_at = self._now_wita().strftime("%H:%M WITA")
        logger.info("[OPS] Login & OTP Google Authenticator berhasil (NIK=%s).", user)

    async def _ensure_authenticated(
        self,
        client: httpx.AsyncClient,
        notify_otp_cb: Callable[[str], Awaitable[None]] | None,
    ) -> None:
        if await self._is_session_authenticated(client):
            self.session_active = True
            self._disconnect_notified = False
            self.last_keepalive_at = self._now_wita().strftime("%H:%M WITA")
            return
        await self._perform_login_and_otp(client, notify_otp_cb)

    async def _get_lensacore_session(
        self,
        client: httpx.AsyncClient,
        notify_otp_cb: Callable[[str], Awaitable[None]] | None,
        *,
        force_refresh: bool = False,
    ) -> tuple[str, list[str]]:
        """Ambil session_token Lensa Core (lensa-one.tacc.id:8024) + daftar STO yang diizinkan."""
        if not force_refresh and self._lc_token and time.time() < self._lc_token_exp - 60:
            return self._lc_token, list(self._lc_allowed_areas or ["NNK", "SNY"])

        r = await client.get("/lensacore/session", headers={"Accept": "application/json"})
        if r.status_code in (302, 401, 419):
            await self._perform_login_and_otp(client, notify_otp_cb)
            r = await client.get("/lensacore/session", headers={"Accept": "application/json"})
        if r.status_code != 200:
            raise RuntimeError(f"Gagal mengambil sesi Lensa Core (HTTP {r.status_code}).")

        data = r.json()
        tok = str(data.get("session_token") or "").strip()
        if not tok:
            raise RuntimeError("Token sesi Lensa Core kosong.")

        allowed_areas: list[str] = []
        exp_ts = time.time() + float(data.get("expires_in") or 1800)
        try:
            parts = tok.removeprefix("sess_").split(".")
            if len(parts) >= 2:
                pad = "=" * (-len(parts[1]) % 4)
                payload = json.loads(base64.urlsafe_b64decode(parts[1] + pad).decode("utf-8", errors="replace"))
                if isinstance(payload.get("allowed_area_ids"), list):
                    allowed_areas = [str(a).strip().upper() for a in payload["allowed_area_ids"] if str(a).strip()]
                raw_exp = payload.get("exp")
                if isinstance(raw_exp, (int, float)):
                    exp_ts = float(raw_exp) / 1000.0 if raw_exp > 1e12 else float(raw_exp)
        except Exception:
            pass

        self._lc_token = tok
        self._lc_token_exp = exp_ts
        self._lc_allowed_areas = allowed_areas or ["NNK", "SNY"]
        return self._lc_token, list(self._lc_allowed_areas)

    @staticmethod
    def _build_lensacore_techs(
        widget_data: dict[str, Any],
        allowed_stos: set[str] | list[str] | tuple[str, ...] | None = None,
    ) -> list[dict[str, str]]:
        """Susun daftar teknisi dari w_dispatch_list sesuai filter STO (NNK, SNY, MLN, TPE)."""
        target_stos = (
            {str(s).strip().upper() for s in allowed_stos if str(s).strip()}
            if allowed_stos is not None
            else {"NNK", "SNY", "MLN", "TPE"}
        )
        seen: set[str] = set()
        result: list[dict[str, str]] = []
        for bucket in ("technicians", "reassign_technicians"):
            items = widget_data.get(bucket) or []
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                nik = str(item.get("nik") or "").strip()
                if not nik or nik in seen:
                    continue
                wzs = {
                    z.strip().upper()
                    for z in re.split(r"[,;/\s]+", str(item.get("workzone") or ""))
                    if z.strip()
                }
                if target_stos and not (wzs & target_stos):
                    continue
                seen.add(nik)
                name = str(item.get("name") or nik).strip()
                utype = str(item.get("user_type") or item.get("unit") or "").strip()
                short_tag = utype.replace("TEKNISI_", "")[:12]
                matched_wzs = sorted(wzs & target_stos) if target_stos else sorted(wzs)
                sto_tag = "/".join(matched_wzs)
                label = f"{name} - {nik}" + (f" [{sto_tag}" + (f"/{short_tag}]" if short_tag else "]") if sto_tag else (f" [{short_tag}]" if short_tag else ""))
                result.append({"value": nik, "label": label})
        result.sort(key=lambda x: x["label"].lower())
        return result

    async def _search_order_lensacore(
        self,
        client: httpx.AsyncClient,
        clean_q: str,
        notify_otp_cb: Callable[[str], Awaitable[None]] | None,
        *,
        allowed_stos: set[str] | list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any] | None:
        """Cari WO Fulfillment / INC Assurance langsung di Lensa Core (w_dispatch_list)."""
        tok, areas = await self._get_lensacore_session(client, notify_otp_cb)
        hdrs = {
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json",
            "Origin": OPS_BASE_URL,
            "Referer": f"{OPS_BASE_URL}/",
        }
        widget_by_sto: dict[str, dict[str, Any]] = {}
        async with httpx.AsyncClient(base_url=LENSACORE_BASE_URL, timeout=30.0, headers=hdrs) as lc:
            # 1. Cari pada daftar aktif (WO Fulfillment & WO Assurance) per STO yang diizinkan
            for sto in areas:
                rw = await lc.get(
                    f"/api/widgets/{LENSACORE_WIDGET_ID}",
                    params={"area_id": sto, "include_workorders": "1", "include_assurance": "1"},
                )
                if rw.status_code in (401, 403):
                    tok, areas = await self._get_lensacore_session(client, notify_otp_cb, force_refresh=True)
                    lc.headers["Authorization"] = f"Bearer {tok}"
                    rw = await lc.get(
                        f"/api/widgets/{LENSACORE_WIDGET_ID}",
                        params={"area_id": sto, "include_workorders": "1", "include_assurance": "1"},
                    )
                if rw.status_code != 200:
                    continue
                wd = (rw.json() or {}).get("widget", {}).get("data", {})
                if not isinstance(wd, dict):
                    continue
                widget_by_sto[sto] = wd

                for item in wd.get("workorders") or []:
                    if not isinstance(item, dict):
                        continue
                    keys = (item.get("wonum"), item.get("parent_wonum"), item.get("scorderno"), item.get("servicenum"))
                    if any(str(v or "").strip().upper() == clean_q for v in keys):
                        order_sto = str(item.get("sto") or sto).strip().upper()
                        return {
                            "query": clean_q,
                            "order": {**item, "_ops_kind": "ff"},
                            "sto": order_sto,
                            "technicians": self._build_lensacore_techs(wd, allowed_stos),
                        }

                for item in wd.get("assurance_workorders") or []:
                    if not isinstance(item, dict):
                        continue
                    keys = (item.get("external_id"), item.get("ticket_id"), item.get("wonum"), item.get("service_num"))
                    if any(str(v or "").strip().upper() == clean_q for v in keys):
                        order_sto = str(item.get("work_zone") or sto).strip().upper()
                        return {
                            "query": clean_q,
                            "order": {**item, "_ops_kind": "asr"},
                            "sto": order_sto,
                            "technicians": self._build_lensacore_techs(wd, allowed_stos),
                        }

            # 2. Fallback '+ Add WO' lookup (dispatch_lookup_assurance / dispatch_lookup_wo)
            is_inc = clean_q.startswith("INC")
            lookup_body = (
                {"action": "dispatch_lookup_assurance", "inc": clean_q}
                if is_inc
                else {"action": "dispatch_lookup_wo", "wonum": clean_q}
            )
            r_lu = await lc.post(f"/api/widgets/{LENSACORE_WIDGET_ID}/action", json=lookup_body)
            if r_lu.status_code == 401:
                tok, areas = await self._get_lensacore_session(client, notify_otp_cb, force_refresh=True)
                lc.headers["Authorization"] = f"Bearer {tok}"
                r_lu = await lc.post(f"/api/widgets/{LENSACORE_WIDGET_ID}/action", json=lookup_body)
            if r_lu.status_code == 403:
                logger.info("[OPS] Add WO lookup %s -> HTTP 403 (%s)", clean_q, (r_lu.text or "")[:160])
            if r_lu.status_code == 200:
                lu = r_lu.json() or {}
                has_hit = bool(
                    (not lu.get("error") or lu.get("already_assigned"))
                    and (
                        lu.get("found")
                        or lu.get("already_assigned")
                        or ((lu.get("wonum") or lu.get("external_id")) and (lu.get("status") or lu.get("bookingdate") or lu.get("booking_date")))
                    )
                )
                if has_hit:
                    kind = str(lu.get("kind") or ("assurance" if is_inc else "fulfillment")).lower()
                    order_sto = str(lu.get("workzone") or (areas[0] if areas else "NNK")).strip().upper()
                    wd_ref = widget_by_sto.get(order_sto) or (next(iter(widget_by_sto.values()), {}))
                    if kind == "assurance":
                        bdate = str(lu.get("booking_date") or lu.get("bookingdate") or "")[:10]
                        ext_id = str(lu.get("external_id") or clean_q).strip()
                        raw_wo = str(lu.get("wonum") or "").strip()
                        mapped_wo = "" if (not raw_wo or raw_wo.upper() == ext_id.upper() or raw_wo.upper().startswith("INC")) else raw_wo
                        mapped = {
                            "chief": str(lu.get("current_chief") or ""),
                            "chief_name": lu.get("name"),
                            "wonum": mapped_wo,
                            "external_id": ext_id,
                            "ticket_id": ext_id,
                            "booking_date": bdate,
                            "booking_id": lu.get("booking_id"),
                            "status": str(lu.get("status") or ""),
                            "customer_segment": lu.get("customer_segment"),
                            "summary": lu.get("description"),
                            "reported_date": lu.get("reported_date"),
                            "work_zone": order_sto,
                            "_ops_kind": "asr",
                        }
                    else:
                        bdate = str(lu.get("booking_date") or lu.get("bookingdate") or "")[:10]
                        wo_num = str(lu.get("wonum") or clean_q).strip()
                        mapped = {
                            "labor": str(lu.get("current_chief") or lu.get("nik") or ""),
                            "wonum": wo_num,
                            "parent_wonum": wo_num,
                            "description": str(lu.get("description") or ""),
                            "status": str(lu.get("status") or ""),
                            "bookingdate": bdate,
                            "chief_code": lu.get("current_chief"),
                            "bookingid": lu.get("booking_id"),
                            "sto": order_sto,
                            "_ops_kind": "ff",
                        }
                    return {
                        "query": clean_q,
                        "order": mapped,
                        "sto": order_sto,
                        "technicians": self._build_lensacore_techs(wd_ref, allowed_stos),
                    }
                # Jika Add WO sukses tanpa payload lengkap, lakukan test search ulang di w_dispatch_list
                if not lu.get("error"):
                    for sto in areas:
                        rw2 = await lc.get(
                            f"/api/widgets/{LENSACORE_WIDGET_ID}",
                            params={"area_id": sto, "include_workorders": "1", "include_assurance": "1"},
                        )
                        if rw2.status_code != 200:
                            continue
                        wd2 = (rw2.json() or {}).get("widget", {}).get("data", {})
                        if not isinstance(wd2, dict):
                            continue
                        for item in wd2.get("assurance_workorders") or []:
                            if not isinstance(item, dict):
                                continue
                            keys = (item.get("external_id"), item.get("ticket_id"), item.get("wonum"), item.get("service_num"))
                            if any(str(v or "").strip().upper() == clean_q for v in keys):
                                order_sto = str(item.get("work_zone") or sto).strip().upper()
                                return {
                                    "query": clean_q,
                                    "order": {**item, "_ops_kind": "asr"},
                                    "sto": order_sto,
                                    "technicians": self._build_lensacore_techs(wd2, allowed_stos),
                                }
                        for item in wd2.get("workorders") or []:
                            if not isinstance(item, dict):
                                continue
                            keys = (item.get("wonum"), item.get("parent_wonum"), item.get("scorderno"), item.get("servicenum"))
                            if any(str(v or "").strip().upper() == clean_q for v in keys):
                                order_sto = str(item.get("sto") or sto).strip().upper()
                                return {
                                    "query": clean_q,
                                    "order": {**item, "_ops_kind": "ff"},
                                    "sto": order_sto,
                                    "technicians": self._build_lensacore_techs(wd2, allowed_stos),
                                }
        return None

    async def search_order(
        self,
        query: str,
        notify_otp_cb: Callable[[str], Awaitable[None]] | None = None,
        *,
        allowed_stos: set[str] | list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Cari WO Provisioning / INC Assurance di ops.tacc.id (utamakan Lensa Core w_dispatch_list) & ambil teknisi."""
        clean_q = (query or "").strip().upper()
        if not clean_q:
            raise ValueError("Nomor WO / INC tidak boleh kosong.")

        async with self._get_lock():
            client = self._get_client()
            await self._ensure_authenticated(client, notify_otp_cb)

            # Utamakan Lensa Core (w_dispatch_list) agar assign mengupdate ops.tacc.id & WFMTA sekaligus
            try:
                lc_res = await self._search_order_lensacore(client, clean_q, notify_otp_cb, allowed_stos=allowed_stos)
                if lc_res is not None:
                    self._save_cookies_from_client(client)
                    self.session_active = True
                    self.last_keepalive_at = self._now_wita().strftime("%H:%M WITA")
                    return lc_res
            except Exception as exc:
                logger.warning("[OPS] Pencarian Lensa Core gagal, fallback ke reassign-manual: %s", exc)

            r_ff = await client.post(
                "/api/reassign-manual/ff",
                json={"q": clean_q},
                headers=self._xsrf_headers(client),
            )
            if r_ff.status_code in (302, 401, 419):
                await self._perform_login_and_otp(client, notify_otp_cb)
                r_ff = await client.post(
                    "/api/reassign-manual/ff",
                    json={"q": clean_q},
                    headers=self._xsrf_headers(client),
                )
            elif r_ff.status_code >= 500:
                await asyncio.sleep(1.0)
                r_ff = await client.post(
                    "/api/reassign-manual/ff",
                    json={"q": clean_q},
                    headers=self._xsrf_headers(client),
                )

            if r_ff.status_code != 200:
                raise RuntimeError(f"Order '{clean_q}' tidak ditemukan di ops.tacc.id (HTTP {r_ff.status_code}).")

            try:
                order_data = r_ff.json()
            except Exception as exc:
                raise RuntimeError(f"Respons pencarian '{clean_q}' bukan JSON valid.") from exc

            if not isinstance(order_data, dict) or not order_data:
                raise RuntimeError(f"Order '{clean_q}' tidak ditemukan di ops.tacc.id.")

            sto = extract_order_sto(order_data)
            r_tech = await client.post(
                "/api/reassign-manual/getTeknisi",
                json={"sto": sto},
                headers=self._xsrf_headers(client),
            )
            technicians: list[dict[str, str]] = []
            if r_tech.status_code == 200:
                try:
                    raw_techs = r_tech.json()
                    if isinstance(raw_techs, list):
                        for item in raw_techs:
                            if isinstance(item, dict) and item.get("value") is not None:
                                technicians.append(
                                    {
                                        "value": str(item["value"]).strip(),
                                        "label": str(item.get("label") or item["value"]).strip(),
                                    }
                                )
                except Exception:
                    pass

            self._save_cookies_from_client(client)
            self.session_active = True
            self.last_keepalive_at = self._now_wita().strftime("%H:%M WITA")
            return {
                "query": clean_q,
                "order": order_data,
                "sto": sto,
                "technicians": technicians,
            }

    async def add_wo_lookup(
        self,
        query: str,
        notify_otp_cb: Callable[[str], Awaitable[None]] | None = None,
        *,
        allowed_stos: set[str] | list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Lookup langsung melalui fitur '+ Add WO' Lensa Core (dispatch_lookup_assurance / dispatch_lookup_wo)."""
        clean_q = (query or "").strip().upper()
        if not clean_q:
            raise ValueError("Nomor WO / INC tidak boleh kosong.")

        async with self._get_lock():
            client = self._get_client()
            await self._ensure_authenticated(client, notify_otp_cb)
            tok, areas = await self._get_lensacore_session(client, notify_otp_cb)
            hdrs = {
                "Authorization": f"Bearer {tok}",
                "Content-Type": "application/json",
                "Origin": OPS_BASE_URL,
                "Referer": f"{OPS_BASE_URL}/",
            }
            is_inc = clean_q.startswith("INC")
            lookup_body = (
                {"action": "dispatch_lookup_assurance", "inc": clean_q}
                if is_inc
                else {"action": "dispatch_lookup_wo", "wonum": clean_q}
            )
            async with httpx.AsyncClient(base_url=LENSACORE_BASE_URL, timeout=30.0, headers=hdrs) as lc:
                r_lu = await lc.post(f"/api/widgets/{LENSACORE_WIDGET_ID}/action", json=lookup_body)
                if r_lu.status_code == 401:
                    tok, areas = await self._get_lensacore_session(client, notify_otp_cb, force_refresh=True)
                    lc.headers["Authorization"] = f"Bearer {tok}"
                    r_lu = await lc.post(f"/api/widgets/{LENSACORE_WIDGET_ID}/action", json=lookup_body)

                lu: dict[str, Any] = {}
                try:
                    raw_lu = r_lu.json()
                    if isinstance(raw_lu, dict):
                        lu = raw_lu
                except Exception:
                    pass

                if r_lu.status_code != 200 or (lu.get("error") and not lu.get("already_assigned")):
                    err_msg = str(lu.get("error") or lu.get("message") or f"HTTP {r_lu.status_code}").strip()
                    raise RuntimeError(f"Add WO '{clean_q}': {err_msg}")

                kind = str(lu.get("kind") or ("assurance" if is_inc else "fulfillment")).lower()
                order_sto = str(lu.get("workzone") or (areas[0] if areas else "NNK")).strip().upper()
                wd_ref: dict[str, Any] = {}
                for sto in ([order_sto] + [a for a in areas if a != order_sto]):
                    rw = await lc.get(
                        f"/api/widgets/{LENSACORE_WIDGET_ID}",
                        params={"area_id": sto, "include_workorders": "1", "include_assurance": "1"},
                    )
                    if rw.status_code == 200:
                        wd_try = (rw.json() or {}).get("widget", {}).get("data", {})
                        if isinstance(wd_try, dict) and (wd_try.get("technicians") or wd_try.get("reassign_technicians")):
                            wd_ref = wd_try
                            break

                bdate = str(lu.get("booking_date") or lu.get("bookingdate") or "")[:10]
                if kind == "assurance":
                    ext_id = str(lu.get("external_id") or clean_q).strip()
                    raw_wo = str(lu.get("wonum") or "").strip()
                    mapped_wo = "" if (not raw_wo or raw_wo.upper() == ext_id.upper() or raw_wo.upper().startswith("INC")) else raw_wo
                    mapped: dict[str, Any] = {
                        "chief": str(lu.get("current_chief") or ""),
                        "chief_name": lu.get("name"),
                        "wonum": mapped_wo,
                        "external_id": ext_id,
                        "ticket_id": ext_id,
                        "booking_date": bdate,
                        "booking_id": lu.get("booking_id"),
                        "status": str(lu.get("status") or ""),
                        "customer_segment": lu.get("customer_segment"),
                        "summary": lu.get("description"),
                        "reported_date": lu.get("reported_date"),
                        "work_zone": order_sto,
                        "_ops_kind": "asr",
                    }
                else:
                    wo_num = str(lu.get("wonum") or clean_q).strip()
                    ext_id = wo_num
                    mapped = {
                        "labor": str(lu.get("current_chief") or lu.get("nik") or ""),
                        "wonum": wo_num,
                        "parent_wonum": wo_num,
                        "description": str(lu.get("description") or ""),
                        "status": str(lu.get("status") or ""),
                        "bookingdate": bdate,
                        "chief_code": lu.get("current_chief"),
                        "bookingid": lu.get("booking_id"),
                        "sto": order_sto,
                        "_ops_kind": "ff",
                    }

                self._save_cookies_from_client(client)
                self.session_active = True
                self.last_keepalive_at = self._now_wita().strftime("%H:%M WITA")
                return {
                    "query": clean_q,
                    "order": mapped,
                    "sto": order_sto,
                    "technicians": self._build_lensacore_techs(wd_ref, allowed_stos),
                    "add_wo_meta": {
                        "kind": kind,
                        "inc": ext_id,
                        "wonum": str(lu.get("wonum") or "").strip(),
                        "status": str(lu.get("status") or "").strip(),
                        "reported_date": str(lu.get("reported_date") or "").strip(),
                        "booking_date": str(lu.get("booking_date") or lu.get("bookingdate") or "").strip(),
                        "booking_id": lu.get("booking_id"),
                        "current_chief": str(lu.get("current_chief") or "").strip(),
                        "description": str(lu.get("description") or "").strip(),
                        "already_assigned": bool(lu.get("already_assigned")),
                        "found": bool(lu.get("found")),
                    },
                }

    async def assign_order(
        self,
        order_data: dict[str, Any],
        tech_nik: str,
        notify_otp_cb: Callable[[str], Awaitable[None]] | None = None,
        *,
        reason: str = "Lain-lain: WO tidak bisa di pickup",
    ) -> dict[str, Any]:
        """Eksekusi Assign / Reassign ke teknisi pilihan via Lensa Core (WO Fulfillment/Assurance) atau reassign-manual."""
        clean_nik = (tech_nik or "").strip()
        if not order_data or not clean_nik:
            raise ValueError("Data order dan NIK teknisi wajib diisi.")
        raw_reason = (reason or "").strip()
        if len(raw_reason) < 15:
            raw_reason = "Lain-lain: WO tidak bisa di pickup"
        clean_reason = raw_reason[:500]

        async with self._get_lock():
            client = self._get_client()
            await self._ensure_authenticated(client, notify_otp_cb)

            ops_kind = str(order_data.get("_ops_kind") or "").lower()
            if ops_kind in ("ff", "asr"):
                tok, _ = await self._get_lensacore_session(client, notify_otp_cb)
                if ops_kind == "ff":
                    parent_wo = str(order_data.get("parent_wonum") or order_data.get("wonum") or "").strip()
                    action_payload: dict[str, Any] = {
                        "action": "reassign_wo",
                        "parent": parent_wo,
                        "wonum": parent_wo,
                        "chief_code": order_data.get("chief_code") or None,
                        "labor_nik": str(order_data.get("labor") or "").strip(),
                        "new_nik": clean_nik,
                        "reason": clean_reason,
                    }
                else:
                    raw_wo = str(order_data.get("wonum") or "").strip()
                    ext_id = str(order_data.get("external_id") or order_data.get("ticket_id") or "").strip()
                    action_payload = {
                        "action": "reassign_assurance_wo",
                        "wonum": "" if raw_wo.upper().startswith("INC") else raw_wo,
                        "external_id": ext_id,
                        "booking_date": str(order_data.get("booking_date") or order_data.get("bookingdate") or "")[:10],
                        "booking_id": order_data.get("booking_id") or None,
                        "chief": str(order_data.get("chief") or order_data.get("current_chief") or "").strip(),
                        "new_nik": clean_nik,
                        "reason": clean_reason,
                    }

                hdrs = {
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": "application/json",
                    "Origin": OPS_BASE_URL,
                    "Referer": f"{OPS_BASE_URL}/",
                }
                async with httpx.AsyncClient(base_url=LENSACORE_BASE_URL, timeout=30.0, headers=hdrs) as lc:
                    r_act = await lc.post(f"/api/widgets/{LENSACORE_WIDGET_ID}/action", json=action_payload)
                    if r_act.status_code in (401, 403):
                        tok, _ = await self._get_lensacore_session(client, notify_otp_cb, force_refresh=True)
                        lc.headers["Authorization"] = f"Bearer {tok}"
                        r_act = await lc.post(f"/api/widgets/{LENSACORE_WIDGET_ID}/action", json=action_payload)

                    body_txt = (r_act.text or "").strip()
                    parsed_body: Any = body_txt
                    try:
                        parsed_body = r_act.json()
                    except Exception:
                        pass
                    ok_flag = r_act.status_code < 400 and (not isinstance(parsed_body, dict) or parsed_body.get("ok") is not False)
                    if not ok_flag and ops_kind == "asr" and r_act.status_code >= 500 and ext_id:
                        try:
                            r_chk = await lc.post(
                                f"/api/widgets/{LENSACORE_WIDGET_ID}/action",
                                json={"action": "dispatch_lookup_assurance", "inc": ext_id},
                            )
                            if r_chk.status_code == 200:
                                chk_lu = r_chk.json() or {}
                                if str(chk_lu.get("current_chief") or "").strip() == clean_nik:
                                    self._save_cookies_from_client(client)
                                    return {
                                        "ok": True,
                                        "status_code": 200,
                                        "response": "Berhasil di-assign (terverifikasi di Lensa Ops)",
                                    }
                        except Exception:
                            pass

                self._save_cookies_from_client(client)
                if not ok_flag:
                    err_msg = (
                        (parsed_body.get("error") or parsed_body.get("message"))
                        if isinstance(parsed_body, dict)
                        else body_txt[:200]
                    )
                    if "laravel.log" in str(err_msg).lower():
                        err_msg = "Server Lensa Ops gangguan saat menulis laravel.log. Coba cek status atau ulangi beberapa saat."
                    raise RuntimeError(f"Reassign Lensa Ops gagal (HTTP {r_act.status_code}): {err_msg}")
                msg_text = (
                    (parsed_body.get("message") or "Berhasil di-assign")
                    if isinstance(parsed_body, dict)
                    else (body_txt or "Berhasil di-assign")
                )
                return {
                    "ok": True,
                    "status_code": r_act.status_code,
                    "response": msg_text,
                }

            r_assign = await client.post(
                "/api/reassign-manual/reassign",
                json={"data": {k: v for k, v in order_data.items() if not str(k).startswith("_")}, "nik": clean_nik},
                headers=self._xsrf_headers(client),
            )
            if r_assign.status_code in (302, 401, 419):
                await self._perform_login_and_otp(client, notify_otp_cb)
                r_assign = await client.post(
                    "/api/reassign-manual/reassign",
                    json={"data": {k: v for k, v in order_data.items() if not str(k).startswith("_")}, "nik": clean_nik},
                    headers=self._xsrf_headers(client),
                )

            self._save_cookies_from_client(client)
            body_txt = (r_assign.text or "").strip()
            if r_assign.status_code >= 400:
                raise RuntimeError(f"Reassign gagal (HTTP {r_assign.status_code}): {body_txt[:200]}")

            parsed_body = body_txt
            try:
                parsed_body = r_assign.json()
            except Exception:
                pass
            return {
                "ok": True,
                "status_code": r_assign.status_code,
                "response": parsed_body,
            }

    async def keep_alive(
        self,
        on_disconnect_cb: Callable[[str], Awaitable[None]] | None = None,
    ) -> bool:
        """Ping ringan ke /reassign-manual setiap 10 menit agar sesi Google Authenticator tetap aktif."""
        lock = self._get_lock()
        if self.waiting_for_otp or lock.locked() or (not self.state_file.exists() and not os.getenv("OPS_TOTP_SECRET", "").strip()):
            return False
        was_active = self.session_active
        try:
            async with lock:
                client = self._get_client()
                if await self._is_session_authenticated(client):
                    self._save_cookies_from_client(client)
                    self.session_active = True
                    self._disconnect_notified = False
                    self.last_keepalive_at = self._now_wita().strftime("%H:%M WITA")
                    logger.info("[OPS] Keep-alive OK (/reassign-manual -> 200)")
                    return True
                if os.getenv("OPS_TOTP_SECRET", "").strip():
                    await self._perform_login_and_otp(client, None)
                    return True
                self.session_active = False
        except Exception as exc:
            logger.debug("[OPS] Keep-alive skipped: %s", exc)
            return False

        if was_active and not self.session_active and not self._disconnect_notified and on_disconnect_cb:
            self._disconnect_notified = True
            try:
                await on_disconnect_cb(
                    "⚠️ <b>Sesi Lensa Ops (ops.tacc.id) Terputus!</b>\n\n"
                    "Saat menjalankan <code>/assign</code> berikutnya, bot akan meminta kode OTP 6 digit Google Authenticator (<code>/otpops</code>)."
                )
            except Exception:
                pass
        return False

    async def start_keep_alive_loop(
        self,
        interval_seconds: int = 600,
        on_disconnect_cb: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        await asyncio.sleep(20)
        await self.keep_alive(on_disconnect_cb=on_disconnect_cb)
        while True:
            await asyncio.sleep(max(120, interval_seconds))
            await self.keep_alive(on_disconnect_cb=on_disconnect_cb)
