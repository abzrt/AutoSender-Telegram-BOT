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
import hashlib
import html
import json
import logging
import os
import re
from pathlib import Path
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
    """Format hasil ukur / restart ONT menjadi pesan Telegram HTML yang ringkas dan rapi."""
    no_inet = html.escape(str(result.get("no_internet") or "-"))
    raw_ukur = str(result.get("ukur_text") or "-").strip()
    reboot_txt = str(result.get("reboot_text") or "").strip()

    # Rapikan teks ukur: buang kalimat pembuka & baris kosong berlebih agar tampilan lebih ringkas
    compact_lines = [
        ln.strip()
        for ln in raw_ukur.splitlines()
        if ln.strip() and not ln.strip().lower().startswith("berikut hasil pengukuran i-booster")
    ]
    ukur_txt = "\n".join(compact_lines) or raw_ukur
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
        if not ok and ukur_txt and ukur_txt != "-":
            lines.append(f"\n<i>{html.escape(ukur_txt[:300])}</i>")
        return "\n".join(lines)

    found = bool(result.get("found"))
    header_icon = "📶" if found else "⚠️"
    return (
        f"{header_icon} <b>Hasil Ukur ONT (I-Booster)</b>\n"
        f"🌐 No. Internet: <code>{no_inet}</code>\n"
        f"<blockquote expandable>{html.escape(ukur_txt)}</blockquote>"
    )


