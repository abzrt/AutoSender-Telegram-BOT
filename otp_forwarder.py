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
        "broadcast_all_techs": True,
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
    ) -> None:
        self.state_dir = state_dir
        self.tz = tz
        self.bot = bot
        self.get_admin_ids = get_admin_ids
        self.get_tech_users = get_tech_users
        self._dedup: dict[str, float] = {}

    async def _handle_parsed(self, parsed: dict[str, str]) -> int:
        cfg = load_otp_config(self.state_dir)
        if not cfg.get("enabled", True):
            return 0

        dedup_key = f"{parsed.get('bot_username') or parsed.get('bot_name')}:{parsed.get('code')}"
        now_ts = time.time()
        if now_ts - self._dedup.get(dedup_key, 0.0) < 30.0:
            return 0
        self._dedup[dedup_key] = now_ts

        now_str = datetime.now(self.tz).strftime("%H:%M:%S WITA")
        msg_html, kb = format_otp_forward_html(parsed, now_str)

        recipients: list[int] = []
        t_uid = parsed.get("tech_uid") or ""
        if cfg.get("send_to_tech_dm", True) and t_uid.lstrip("-").isdigit():
            recipients.append(int(t_uid))
        elif cfg.get("broadcast_all_techs", True) and not t_uid:
            for reg_uid in self.get_tech_users().keys():
                if str(reg_uid).lstrip("-").isdigit():
                    ir = int(reg_uid)
                    if ir not in recipients:
                        recipients.append(ir)
        for cid in cfg.get("target_chat_ids") or []:
            try:
                ic = int(cid)
                if ic not in recipients:
                    recipients.append(ic)
            except (TypeError, ValueError):
                pass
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

    async def run_forever(self) -> None:
        """Jalankan Telethon listener dengan auto-reconnect."""
        api_id_raw = os.getenv("TG_API_ID", "").strip()
        api_hash = os.getenv("TG_API_HASH", "").strip()
        session_str = os.getenv("TG_STRING_SESSION", "").strip()
        if not (api_id_raw and api_hash and session_str):
            logger.info("[AUTO-OTP] Telethon belum dikonfigurasi, listener Auto-OTP tidak dijalankan.")
            return

        from telethon import TelegramClient, events
        from telethon.sessions import StringSession

        self_bot_username = ""
        try:
            me_bot = await self.bot.get_me()
            self_bot_username = str(getattr(me_bot, "username", "") or "").lower()
        except Exception:
            pass

        while True:
            client = TelegramClient(StringSession(session_str), int(api_id_raw), api_hash)
            try:
                await client.connect()
                if not await client.is_user_authorized():
                    logger.warning("[AUTO-OTP] TG_STRING_SESSION belum terotorisasi, retry 60 detik.")
                    await asyncio.sleep(60)
                    continue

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
                        if self_bot_username and s_uname.lower() == self_bot_username:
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
                            await self._handle_parsed(parsed)
                    except Exception as exc:
                        logger.warning("[AUTO-OTP] Error memproses pesan masuk: %s", exc)

                logger.info("[AUTO-OTP] Listener Telethon aktif memantau OTP dari semua bot Telegram.")
                await client.run_until_disconnected()
            except asyncio.CancelledError:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                raise
            except Exception as exc:
                logger.warning("[AUTO-OTP] Listener terputus (%s), reconnect dalam 15 detik...", exc)
                try:
                    await client.disconnect()
                except Exception:
                    pass
                await asyncio.sleep(15)
