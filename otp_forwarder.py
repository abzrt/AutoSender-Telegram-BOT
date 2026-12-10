"""Auto-forward OTP teknisi dari semua bot Telegram via Telethon."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

logger = logging.getLogger("telegram-autosender")

OTP_KEYWORDS_RE = re.compile(
    r"\b(?:otp|kode\s+verifikasi|verification\s+code|kode\s+akses|passcode|"
    r"kode\s+login|kode\s+masuk|auth\s*code|one[\s\-]?time|token\s+login|"
    r"pin\s+login|2fa|verifikasi\s+login|security\s+code)\b",
    re.IGNORECASE,
)


def load_otp_config(state_dir: Path) -> dict[str, Any]:
    path = state_dir / "otp_forward_config.json"
    default: dict[str, Any] = {
        "enabled": True,
        "source_mode": "dns_only",  # "dns_only" (@d_n_s_bot) atau "all" (semua bot)
        "send_to_tech_dm": True,
        "broadcast_all_techs": False,
        "send_to_admins": True,
        "target_chat_ids": [],
        "recent": [],
    }
    if not path.exists():
        return default
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            default.update(loaded)
    except Exception:
        pass
    if not isinstance(default.get("target_chat_ids"), list):
        default["target_chat_ids"] = []
    if not isinstance(default.get("recent"), list):
        default["recent"] = []
    return default


def save_otp_config(state_dir: Path, cfg: dict[str, Any]) -> None:
    path = state_dir / "otp_forward_config.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("Gagal menyimpan otp_forward_config.json: %s", exc)


def load_tech_otp_sessions(state_dir: Path) -> dict[str, dict[str, str]]:
    """Muat sesi Telethon per teknisi (opt-in) untuk auto-forward OTP pribadi."""
    path = state_dir / "tech_otp_sessions.json"
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            return {
                str(k).strip(): {
                    "phone": str(v.get("phone") or "").strip(),
                    "session": str(v.get("session") or "").strip(),
                    "connected_at": str(v.get("connected_at") or "").strip(),
                }
                for k, v in loaded.items()
                if isinstance(v, dict) and str(v.get("session") or "").strip()
            }
    except Exception:
        pass
    return {}


def save_tech_otp_sessions(state_dir: Path, data: dict[str, dict[str, str]]) -> None:
    path = state_dir / "tech_otp_sessions.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("Gagal menyimpan tech_otp_sessions.json: %s", exc)


def _extract_otp_code(text: str) -> str:
    """Ambil kode OTP 4-8 digit yang paling relevan (hindari tahun, nomor HP, atau ID pelanggan)."""
    raw = str(text or "")
    # Prioritas 1: angka tepat setelah kata kunci OTP / kode / PIN
    near_m = re.search(
        r"(?:otp|kode(?:\s+\w+)?|code|pin|token)\s*(?:anda|kamu|adalah|is)?\s*[:=\-]?\s*[`*'\"]?\s*(\d{4,8})\b",
        raw,
        re.IGNORECASE,
    )
    if near_m:
        cand = near_m.group(1)
        if not (len(cand) == 4 and cand.startswith(("19", "20"))):
            return cand

    # Prioritas 2: kandidat 6 digit berdiri sendiri (paling umum untuk OTP)
    six_digits = re.findall(r"(?<!\d)(\d{6})(?!\d)", raw)
    if six_digits:
        return six_digits[0]

    # Prioritas 3: 4-8 digit yang bukan tahun (202x)
    for m in re.finditer(r"(?<!\d)(\d{4,8})(?!\d)", raw):
        cand = m.group(1)
        if len(cand) == 4 and cand.startswith(("19", "20")):
            continue
        return cand
    return ""


def _match_tech_from_text(
    text: str,
    techs_map: dict[str, dict[str, str]],
) -> tuple[str, str, str, str, str]:
    """Cocokkan teknisi dari isi pesan OTP terhadap tech_access.json atau teks pesan.

    Return: (tech_uid, tech_name, tech_nik, tech_sto, tech_div)
    """
    raw = str(text or "")
    raw_low = raw.lower()

    # 1. Cocokkan berdasarkan NIK di tech_access.json (paling akurat)
    for uid, info in techs_map.items():
        nk = str(info.get("nik") or "").strip()
        if nk and len(nk) >= 5 and re.search(rf"(?<!\d){re.escape(nk)}(?!\d)", raw):
            return (
                str(uid),
                str(info.get("name") or "").strip(),
                nk,
                str(info.get("sto") or "").strip(),
                str(info.get("division") or "").strip(),
            )

    # 2. Cocokkan berdasarkan Nama lengkap di tech_access.json
    best_match: tuple[int, str, dict[str, str]] | None = None
    for uid, info in techs_map.items():
        nm = str(info.get("name") or "").strip()
        if len(nm) >= 3 and nm.lower() in raw_low:
            if best_match is None or len(nm) > best_match[0]:
                best_match = (len(nm), str(uid), info)
    if best_match is not None:
        _, uid, info = best_match
        return (
            uid,
            str(info.get("name") or "").strip(),
            str(info.get("nik") or "").strip(),
            str(info.get("sto") or "").strip(),
            str(info.get("division") or "").strip(),
        )

    # 3. Fallback ekstrak langsung dari teks pesan (misal "Nama: ..." / "NIK: ...")
    ext_name = ""
    ext_nik = ""
    nm_m = re.search(r"(?:nama|teknisi|user(?:name)?)\s*[:=]\s*([^\r\n]+)", raw, re.IGNORECASE)
    if nm_m:
        ext_name = nm_m.group(1).strip()[:50]
    nk_m = re.search(r"\bnik\s*[:=]?\s*(\d{5,12})\b", raw, re.IGNORECASE)
    if nk_m:
        ext_nik = nk_m.group(1).strip()
    return ("", ext_name, ext_nik, "", "")


def extract_otp_from_bot_message(
    text: str,
    *,
    bot_name: str = "",
    bot_username: str = "",
    techs_map: dict[str, dict[str, str]] | None = None,
) -> dict[str, str] | None:
    """Deteksi apakah pesan dari bot Telegram berisi OTP, lalu ekstrak rinciannya."""
    raw = str(text or "").strip()
    if not raw:
        return None
    if not OTP_KEYWORDS_RE.search(raw):
        return None
    code = _extract_otp_code(raw)
    if not code:
        return None

    uname = str(bot_username or "").strip()
    if uname and not uname.startswith("@"):
        uname = f"@{uname}"
    bname = str(bot_name or "").strip()
    if bname and uname:
        bot_label = f"{bname} ({uname})"
    else:
        bot_label = bname or uname or "Bot Telegram"

    uid, t_name, t_nik, t_sto, t_div = _match_tech_from_text(raw, techs_map or {})
    app_name = ""
    app_m = re.match(r"^\s*([A-Z0-9][A-Z0-9_\- ]{1,24})\s*-\s*", raw)
    if app_m:
        app_name = app_m.group(1).strip()
    else:
        login_m = re.search(r"\blogin\s+([A-Z0-9][A-Za-z0-9_\-]{1,24})\b", raw, re.IGNORECASE)
        if login_m:
            app_name = login_m.group(1).strip().upper()
    preview = raw if len(raw) <= 350 else (raw[:347] + "...")
    return {
        "code": code,
        "app_name": app_name,
        "bot_name": bname,
        "bot_username": uname,
        "bot_label": bot_label,
        "tech_uid": uid,
        "tech_name": t_name,
        "tech_nik": t_nik,
        "tech_sto": t_sto,
        "tech_division": t_div,
        "raw_preview": preview,
    }


def format_otp_forward_html(parsed: dict[str, str], now_str: str) -> tuple[str, InlineKeyboardMarkup]:
    """Susun pesan HTML + tombol salin OTP untuk dikirim ke teknisi / admin / grup."""
    code = parsed.get("code") or "-"
    app_name = parsed.get("app_name") or ""
    bot_label = parsed.get("bot_label") or "Bot Telegram"
    t_name = parsed.get("tech_name") or "-"
    t_nik = parsed.get("tech_nik") or ""
    t_sto = parsed.get("tech_sto") or ""
    t_div = parsed.get("tech_division") or ""

    tech_line = html.escape(t_name)
    if t_nik:
        tech_line += f" (<code>{html.escape(t_nik)}</code>)"
    meta_parts = [p for p in (t_sto, t_div) if p]
    if meta_parts:
        tech_line += f" • <b>{html.escape(' / '.join(meta_parts))}</b>"

    lines = [
        "🔐 <b>AUTO OTP TEKNISI</b>\n",
        f"🤖 <b>Dari Bot:</b> {html.escape(bot_label)}",
    ]
    if app_name:
        lines.append(f"📱 <b>Aplikasi:</b> <b>{html.escape(app_name)}</b>")
    lines.extend(
        [
            f"👷 <b>Teknisi:</b> {tech_line}",
            f"🔑 <b>Kode OTP:</b> <code>{html.escape(code)}</code>",
            f"🕒 <b>Waktu:</b> {html.escape(now_str)}",
        ]
    )
    preview = parsed.get("raw_preview") or ""
    if preview:
        lines.append(f"\n<i>Pesan asli:</i>\n<pre>{html.escape(preview)}</pre>")

    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"📋 Salin OTP {code}", copy_text=CopyTextButton(text=code))]]
    )
    return "\n".join(lines), kb


class AutoOtpForwarder:
    """Background Telethon listener yang otomatis meneruskan OTP dari semua bot Telegram."""

    def __init__(
        self,
        *,
        state_dir: Path,
        tz: Any,
        bot: Any,
        get_admin_ids: Callable[[], set[int]],
        get_tech_users: Callable[[], dict[str, dict[str, str]]],
        on_group_message: Any | None = None,
        group_watch_ids: set[int] | None = None,
    ) -> None:
        self.state_dir = state_dir
        self.tz = tz
        self.bot = bot
        self.get_admin_ids = get_admin_ids
        self.get_tech_users = get_tech_users
        self.on_group_message = on_group_message
        self.group_watch_ids: set[int] = set(group_watch_ids or set())
        self._dedup: dict[str, float] = {}
        self._tech_tasks: dict[str, asyncio.Task[Any]] = {}
        self._self_bot_username: str = ""

    async def _handle_parsed(self, parsed: dict[str, str], *, owner_uid: str = "") -> int:
        cfg = load_otp_config(self.state_dir)
        if not cfg.get("enabled", True):
            return 0

        if owner_uid:
            owner_info = self.get_tech_users().get(str(owner_uid)) or {}
            if not parsed.get("tech_uid"):
                parsed["tech_uid"] = str(owner_uid)
            if not parsed.get("tech_name") and owner_info.get("name"):
                parsed["tech_name"] = str(owner_info["name"])
            if not parsed.get("tech_nik") and owner_info.get("nik"):
                parsed["tech_nik"] = str(owner_info["nik"])
            if not parsed.get("tech_sto") and owner_info.get("sto"):
                parsed["tech_sto"] = str(owner_info["sto"])
            if not parsed.get("tech_division") and owner_info.get("division"):
                parsed["tech_division"] = str(owner_info["division"])

        dedup_key = f"{owner_uid}:{parsed.get('bot_username') or parsed.get('bot_name')}:{parsed.get('code')}"
        now_ts = time.time()
        if now_ts - self._dedup.get(dedup_key, 0.0) < 30.0:
            return 0
        self._dedup[dedup_key] = now_ts

        now_str = datetime.now(self.tz).strftime("%H:%M:%S WITA")
        msg_html, kb = format_otp_forward_html(parsed, now_str)

        recipients: list[int] = []
        t_uid = parsed.get("tech_uid") or ""
        # Kirim HANYA ke teknisi pemilik NIK/sesi tersebut dan Admin (tidak broadcast ke teknisi/grup lain)
        if cfg.get("send_to_tech_dm", True) and t_uid.lstrip("-").isdigit():
            recipients.append(int(t_uid))
        if cfg.get("send_to_admins", True) or not recipients:
            for aid in sorted(self.get_admin_ids()):
                if aid not in recipients:
                    recipients.append(aid)

        sent = 0
        for cid in recipients:
            try:
                await self.bot.send_message(chat_id=cid, text=msg_html, parse_mode="HTML", reply_markup=kb)
                sent += 1
            except Exception as exc:
                logger.warning("[AUTO-OTP] Gagal kirim OTP ke %s: %s", cid, exc)

        recent = list(cfg.get("recent") or [])
        recent.insert(
            0,
            {
                "time": now_str,
                "bot": parsed.get("bot_label") or "Bot",
                "code": parsed.get("code") or "-",
                "tech": parsed.get("tech_name") or "-",
                "nik": parsed.get("tech_nik") or "",
                "sent_to": sent,
            },
        )
        cfg["recent"] = recent[:10]
        save_otp_config(self.state_dir, cfg)
        logger.info(
            "[AUTO-OTP] Forward OTP %s dari %s (teknisi=%s) ke %d tujuan.",
            parsed.get("code"),
            parsed.get("bot_label"),
            parsed.get("tech_name") or "-",
            sent,
        )
        return sent

    async def _run_single_session(self, session_str: str, *, owner_uid: str = "") -> None:
        api_id_raw = os.getenv("TG_API_ID", "").strip()
        api_hash = os.getenv("TG_API_HASH", "").strip()
        if not (api_id_raw and api_hash and session_str):
            return

        from telethon import TelegramClient, events
        from telethon.sessions import StringSession

        label = f"teknisi:{owner_uid}" if owner_uid else "utama"
        while True:
            client = TelegramClient(StringSession(session_str), int(api_id_raw), api_hash)
            try:
                await client.connect()
                if not await client.is_user_authorized():
                    logger.warning("[AUTO-OTP:%s] Sesi belum terotorisasi, berhenti/retry 60 detik.", label)
                    if owner_uid:
                        return
                    await asyncio.sleep(60)
                    continue

                if not owner_uid and self.group_watch_ids:
                    try:
                        dialogs = await client.get_dialogs(limit=250)
                        found_ids = {int(d.id): (d.name or str(d.id)) for d in dialogs if getattr(d, "id", None) is not None}
                        for wid in sorted(self.group_watch_ids):
                            if wid in found_ids:
                                logger.info("[ADING-WATCH] Grup terpantau aktif: %s (%s)", found_ids[wid], wid)
                            else:
                                logger.warning("[ADING-WATCH] Grup %s belum ditemukan di daftar chat akun Telethon!", wid)
                    except Exception as exc:
                        logger.warning("[ADING-WATCH] Gagal muat daftar dialog Telethon: %s", exc)

                def _extract_entity_uids(msg_obj: Any) -> list[int]:
                    uids: list[int] = []
                    for ent in getattr(msg_obj, "entities", None) or []:
                        uid_val = getattr(ent, "user_id", None)
                        if uid_val is not None:
                            try:
                                uids.append(int(uid_val))
                            except Exception:
                                pass
                        url_val = str(getattr(ent, "url", "") or "")
                        m_tg = re.search(r"tg://user\?id=(\d+)", url_val)
                        if m_tg:
                            uids.append(int(m_tg.group(1)))
                    return list(dict.fromkeys(uids))

                async def _dispatch_watched_group(event: Any) -> None:
                    if owner_uid or self.on_group_message is None or not self.group_watch_ids:
                        return
                    ev_cid = getattr(event, "chat_id", None)
                    if ev_cid is None:
                        try:
                            from telethon import utils as tl_utils
                            ev_cid = tl_utils.get_peer_id(event.message.peer_id)
                        except Exception:
                            return
                    if int(ev_cid) not in self.group_watch_ids:
                        return
                    ev_txt = getattr(event.message, "message", "") or getattr(event.message, "raw_text", "") or ""
                    if not ev_txt.strip():
                        return
                    logger.info("[ADING-WATCH] Pesan masuk/edit di grup %s (len=%d)", int(ev_cid), len(ev_txt))
                    asyncio.create_task(self.on_group_message(int(ev_cid), ev_txt, _extract_entity_uids(event.message)))

                if not owner_uid and self.group_watch_ids:
                    @client.on(events.NewMessage())
                    async def _on_watched_group_new(event: Any) -> None:
                        try:
                            await _dispatch_watched_group(event)
                        except Exception as exc:
                            logger.warning("[ADING-WATCH] Error dispatch new group msg: %s", exc)

                    @client.on(events.MessageEdited())
                    async def _on_watched_group_edited(event: Any) -> None:
                        try:
                            await _dispatch_watched_group(event)
                        except Exception as exc:
                            logger.warning("[ADING-WATCH] Error dispatch edited group msg: %s", exc)

                @client.on(events.NewMessage(incoming=True))
                async def _on_new_message(event: Any) -> None:
                    try:
                        cfg = load_otp_config(self.state_dir)
                        if not cfg.get("enabled", True):
                            return
                        txt = getattr(event.message, "message", "") or getattr(event.message, "raw_text", "") or ""
                        if not txt.strip():
                            return
                        sender = await event.get_sender()
                        chat_ent = await event.get_chat()
                        s_uname = str(getattr(sender, "username", "") or getattr(chat_ent, "username", "") or "").strip()
                        is_dns = s_uname.lower() == "d_n_s_bot"
                        if not is_dns and (not sender or not getattr(sender, "bot", False)):
                            return
                        if self._self_bot_username and s_uname.lower() == self._self_bot_username:
                            return
                        if str(cfg.get("source_mode") or "dns_only") == "dns_only" and not is_dns:
                            return
                        s_name = " ".join(
                            p for p in (getattr(sender, "first_name", "") or "", getattr(sender, "last_name", "") or "") if p
                        ).strip() or str(getattr(chat_ent, "title", "") or "")
                        parsed = extract_otp_from_bot_message(
                            txt,
                            bot_name=s_name,
                            bot_username=s_uname,
                            techs_map=self.get_tech_users(),
                        )
                        if parsed:
                            await self._handle_parsed(parsed, owner_uid=owner_uid)
                    except Exception as exc:
                        logger.warning("[AUTO-OTP:%s] Error memproses pesan masuk: %s", label, exc)

                logger.info("[AUTO-OTP:%s] Listener Telethon aktif memantau OTP.", label)
                await client.run_until_disconnected()
            except asyncio.CancelledError:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                raise
            except Exception as exc:
                logger.warning("[AUTO-OTP:%s] Listener terputus (%s), reconnect 15 detik...", label, exc)
                try:
                    await client.disconnect()
                except Exception:
                    pass
                await asyncio.sleep(15)

    def start_tech_listener(self, uid: str, session_str: str) -> None:
        uid_s = str(uid).strip()
        old = self._tech_tasks.pop(uid_s, None)
        if old and not old.done():
            old.cancel()
        if session_str:
            self._tech_tasks[uid_s] = asyncio.create_task(
                self._run_single_session(session_str, owner_uid=uid_s)
            )

    def stop_tech_listener(self, uid: str) -> bool:
        uid_s = str(uid).strip()
        old = self._tech_tasks.pop(uid_s, None)
        if old and not old.done():
            old.cancel()
        sessions = load_tech_otp_sessions(self.state_dir)
        removed = uid_s in sessions
        if removed:
            sessions.pop(uid_s, None)
            save_tech_otp_sessions(self.state_dir, sessions)
        return removed

    async def run_forever(self) -> None:
        """Jalankan listener utama + semua sesi teknisi terhubung dengan auto-reconnect."""
        try:
            me_bot = await self.bot.get_me()
            self._self_bot_username = str(getattr(me_bot, "username", "") or "").lower()
        except Exception:
            pass

        for uid_s, sinfo in load_tech_otp_sessions(self.state_dir).items():
            if sinfo.get("session"):
                self.start_tech_listener(uid_s, sinfo["session"])

        session_str = os.getenv("TG_STRING_SESSION", "").strip()
        try:
            if session_str:
                await self._run_single_session(session_str, owner_uid="")
            else:
                logger.info("[AUTO-OTP] TG_STRING_SESSION utama kosong, hanya menjalankan sesi per-teknisi.")
                while True:
                    await asyncio.sleep(3600)
        except asyncio.CancelledError:
            for t in list(self._tech_tasks.values()):
                if not t.done():
                    t.cancel()
            raise


class TechOtpLoginManager:
    """Alur login Telethon interaktif (Nomor HP -> Kode 5 digit -> opsional 2FA) untuk tiap teknisi."""

    def __init__(self, state_dir: Path, tz: Any, forwarder: AutoOtpForwarder | None = None) -> None:
        self.state_dir = state_dir
        self.tz = tz
        self.forwarder = forwarder
        self._pending: dict[str, dict[str, Any]] = {}

    async def cancel(self, uid: str) -> None:
        entry = self._pending.pop(str(uid), None)
        if entry and entry.get("client"):
            try:
                await entry["client"].disconnect()
            except Exception:
                pass

    async def start_phone_login(self, uid: str, phone: str) -> None:
        api_id_raw = os.getenv("TG_API_ID", "").strip()
        api_hash = os.getenv("TG_API_HASH", "").strip()
        if not (api_id_raw and api_hash):
            raise RuntimeError("TG_API_ID / TG_API_HASH belum dikonfigurasi di server.")
        clean_phone = re.sub(r"[^\d+]", "", str(phone or "").strip())
        if clean_phone.startswith("08"):
            clean_phone = "+62" + clean_phone[1:]
        elif clean_phone.startswith("62"):
            clean_phone = "+" + clean_phone
        if not clean_phone.startswith("+") or len(clean_phone) < 10:
            raise ValueError("Format nomor HP tidak valid. Contoh: +628123456789")

        await self.cancel(uid)
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        client = TelegramClient(StringSession(), int(api_id_raw), api_hash)
        await client.connect()
        sent = await client.send_code_request(clean_phone)
        self._pending[str(uid)] = {
            "client": client,
            "phone": clean_phone,
            "phone_code_hash": sent.phone_code_hash,
        }

    async def _finalize(self, uid: str, entry: dict[str, Any]) -> None:
        client = entry["client"]
        session_str = client.session.save()
        try:
            await client.disconnect()
        except Exception:
            pass
        self._pending.pop(str(uid), None)
        sessions = load_tech_otp_sessions(self.state_dir)
        sessions[str(uid)] = {
            "phone": str(entry.get("phone") or ""),
            "session": session_str,
            "connected_at": datetime.now(self.tz).isoformat(timespec="seconds"),
        }
        save_tech_otp_sessions(self.state_dir, sessions)
        if self.forwarder is not None:
            self.forwarder.start_tech_listener(str(uid), session_str)

    async def resend_code(self, uid: str) -> None:
        entry = self._pending.get(str(uid))
        if not entry or not entry.get("phone"):
            raise RuntimeError("Sesi login kedaluwarsa. Klik 'Hubungkan Auto-OTP' lagi.")
        await self.start_phone_login(uid, str(entry["phone"]))

    async def submit_code(self, uid: str, raw_code: str) -> str:
        entry = self._pending.get(str(uid))
        if not entry:
            raise RuntimeError("Sesi login kedaluwarsa. Klik 'Hubungkan Auto-OTP' lagi.")
        code = re.sub(r"\D", "", str(raw_code or ""))
        if len(code) < 4:
            raise ValueError("Kode login harus berisi 5 digit angka (boleh dipisah spasi, misal: 1 2 3 4 5).")
        from telethon.errors import SessionPasswordNeededError

        client = entry["client"]
        try:
            await client.sign_in(
                phone=entry["phone"],
                code=code,
                phone_code_hash=entry["phone_code_hash"],
            )
        except SessionPasswordNeededError:
            return "NEED_2FA"
        await self._finalize(uid, entry)
        return "OK"

    async def submit_2fa_password(self, uid: str, password: str) -> str:
        entry = self._pending.get(str(uid))
        if not entry:
            raise RuntimeError("Sesi login kedaluwarsa. Klik 'Hubungkan Auto-OTP' lagi.")
        client = entry["client"]
        await client.sign_in(password=str(password or ""))
        await self._finalize(uid, entry)
        return "OK"