class LensaOntWorker:
    """Client async untuk Lensa-Chat IboosterDiagnosticBot."""

    def __init__(self, state_dir: Path | None = None) -> None:
        self._state_dir: Path | None = state_dir
        self._user_token: str = ""
        self._chat_id: int | None = None
        self._locks: dict[int, asyncio.Lock] = {}
        self._clients: dict[int, httpx.AsyncClient] = {}
        self._last_measured_no: str = ""
        self._last_measured_at: float = 0.0
        self._last_measured_text: str = ""
        self._blocked_cred_hash: str = ""
        self._blocked_error: str = ""
        self._load_blocked_state()

    def _get_lock(self) -> asyncio.Lock:
        lid = id(asyncio.get_running_loop())
        lock = self._locks.get(lid)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[lid] = lock
        return lock

    def _get_client(self) -> httpx.AsyncClient:
        """Gunakan persistent httpx.AsyncClient (HTTP keep-alive) per event loop agar tidak ulang TLS handshake."""
        lid = id(asyncio.get_running_loop())
        client = self._clients.get(lid)
        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                timeout=25.0,
                limits=httpx.Limits(max_keepalive_connections=4, max_connections=8),
            )
            self._clients[lid] = client
        return client

    async def warmup(self) -> bool:
        """Pre-login & cache sesi Lensa-Chat saat startup agar permintaan pertama langsung cepat."""
        try:
            async with self._get_lock():
                client = self._get_client()
                await self._ensure_session(client)
            return True
        except Exception as exc:
            logger.debug("[LENSA] Warmup skipped: %s", exc)
            return False

    def _cred_file(self) -> Path | None:
        return (self._state_dir / "lensa_credentials.json") if self._state_dir is not None else None

    @staticmethod
    def _cred_fingerprint(user: str, pwd: str) -> str:
        return hashlib.sha256(f"{user}:{pwd}".encode("utf-8")).hexdigest()[:24]

    def _load_blocked_state(self) -> None:
        cf = self._cred_file()
        if cf is None or not cf.exists():
            return
        try:
            saved = json.loads(cf.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                self._blocked_cred_hash = str(saved.get("blocked_hash") or "").strip()
                self._blocked_error = str(saved.get("blocked_error") or "").strip()
        except Exception:
            pass

    def _persist_cred_json(self, updates: dict[str, Any]) -> None:
        cf = self._cred_file()
        if cf is None:
            return
        try:
            data: dict[str, Any] = {}
            if cf.exists():
                loaded = json.loads(cf.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            data.update(updates)
            cf.parent.mkdir(parents=True, exist_ok=True)
            cf.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _record_auth_failure(self, cred_hash: str, err_msg: str) -> None:
        self._blocked_cred_hash = cred_hash
        self._blocked_error = err_msg
        self._persist_cred_json({"blocked_hash": cred_hash, "blocked_error": err_msg})

    def _clear_auth_failure(self) -> None:
        if self._blocked_cred_hash or self._blocked_error:
            self._blocked_cred_hash = ""
            self._blocked_error = ""
            self._persist_cred_json({"blocked_hash": "", "blocked_error": ""})

    def set_credentials(self, password: str, username: str | None = None) -> tuple[str, str]:
        """Simpan password (dan opsional username/NIK) baru Lensa-Chat secara persisten & reset sesi aktif."""
        clean_pass = (password or "").strip()
        if not clean_pass:
            raise ValueError("Password baru tidak boleh kosong.")
        cur_user = (username or "").strip()
        if not cur_user:
            cf = self._cred_file()
            if cf is not None and cf.exists():
                try:
                    saved = json.loads(cf.read_text(encoding="utf-8"))
                    if isinstance(saved, dict):
                        cur_user = str(saved.get("user") or "").strip()
                except Exception:
                    pass
        if not cur_user:
            cur_user = os.getenv("LENSA_USER", "").strip()
        if not cur_user:
            raise ValueError("NIK/Username Lensa-Chat belum diatur. Gunakan format NIK|PASSWORD_BARU.")

        os.environ["LENSA_USER"] = cur_user
        os.environ["LENSA_PASS"] = clean_pass
        new_hash = self._cred_fingerprint(cur_user, clean_pass)
        updates: dict[str, Any] = {"user": cur_user, "pass": clean_pass}
        if new_hash != self._blocked_cred_hash:
            self._blocked_cred_hash = ""
            self._blocked_error = ""
            updates["blocked_hash"] = ""
            updates["blocked_error"] = ""
        self._persist_cred_json(updates)
        self._user_token = ""
        self._chat_id = None
        return cur_user, clean_pass

    async def verify_login(self) -> str:
        """Uji login Lensa-Chat 1x secara manual dengan kredensial aktif saat ini dan kembalikan NIK jika sukses."""
        async with self._get_lock():
            client = self._get_client()
            self._user_token = ""
            self._chat_id = None
            _, _, user = await self._login_and_resolve(client, allow_blocked_retry=True)
            return user

    def _credentials(self) -> tuple[str, str, str, str]:
        user = os.getenv("LENSA_USER", "").strip()
        pwd = os.getenv("LENSA_PASS", "").strip()
        cf = self._cred_file()
        if cf is not None and cf.exists():
            try:
                saved = json.loads(cf.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    if str(saved.get("user") or "").strip():
                        user = str(saved["user"]).strip()
                    if str(saved.get("pass") or "").strip():
                        pwd = str(saved["pass"]).strip()
            except Exception:
                pass
        ver = os.getenv("LENSA_APP_VERSION", DEFAULT_APP_VERSION).strip() or DEFAULT_APP_VERSION
        bot_uname = os.getenv("LENSA_BOT_USERNAME", DEFAULT_BOT_USERNAME).strip() or DEFAULT_BOT_USERNAME
        if not user or not pwd:
            raise RuntimeError(
                "Kredensial Lensa-Chat belum diatur. Set environment variable LENSA_USER dan LENSA_PASS."
            )
        return user, pwd, ver, bot_uname

    async def _login_and_resolve(
        self,
        client: httpx.AsyncClient,
        *,
        allow_blocked_retry: bool = False,
    ) -> tuple[str, int, str]:
        user, pwd, ver, bot_uname = self._credentials()
        cred_hash = self._cred_fingerprint(user, pwd)
        if not allow_blocked_retry and self._blocked_cred_hash and self._blocked_cred_hash == cred_hash:
            cached_err = self._blocked_error or "Login Lensa-Chat gagal (ditahan agar akun tidak terkunci)."
            raise RuntimeError(f"{cached_err} (Auto-login ditahan agar akun tidak terkunci — silakan ganti password.)")

        login_resp = await client.post(
            f"{LENSA_AUTH_BASE}/login",
            json={"nik": user, "pass": pwd, "ver": ver},
        )
        login_resp.raise_for_status()
        login_data = login_resp.json()
        if not login_data.get("success") or not login_data.get("token"):
            msg = str(login_data.get("message") or "Login Lensa-Chat gagal.")
            err_text = f"Login Lensa-Chat gagal: {msg}"
            self._record_auth_failure(cred_hash, err_text)
            raise RuntimeError(err_text)
        self._clear_auth_failure()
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
        initial_delay: float = 0.25,
        poll_interval: float = 0.4,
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
        first_poll = True

        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(initial_delay if first_poll else poll_interval)
            first_poll = False

            # Poll ringan via /getChat (~5 KB vs /getMessages ~195 KB -> 36x lebih hemat & jauh lebih cepat)
            chat_resp = await client.get(f"{base}/getChat")
            if chat_resp.status_code == 200:
                chat_data = chat_resp.json()
                if chat_data.get("ok"):
                    matched_chat = next(
                        (x for x in (chat_data.get("result") or []) if int(x.get("chat_id") or 0) == chat_id),
                        None,
                    )
                    last_m = (matched_chat or {}).get("message") or {}
                    last_id = int(last_m.get("id") or 0)
                    last_sender = str(last_m.get("sender_chat_id") or "")
                    last_txt = str(last_m.get("text") or "").strip()
                    if last_id > sent_id and last_sender != str(nik) and last_txt:
                        return last_txt
                    if matched_chat is not None:
                        continue

            # Fallback ke /getMessages hanya jika /getChat tidak mengembalikan chat terkait
            msg_resp = await client.get(f"{base}/getMessages", params={"chat_id": chat_id})
            if msg_resp.status_code != 200:
                continue
            msg_data = msg_resp.json()
            if not msg_data.get("ok"):
                continue
            messages = msg_data.get("result") or []
            bot_replies = [
                m
                for m in messages
                if int(m.get("id") or 0) > sent_id
                and str(m.get("sender_chat_id") or "") != str(nik)
                and str(m.get("text") or "").strip()
            ]
            if bot_replies:
                bot_replies.sort(key=lambda m: int(m.get("id") or 0))
                return str(bot_replies[-1].get("text") or "").strip()

        raise TimeoutError(
            f"IboosterDiagnosticBot tidak membalas perintah '{text}' dalam {int(timeout_seconds)} detik."
        )

    async def _run_ibooster_sequence(
        self,
        no_internet: str,
        *,
        do_reboot: bool,
        allow_fast_reboot: bool = False,
    ) -> dict[str, Any]:
        clean_no = normalize_internet_number(no_internet)
        async with self._get_lock():
            client = self._get_client()
            for attempt in range(2):
                try:
                    user_token, chat_id, nik = await self._ensure_session(client, force_refresh=(attempt > 0))
                    now_mono = asyncio.get_running_loop().time()

                    # Fast-path: jika baru saja /ukur ONT yang sama (<90 detik), langsung kirim /reboot tanpa ukur ulang!
                    if (
                        do_reboot
                        and allow_fast_reboot
                        and self._last_measured_no == clean_no
                        and self._last_measured_text
                        and (now_mono - self._last_measured_at) < 90.0
                    ):
                        fast_reply = await self._send_and_wait_reply(
                            client,
                            user_token,
                            chat_id,
                            nik,
                            "/reboot",
                            timeout_seconds=35.0,
                            initial_delay=0.3,
                            poll_interval=0.45,
                        )
                        if "/ukur" not in fast_reply.lower():
                            self._last_measured_no = ""
                            return {
                                "ok": is_reboot_success(fast_reply),
                                "no_internet": clean_no,
                                "ukur_text": self._last_measured_text,
                                "reboot_text": fast_reply,
                                "found": True,
                            }

                    # Langkah 1: kirim /ukur
                    await self._send_and_wait_reply(
                        client,
                        user_token,
                        chat_id,
                        nik,
                        "/ukur",
                        timeout_seconds=20.0,
                        initial_delay=0.2,
                        poll_interval=0.35,
                    )
                    # Langkah 2: kirim nomor internet
                    ukur_reply = await self._send_and_wait_reply(
                        client,
                        user_token,
                        chat_id,
                        nik,
                        clean_no,
                        timeout_seconds=45.0,
                        initial_delay=0.4,
                        poll_interval=0.5,
                    )
                    found = is_ibooster_device_found(ukur_reply)
                    if found:
                        self._last_measured_no = clean_no
                        self._last_measured_at = asyncio.get_running_loop().time()
                        self._last_measured_text = ukur_reply
                    else:
                        self._last_measured_no = ""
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
                        initial_delay=0.3,
                        poll_interval=0.45,
                    )
                    self._last_measured_no = ""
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

    async def reboot_ont(self, no_internet: str, *, allow_fast_reboot: bool = False) -> dict[str, Any]:
        """Restart ONT lewat IboosterDiagnosticBot (/ukur -> <no_internet> -> /reboot, atau langsung /reboot jika baru saja diukur)."""
        return await self._run_ibooster_sequence(
            no_internet,
            do_reboot=True,
            allow_fast_reboot=allow_fast_reboot,
        )
