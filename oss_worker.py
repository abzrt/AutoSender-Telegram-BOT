"""Worker otomatisasi OSS Incident (https://oss-incident.telkom.co.id/) berbasis Playwright Chromium.

Digunakan khusus sebagai fallback pada menu '➕ Add WO (Lensa Ops)' untuk tiket Assurance (INC)
ketika INC belum ditemukan di ops.tacc.id / Lensa Core:
1. Login SSO (insera-sso.telkom.co.id) dengan OSS_USER, OSS_PASS & OTP Google Authenticator (OSS_TOTP_SECRET / /otposs).
2. Cari INC via #findIncidentGlobal -> buka detail incident.
3. Klik #takeOwnerShip (Take Ownership) bila belum dimiliki user OSS.
4. Klik tombol '+' pada Atribut Workorder (a.grid-action-add[onclick*="createWOHandler"]).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from ops_worker import generate_totp_code
from cred_store import load_service_credential, save_service_credential

logger = logging.getLogger("telegram-autosender.oss")

OSS_BASE_URL = "https://oss-incident.telkom.co.id"
OSS_SSO_LOGIN_URL = (
    f"{OSS_BASE_URL}/jw/web/json/plugin/org.joget.marketplace.JwtSsoDirectoryManager/service?login=1"
)
OSS_WELCOME_URL = f"{OSS_BASE_URL}/jw/web/userview/ticketIncidentService/ticketIncidentService/_/welcome"


class OssIncidentWorker:
    """Persistent Playwright worker untuk fallback Take Ownership + Create WO di OSS Incident."""

    def __init__(self, state_dir: Path) -> None:
        self.state_file = state_dir / "oss_storage_state.json"
        self._locks: dict[int, asyncio.Lock] = {}
        self._otp_future: asyncio.Future[str] | None = None
        self.waiting_for_otp: bool = False
        self._bridge_lock = threading.Lock()
        self._bridge_last_seen: float = 0.0
        self.bridge_enabled: bool = True
        self._bridge_queue: list[dict[str, str]] = []
        self._bridge_waiters: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Future[dict[str, Any]]]] = {}

    def set_bridge_enabled(self, enabled: bool) -> None:
        self.bridge_enabled = bool(enabled)

    def is_bridge_connected(self, max_age_sec: float = 20.0) -> bool:
        return (time.time() - self._bridge_last_seen) <= max_age_sec

    def is_bridge_online(self, max_age_sec: float = 20.0) -> bool:
        return self.bridge_enabled and self.is_bridge_connected(max_age_sec=max_age_sec)

    def poll_next_bridge_job(self) -> dict[str, str] | None:
        """Dipanggil oleh oss_bridge.py (PC lokal IP Indonesia) untuk mengambil antrean job OSS."""
        with self._bridge_lock:
            self._bridge_last_seen = time.time()
            if self._bridge_queue:
                return self._bridge_queue.pop(0)
            return None

    def submit_bridge_result(self, job_id: str, payload: dict[str, Any]) -> bool:
        """Terima hasil eksekusi dari oss_bridge.py dan bangunkan coroutine yang menunggu."""
        with self._bridge_lock:
            self._bridge_last_seen = time.time()
            waiter = self._bridge_waiters.pop(job_id, None)
        if waiter is None:
            return False
        loop, fut = waiter

        def _resolve() -> None:
            if not fut.done():
                fut.set_result(payload)

        loop.call_soon_threadsafe(_resolve)
        return True

    def _get_lock(self) -> asyncio.Lock:
        lid = id(asyncio.get_running_loop())
        lock = self._locks.get(lid)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[lid] = lock
        return lock

    def _credentials(self) -> tuple[str, str, str]:
        saved_u, saved_p = load_service_credential(self.state_file.parent, "oss")
        user = saved_u or os.getenv("OSS_USER", "").strip()
        pwd = saved_p or os.getenv("OSS_PASS", "").strip()
        totp_secret = os.getenv("OSS_TOTP_SECRET", "").strip()
        if not user or not pwd:
            raise RuntimeError("Kredensial OSS Incident belum diatur (set OSS_USER dan OSS_PASS).")
        return user, pwd, totp_secret

    def set_credentials(self, new_pass: str, new_user: str | None = None) -> tuple[str, str]:
        """Perbarui password (dan opsional NIK/user) OSS / NOSSA lalu reset sesi lama."""
        saved_u, _ = load_service_credential(self.state_file.parent, "oss")
        eff_user = (new_user or "").strip() or saved_u or os.getenv("OSS_USER", "").strip()
        user, pwd = save_service_credential(
            self.state_file.parent,
            "oss",
            user=eff_user,
            password=new_pass,
            env_user="OSS_USER",
            env_pass="OSS_PASS",
        )
        try:
            if self.state_file.exists():
                self.state_file.unlink()
        except Exception:
            pass
        return user, pwd

    def submit_otp(self, code: str) -> bool:
        """Terima kode OTP 6 digit Google Authenticator dari perintah /otposs Telegram."""
        clean = re.sub(r"\D+", "", code or "")
        if len(clean) < 6:
            return False
        if self._otp_future and not self._otp_future.done():
            self._otp_future.set_result(clean[:6])
            return True
        return False

    async def _dismiss_vex_if_any(self, page: Any) -> str:
        """Baca pesan dialog vex.dialog (jika ada) lalu tutup agar tidak menghalangi interaksi berikutnya."""
        try:
            msg_loc = page.locator(".vex-dialog-message").first
            if await msg_loc.count() and await msg_loc.is_visible():
                txt = (await msg_loc.inner_text() or "").strip()
                ok_btn = page.locator(".vex-dialog-button-primary, .vex-close").first
                if await ok_btn.count():
                    await ok_btn.click()
                    await page.wait_for_timeout(400)
                return txt
        except Exception:
            pass
        return ""

    async def _ensure_logged_in(
        self,
        page: Any,
        ctx: Any,
        notify_otp_cb: Callable[[str], Awaitable[None]] | None,
    ) -> str:
        """Pastikan sesi Playwright sudah login di oss-incident.telkom.co.id; return OSS username."""
        user, pwd, totp_secret = self._credentials()

        if self.state_file.exists():
            try:
                await page.goto(OSS_WELCOME_URL, wait_until="commit", timeout=60000)
                await page.wait_for_timeout(2500)
                if "oss-incident.telkom.co.id" in page.url and "/login" not in page.url and await page.locator("#findIncidentGlobal").count():
                    return user
            except Exception as exc:
                logger.warning("[OSS] Cek sesi awal OSS_WELCOME_URL gagal (%s), lanjut ke SSO login.", exc)

        await page.goto(OSS_SSO_LOGIN_URL, wait_until="commit", timeout=60000)
        await page.wait_for_timeout(2500)
        try:
            await page.wait_for_selector("#fake-username, #findIncidentGlobal", timeout=25000)
        except Exception:
            pass

        if "oss-incident.telkom.co.id" in page.url and "/login" not in page.url and await page.locator("#findIncidentGlobal").count():
            await ctx.storage_state(path=str(self.state_file))
            return user

        if await page.locator("#fake-username").count():
            await page.fill("#fake-username", user)
            await page.locator("#fake-username").dispatch_event("change")
            await page.fill("#fake-password", pwd)
            await page.locator("#fake-password").dispatch_event("change")
            if await page.locator("#acceptTerms").count():
                await page.check("#acceptTerms")
            await page.click("#fake-login")
            await page.wait_for_selector("#jqueryDialogFrame", timeout=20000)
            await page.wait_for_timeout(1200)

        otp_frame = page.frame(name="jqueryDialogFrame")
        if otp_frame is not None:
            otp_code = generate_totp_code(totp_secret) if totp_secret else ""
            if not otp_code:
                loop = asyncio.get_running_loop()
                self._otp_future = loop.create_future()
                self.waiting_for_otp = True
                try:
                    if notify_otp_cb:
                        await notify_otp_cb(
                            "🔐 <b>OSS Incident (insera-sso.telkom.co.id) Membutuhkan Kode OTP!</b>\n\n"
                            "Buka <b>Google Authenticator → insera-sso.telkom.co.id</b>, lalu kirim:\n"
                            "<code>/otposs 123456</code>\n\n"
                            "<i>(Batas waktu 3 menit.)</i>"
                        )
                    otp_code = await asyncio.wait_for(self._otp_future, timeout=180)
                finally:
                    self.waiting_for_otp = False
                    self._otp_future = None

            pin_inp = otp_frame.locator("#pin, input[name='pin'], input[type='text']").first
            await pin_inp.fill(otp_code)
            sub_btn = otp_frame.locator("input[type='submit'], button[type='submit']").first
            await sub_btn.click()
            await page.wait_for_url("**/oss-incident.telkom.co.id/**", timeout=30000)
            await page.wait_for_timeout(2000)

        if "oss-incident.telkom.co.id" not in page.url or "/login" in page.url:
            raise RuntimeError("Login SSO / OTP OSS Incident gagal. Periksa OSS_USER, OSS_PASS, atau OSS_TOTP_SECRET.")

        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        await ctx.storage_state(path=str(self.state_file))
        logger.info("[OSS] Login OSS Incident berhasil (user=%s).", user)
        return user

    async def create_wo_for_incident(
        self,
        inc_number: str,
        notify_otp_cb: Callable[[str], Awaitable[None]] | None = None,
        status_cb: Callable[[str], Awaitable[None]] | None = None,
        *,
        use_bridge: bool = True,
    ) -> dict[str, Any]:
        """Buka INC di OSS Incident -> Take Ownership -> klik '+' Atribut Workorder."""
        clean_inc = (inc_number or "").strip().upper()
        if not clean_inc.startswith("INC"):
            raise ValueError("Nomor tiket harus berawalan INC.")

        if use_bridge and not self.bridge_enabled:
            raise RuntimeError("OSS Bridge sedang dinonaktifkan (OFF). Aktifkan melalui tombol Start OSS Bridge di bot.")

        if use_bridge and self.is_bridge_online():
            job_id = uuid.uuid4().hex[:12]
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[dict[str, Any]] = loop.create_future()
            with self._bridge_lock:
                self._bridge_waiters[job_id] = (loop, fut)
                self._bridge_queue.append({"job_id": job_id, "inc": clean_inc})
            if status_cb:
                await status_cb(
                    f"🖥️ Mengirim tugas OSS Incident <code>{clean_inc}</code> ke Bridge PC Lokal (IP Indonesia)..."
                )
            try:
                res = await asyncio.wait_for(fut, timeout=120)
            except asyncio.TimeoutError as exc:
                with self._bridge_lock:
                    self._bridge_waiters.pop(job_id, None)
                    self._bridge_queue = [j for j in self._bridge_queue if j.get("job_id") != job_id]
                raise RuntimeError("Timeout menunggu respons dari Bridge OSS Lokal (120 detik).") from exc
            if not res.get("ok"):
                raise RuntimeError(str(res.get("error") or "Eksekusi OSS di Bridge PC Lokal gagal."))
            return res

        if use_bridge and os.getenv("OSS_REQUIRE_BRIDGE", "").strip() == "1":
            raise RuntimeError(
                "Bridge OSS Lokal (PC Indonesia) belum aktif. Jalankan start_oss_bridge.bat di PC Anda lalu coba lagi."
            )

        from playwright.async_api import async_playwright

        async with self._get_lock():
            launch_kwargs: dict[str, Any] = {
                "headless": True,
                "args": ["--no-sandbox", "--disable-dev-shm-usage"],
            }
            custom_exe = os.getenv("OSS_CHROME_PATH", "").strip()
            if custom_exe and Path(custom_exe).exists():
                launch_kwargs["executable_path"] = custom_exe

            async with async_playwright() as pw:
                browser = await pw.chromium.launch(**launch_kwargs)
                try:
                    ctx_kwargs: dict[str, Any] = {
                        "viewport": {"width": 1366, "height": 900},
                        "ignore_https_errors": True,
                    }
                    proxy_url = os.getenv("OSS_PROXY_URL", "").strip()
                    if proxy_url:
                        ctx_kwargs["proxy"] = {"server": proxy_url}
                    if self.state_file.exists():
                        ctx_kwargs["storage_state"] = str(self.state_file)
                    ctx = await browser.new_context(**ctx_kwargs)
                    page = await ctx.new_page()

                    if status_cb:
                        await status_cb(f"🔐 Login ke OSS Incident untuk <code>{clean_inc}</code>...")
                    oss_user = await self._ensure_logged_in(page, ctx, notify_otp_cb)

                    if status_cb:
                        await status_cb(f"🔎 Mencari <code>{clean_inc}</code> di Find Incident OSS...")
                    find_inp = page.locator("#findIncidentGlobal")
                    if not await find_inp.is_visible():
                        await page.goto(OSS_WELCOME_URL, wait_until="domcontentloaded", timeout=30000)
                        await page.wait_for_timeout(2000)
                    if await find_inp.is_visible():
                        await find_inp.fill(clean_inc)
                        await find_inp.press("Enter")
                    else:
                        await page.evaluate(
                            """(inc) => {
                                const el = document.getElementById('findIncidentGlobal');
                                if (!el) return;
                                el.style.display = 'block';
                                el.value = inc;
                                el.dispatchEvent(new Event('input', { bubbles: true }));
                                el.dispatchEvent(new Event('change', { bubbles: true }));
                                if (window.jQuery) {
                                    const e = window.jQuery.Event('keypress', { which: 13, keyCode: 13 });
                                    window.jQuery(el).trigger(e);
                                    const e2 = window.jQuery.Event('keyup', { which: 13, keyCode: 13 });
                                    window.jQuery(el).trigger(e2);
                                }
                            }""",
                            clean_inc,
                        )
                    await page.wait_for_timeout(4000)

                    if "viewFindIncedent" not in page.url and "id=" not in page.url:
                        inc_link = page.locator(f"a:has-text('{clean_inc}')").first
                        if await inc_link.count():
                            await inc_link.click()
                            await page.wait_for_timeout(4000)

                    if "viewFindIncedent" not in page.url and "id=" not in page.url:
                        alert_txt = await self._dismiss_vex_if_any(page)
                        raise RuntimeError(alert_txt or f"Tiket {clean_inc} tidak ditemukan di OSS Incident.")

                    # Step 2: Take Ownership jika belum dimiliki user ini
                    owner_inp = page.locator("#child_id_1_ticketUserInformationAfterRunCrud_owner")
                    current_owner = (await owner_inp.input_value() if await owner_inp.count() else "").strip()
                    took_ownership = False
                    if current_owner.upper() != oss_user.upper():
                        take_btn = page.locator("button#takeOwnerShip").first
                        if not await take_btn.count():
                            raise RuntimeError(
                                f"Tombol Take Ownership tidak tersedia untuk {clean_inc} (kemungkinan tiket sudah CLOSED atau di luar owner group)."
                            )
                        if status_cb:
                            await status_cb(f"🙋 Menjalankan <b>Take Ownership</b> untuk <code>{clean_inc}</code>...")
                        await take_btn.click()
                        await page.wait_for_timeout(3500)
                        alert_take = await self._dismiss_vex_if_any(page)
                        current_owner = (await owner_inp.input_value() if await owner_inp.count() else "").strip()
                        if not current_owner and alert_take:
                            raise RuntimeError(f"Take Ownership gagal: {alert_take}")
                        took_ownership = True

                    # Step 3: Klik tombol '+' pada Atribut Workorder (createWOHandler)
                    add_wo_btn = page.locator('a.grid-action-add[onclick*="createWOHandler"]').first
                    if not await add_wo_btn.count():
                        raise RuntimeError(f"Tombol '+' Atribut Workorder tidak ditemukan untuk {clean_inc}.")

                    if status_cb:
                        await status_cb(f"➕ Menekan tombol <b>+</b> Atribut Workorder untuk <code>{clean_inc}</code>...")
                    await add_wo_btn.scroll_into_view_if_needed()
                    await add_wo_btn.click()
                    await page.wait_for_timeout(5000)

                    wo_alert = await self._dismiss_vex_if_any(page)
                    await ctx.storage_state(path=str(self.state_file))

                    already_active = "active status" in wo_alert.lower()
                    if wo_alert and not already_active:
                        raise RuntimeError(f"Create WO OSS gagal: {wo_alert}")

                    return {
                        "ok": True,
                        "inc": clean_inc,
                        "took_ownership": took_ownership,
                        "already_active_wo": already_active,
                        "message": wo_alert or "Workorder berhasil ditambahkan di OSS Incident.",
                    }
                finally:
                    await browser.close()
