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

logger = logging.getLogger("telegram-autosender.ops")

OPS_BASE_URL = "https://ops.tacc.id"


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
        "Incident",
        "Ticket ID",
        "SC Order No",
        "Work Zone",
        "STO",
        "Service Number",
        "No Internet",
        "Customer Name",
        "Contact Number",
        "Address",
        "Service Address",
        "Status",
        "Status Date",
        "Assigned",
        "Technician",
        "Teknisi",
        "Labor",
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
            if k in shown or v in (None, "") or isinstance(v, (dict, list)):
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
        user = os.getenv("OPS_USER", "").strip()
        pwd = os.getenv("OPS_PASS", "").strip()
        login_type = os.getenv("OPS_LOGIN_TYPE", "sso").strip().lower() or "sso"
        totp_secret = os.getenv("OPS_TOTP_SECRET", "").strip()
        if not user or not pwd:
            raise RuntimeError(
                "Kredensial Lensa Ops belum diatur. Set environment variable OPS_USER dan OPS_PASS."
            )
        return user, pwd, login_type, totp_secret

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

    async def search_order(
        self,
        query: str,
        notify_otp_cb: Callable[[str], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Cari WO Provisioning / INC Assurance di ops.tacc.id dan ambil daftar teknisi sesuai STO."""
        clean_q = (query or "").strip().upper()
        if not clean_q:
            raise ValueError("Nomor WO / INC tidak boleh kosong.")

        async with self._get_lock():
            client = self._get_client()
            await self._ensure_authenticated(client, notify_otp_cb)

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

    async def assign_order(
        self,
        order_data: dict[str, Any],
        tech_nik: str,
        notify_otp_cb: Callable[[str], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Eksekusi Assign / Reassign ke teknisi pilihan di /api/reassign-manual/reassign."""
        clean_nik = (tech_nik or "").strip()
        if not order_data or not clean_nik:
            raise ValueError("Data order dan NIK teknisi wajib diisi.")

        async with self._get_lock():
            client = self._get_client()
            await self._ensure_authenticated(client, notify_otp_cb)

            r_assign = await client.post(
                "/api/reassign-manual/reassign",
                json={"data": order_data, "nik": clean_nik},
                headers=self._xsrf_headers(client),
            )
            if r_assign.status_code in (302, 401, 419):
                await self._perform_login_and_otp(client, notify_otp_cb)
                r_assign = await client.post(
                    "/api/reassign-manual/reassign",
                    json={"data": order_data, "nik": clean_nik},
                    headers=self._xsrf_headers(client),
                )

            self._save_cookies_from_client(client)
            body_txt = (r_assign.text or "").strip()
            if r_assign.status_code >= 400:
                raise RuntimeError(f"Reassign gagal (HTTP {r_assign.status_code}): {body_txt[:200]}")

            parsed_body: Any = body_txt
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
