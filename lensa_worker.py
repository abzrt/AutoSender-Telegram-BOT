"""Worker integrasi Lensa-Chat (IboosterDiagnosticBot) untuk Ukur & Restart ONT.

Alur API Lensa-Chat:
1. Login: POST https://lensa.tacc.id/api/login -> JWT token
2. User token: GET https://api.tacc.id:34434/api/getUsr/<NIK> -> user_token
3. Chat API: https://api.tacc.id:34434/api/usr<user_token>/(getChat|getMessages|sendMessage)
4. Alur IboosterDiagnosticBot:
   - Kirim `/ukur` -> tunggu balasan prompt input nomor internet
   - Kirim `<no_internet>` -> tunggu hasil pengukuran I-Booster
   - (Jika mode restart) Kirim `/reboot` -> tunggu status `Action Reboot : Berhasil`
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
from typing import Any

import httpx

logger = logging.getLogger("telegram-autosender.lensa")

LENSA_AUTH_BASE = "https://lensa.tacc.id/api"
LENSA_CHAT_BASE = "https://api.tacc.id:34434/api"
DEFAULT_APP_VERSION = "1.41.12"
DEFAULT_BOT_USERNAME = "IboosterDiagnosticBot"


def normalize_internet_number(raw: str) -> str:
    """Bersihkan dan validasi nomor internet/telepon (minimal 6 digit angka)."""
    clean = re.sub(r"\D+", "", (raw or "").strip())
    if len(clean) < 6 or len(clean) > 20:
        raise ValueError(
            "Nomor internet tidak valid. Masukkan angka nomor internet (contoh: 162511006691)."
        )
    return clean


def is_ibooster_device_found(ukur_text: str) -> bool:
    """Cek apakah hasil /ukur IboosterDiagnosticBot menemukan perangkat ONT."""
    low = (ukur_text or "").lower()
    if not low.strip():
        return False
    not_found_markers = (
        "tidak menemukan",
        "tidak ditemukan",
        "not found",
        "maaf,",
        "gagal",
        "format salah",
        "tidak valid",
    )
    if any(m in low for m in not_found_markers):
        return False
    return True


def is_reboot_success(reboot_text: str) -> bool:
    """Cek apakah balasan /reboot menandakan reboot berhasil."""
    low = (reboot_text or "").lower()
    return ("berhasil" in low or "success" in low or "sukses" in low) and "gagal" not in low


def format_ont_report_html(result: dict[str, Any], *, include_reboot: bool = False) -> str:
    """Format hasil ukur / restart ONT menjadi pesan Telegram HTML yang rapi."""
    no_inet = html.escape(str(result.get("no_internet") or "-"))
    ukur_txt = str(result.get("ukur_text") or "-").strip()
    reboot_txt = str(result.get("reboot_text") or "").strip()

    if len(ukur_txt) > 3200:
        ukur_txt = ukur_txt[:3200] + "\n... (terpotong)"

    if include_reboot:
        ok = bool(result.get("ok"))
        header_icon = "✅" if ok else "⚠️"
        header_title = "Restart ONT Selesai" if ok else "Restart ONT Gagal / Dibatalkan"
        lines = [
            f"{header_icon} <b>{header_title}</b>",
            f"🌐 No. Internet: <code>{no_inet}</code>",
        ]
        if reboot_txt:
            lines.append(f"🔄 Status Reboot: <b>{html.escape(reboot_txt)}</b>")
        lines.append(f"\n<b>📶 Hasil Ukur I-Booster:</b>\n<pre>{html.escape(ukur_txt)}</pre>")
        return "\n".join(lines)

    found = bool(result.get("found"))
    header_icon = "📶" if found else "⚠️"
    return (
        f"{header_icon} <b>Hasil Ukur ONT (I-Booster)</b>\n"
        f"🌐 No. Internet: <code>{no_inet}</code>\n\n"
        f"<pre>{html.escape(ukur_txt)}</pre>"
    )


class LensaOntWorker:
    """Client async untuk Lensa-Chat IboosterDiagnosticBot."""

    def __init__(self) -> None:
        self._user_token: str = ""
        self._chat_id: int | None = None
        self._locks: dict[int, asyncio.Lock] = {}

    def _get_lock(self) -> asyncio.Lock:
        lid = id(asyncio.get_running_loop())
        lock = self._locks.get(lid)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[lid] = lock
        return lock

    def _credentials(self) -> tuple[str, str, str, str]:
        user = os.getenv("LENSA_USER", "").strip()
        pwd = os.getenv("LENSA_PASS", "").strip()
        ver = os.getenv("LENSA_APP_VERSION", DEFAULT_APP_VERSION).strip() or DEFAULT_APP_VERSION
        bot_uname = os.getenv("LENSA_BOT_USERNAME", DEFAULT_BOT_USERNAME).strip() or DEFAULT_BOT_USERNAME
        if not user or not pwd:
            raise RuntimeError(
                "Kredensial Lensa-Chat belum diatur. Set environment variable LENSA_USER dan LENSA_PASS."
            )
        return user, pwd, ver, bot_uname

    async def _login_and_resolve(self, client: httpx.AsyncClient) -> tuple[str, int, str]:
        user, pwd, ver, bot_uname = self._credentials()

        login_resp = await client.post(
            f"{LENSA_AUTH_BASE}/login",
            json={"nik": user, "pass": pwd, "ver": ver},
        )
        login_resp.raise_for_status()
        login_data = login_resp.json()
        if not login_data.get("success") or not login_data.get("token"):
            msg = str(login_data.get("message") or "Login Lensa-Chat gagal.")
            raise RuntimeError(f"Login Lensa-Chat gagal: {msg}")
        jwt_token = str(login_data["token"]).strip()

        usr_resp = await client.get(
            f"{LENSA_CHAT_BASE}/getUsr/{user}",
            headers={"Authorization": f"Bearer {jwt_token}"},
        )
        usr_resp.raise_for_status()
        usr_data = usr_resp.json()
        usr_list = usr_data.get("result") or []
        if not usr_data.get("ok") or not usr_list or not usr_list[0].get("token"):
            raise RuntimeError("Gagal mengambil user_token Lensa-Chat dari /getUsr.")
        user_token = str(usr_list[0]["token"]).strip()

        chat_id = await self._find_bot_chat_id(client, user_token, bot_uname)
        self._user_token = user_token
        self._chat_id = chat_id
        logger.info("[LENSA] Login berhasil untuk NIK %s (bot chat_id=%s).", user, chat_id)
        return user_token, chat_id, user

    async def _find_bot_chat_id(
        self,
        client: httpx.AsyncClient,
        user_token: str,
        bot_uname: str,
    ) -> int:
        base = f"{LENSA_CHAT_BASE}/usr{user_token}"
        target_low = bot_uname.lower()

        chat_resp = await client.get(f"{base}/getChat")
        chat_resp.raise_for_status()
        chat_data = chat_resp.json()
        if chat_data.get("ok"):
            for item in chat_data.get("result") or []:
                uname = str(item.get("username") or "").lower()
                title = str(item.get("title") or item.get("first_name") or "").lower()
                if uname == target_low or target_low in uname or "ibooster" in title:
                    cid = item.get("chat_id") or item.get("id")
                    if cid is not None:
                        return int(cid)

        # Fallback jika belum ada riwayat chat dengan bot
        search_resp = await client.get(f"{base}/getuser", params={"name": bot_uname})
        search_resp.raise_for_status()
        search_data = search_resp.json()
        if search_data.get("ok"):
            for item in search_data.get("result") or []:
                uname = str(item.get("username") or "").lower()
                if uname == target_low:
                    cid = item.get("id") or item.get("chat_id")
                    if cid is not None:
                        return int(cid)
            res = search_data.get("result") or []
            if res and res[0].get("id") is not None:
                return int(res[0]["id"])

        raise RuntimeError(f"Room bot '{bot_uname}' tidak ditemukan di akun Lensa-Chat.")

    async def _ensure_session(self, client: httpx.AsyncClient, force_refresh: bool = False) -> tuple[str, int, str]:
        user, _pwd, _ver, _bot = self._credentials()
        if not force_refresh and self._user_token and self._chat_id is not None:
            return self._user_token, self._chat_id, user
        return await self._login_and_resolve(client)

    async def _send_and_wait_reply(
        self,
        client: httpx.AsyncClient,
        user_token: str,
        chat_id: int,
        nik: str,
        text: str,
        *,
        timeout_seconds: float = 40.0,
        poll_interval: float = 1.2,
    ) -> str:
        base = f"{LENSA_CHAT_BASE}/usr{user_token}"
        send_resp = await client.post(
            f"{base}/sendMessage",
            json={"chat_id": chat_id, "text": text},
        )
        send_resp.raise_for_status()
        send_data = send_resp.json()
        if not send_data.get("ok"):
            desc = str(send_data.get("description") or "sendMessage gagal")
            raise RuntimeError(desc)

        sent_id = int((send_data.get("result") or {}).get("message_id") or 0)
        deadline = asyncio.get_running_loop().time() + timeout_seconds

        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(poll_interval)
            msg_resp = await client.get(f"{base}/getMessages", params={"chat_id": chat_id})
            if msg_resp.status_code != 200:
                continue
            msg_data = msg_resp.json()
            if not msg_data.get("ok"):
                continue
            messages = msg_data.get("result") or []
            # Pesan terbaru ada di depan; cari balasan dari bot dengan id > sent_id
            bot_replies = [
                m
                for m in messages
                if int(m.get("id") or 0) > sent_id
                and str(m.get("sender_chat_id") or "") != str(nik)
                and str(m.get("text") or "").strip()
            ]
            if bot_replies:
                # Ambil balasan paling baru untuk perintah ini
                bot_replies.sort(key=lambda m: int(m.get("id") or 0))
                return str(bot_replies[-1].get("text") or "").strip()

        raise TimeoutError(
            f"IboosterDiagnosticBot tidak membalas perintah '{text}' dalam {int(timeout_seconds)} detik."
        )

    async def _run_ibooster_sequence(self, no_internet: str, *, do_reboot: bool) -> dict[str, Any]:
        clean_no = normalize_internet_number(no_internet)
        async with self._get_lock():
            async with httpx.AsyncClient(timeout=25.0) as client:
                for attempt in range(2):
                    try:
                        user_token, chat_id, nik = await self._ensure_session(client, force_refresh=(attempt > 0))
                        # Langkah 1: kirim /ukur
                        await self._send_and_wait_reply(
                            client,
                            user_token,
                            chat_id,
                            nik,
                            "/ukur",
                            timeout_seconds=20.0,
                            poll_interval=1.0,
                        )
                        # Langkah 2: kirim nomor internet
                        ukur_reply = await self._send_and_wait_reply(
                            client,
                            user_token,
                            chat_id,
                            nik,
                            clean_no,
                            timeout_seconds=45.0,
                            poll_interval=1.5,
                        )
                        found = is_ibooster_device_found(ukur_reply)
                        if not do_reboot:
                            return {
                                "ok": found,
                                "no_internet": clean_no,
                                "ukur_text": ukur_reply,
                                "reboot_text": "",
                                "found": found,
                            }
                        if not found:
                            return {
                                "ok": False,
                                "no_internet": clean_no,
                                "ukur_text": ukur_reply,
                                "reboot_text": "Dibatalkan: perangkat tidak ditemukan di I-Booster.",
                                "found": False,
                            }
                        # Langkah 3: kirim /reboot
                        reboot_reply = await self._send_and_wait_reply(
                            client,
                            user_token,
                            chat_id,
                            nik,
                            "/reboot",
                            timeout_seconds=35.0,
                            poll_interval=1.2,
                        )
                        return {
                            "ok": is_reboot_success(reboot_reply),
                            "no_internet": clean_no,
                            "ukur_text": ukur_reply,
                            "reboot_text": reboot_reply,
                            "found": True,
                        }
                    except (httpx.HTTPError, RuntimeError) as exc:
                        if attempt == 0 and self._user_token:
                            logger.warning("[LENSA] Percobaan pertama gagal (%s), refresh sesi...", exc)
                            self._user_token = ""
                            self._chat_id = None
                            continue
                        raise
        raise RuntimeError("Gagal menghubungi Lensa-Chat.")

    async def ukur_ont(self, no_internet: str) -> dict[str, Any]:
        """Ukur ONT lewat IboosterDiagnosticBot (/ukur -> <no_internet>)."""
        return await self._run_ibooster_sequence(no_internet, do_reboot=False)

    async def reboot_ont(self, no_internet: str) -> dict[str, Any]:
        """Restart ONT lewat IboosterDiagnosticBot (/ukur -> <no_internet> -> /reboot)."""
        return await self._run_ibooster_sequence(no_internet, do_reboot=True)
