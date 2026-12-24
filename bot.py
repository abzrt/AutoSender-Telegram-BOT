"""Telegram AutoSender Bot berbasis Python + APScheduler dengan Custom Menu Interaktif.

Fitur:
- Menu utama interaktif (/start, /menu) dengan Custom Menu terpadu (buat pesan custom,
  ubah pesan, dan atur waktu bebas).
- Input waktu fleksibel: tanggal & jam bebas, jam saja, 'besok 08:00', '+10 menit',
  'setiap hari 08:00', 'setiap 15 menit', atau cron 5-kolom.
- Mendukung jadwal date (sekali kirim), cron (berulang), dan interval (berkala).
- Perintah cepat: /menu, /schedule, /setpesan, /list, /test, /delete, /reload, /chatid, /cancel.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import difflib
import html
import io
import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from telegram import Bot, BotCommand, BotCommandScopeChat, ChatMember, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, ChatMigrated, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from config import (
    DAY_LABELS,
    BotConfig,
    ScheduleJob,
    append_delivery_history,
    ensure_schedules_file,
    extract_mention_user_ids,
    format_active_window,
    format_days_short,
    is_within_active_window,
    load_config,
    load_delivery_history,
    load_extra_admins,
    load_known_groups,
    load_known_members,
    load_runtime_state,
    load_schedules,
    load_tag_presets,
    parse_active_window,
    parse_flexible_schedule,
    parse_mentions,
    parse_run_at,
    parse_user_ids,
    render_dynamic_placeholders,
    render_message_with_mentions,
    save_extra_admins,
    save_known_groups,
    save_known_members,
    save_runtime_state,
    save_schedules,
    save_tag_presets,
)
from lensa_worker import LensaOntWorker, format_ont_report_html, normalize_internet_number
from ops_worker import OpsAssignWorker, format_ops_order_summary_html
from oss_worker import OssIncidentWorker
from otp_forwarder import AutoOtpForwarder, TechOtpLoginManager, load_otp_config, load_tech_otp_sessions, save_otp_config
from gsheet_psb import (
    PSB_GSHEET_MAIN_URL,
    PSB_GSHEET_URL,
    sync_ading_done_to_gsheet,
    sync_ading_group_to_gsheet_range,
    sync_recent_ading_group_to_gsheet,
)
from provi_rekap import fetch_and_build_provi_rekap, parse_custom_rekap_range
from wfm_worker import WfmFlowWorker, build_flow_summary_caption, unmask_caption_with_flow_data

logging.basicConfig(
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("telegram-autosender")
logging.getLogger("httpx").setLevel(logging.WARNING)

# State untuk ConversationHandler Custom Menu, Target Book, Preset Tim, & Manajemen Admin
(
    ASK_TARGET,
    ASK_DATETIME,
    ASK_MESSAGE,
    ASK_MENTIONS,
    CONFIRM_SAVE,
    EDIT_SELECT_JOB,
    EDIT_ACTION,
    EDIT_NEW_MESSAGE,
    EDIT_NEW_TIME,
    EDIT_NEW_TARGET,
    EDIT_NEW_MENTIONS,
    EDIT_NEW_HOURS,
    EDIT_NEW_THREAD,
    ADMIN_ADD_ID,
    TARGET_ADD_INPUT,
    PRESET_ASK_NAME,
    PRESET_PICK_MEMBERS,
    RESTORE_UPLOAD,
    ONT_ASK_NUMBER,
    OPS_ASK_QUERY,
    OPS_FILTER_TECH,
    OPS_ASK_REASON,
    WO_ASK_QUERY,
    CHK_ASK_ORDER,
    TECH_ADD_INPUT,
    TECH_REG_NAME,
    TECH_REG_NIK,
    TECH_REG_STO,
    TECH_REG_DIV,
    OPS_STATUS_QUERY,
    OTP_LINK_PHONE,
    OTP_LINK_CODE,
    OTP_LINK_2FA,
    PROVI_REKAP_ASK_RANGE,
    ONT_SET_PASS,
) = range(35)


def parse_chat_ids(raw: str) -> list[int | str]:
    """Parse daftar Chat ID dipisah koma (angka atau @username channel)."""
    raw_ids = [item.strip() for item in raw.split(",") if item.strip()]
    if not raw_ids:
        raise ValueError("Chat ID tidak boleh kosong.")

    chat_ids: list[int | str] = []
    for item in raw_ids:
        if item.startswith("@"):
            chat_ids.append(item)
        else:
            try:
                chat_ids.append(int(item))
            except ValueError as exc:
                raise ValueError(
                    f"Chat ID '{item}' tidak valid. Masukkan angka Chat ID (contoh: -1001234567890) atau @username."
                ) from exc
    return chat_ids


def build_trigger(job: ScheduleJob, timezone: Any) -> CronTrigger | IntervalTrigger | DateTrigger:
    """Konversi ScheduleJob menjadi APScheduler trigger."""
    if job.trigger == "date":
        assert job.run_at is not None
        run_dt = parse_run_at(job.run_at, timezone)
        return DateTrigger(run_date=run_dt, timezone=timezone)

    if job.trigger == "cron":
        assert job.cron is not None
        minute, hour, day, month, day_of_week = job.cron.split()
        return CronTrigger(
            minute=minute,
            hour=hour,
            day=day,
            month=month,
            day_of_week=day_of_week,
            timezone=timezone,
        )

    kwargs: dict[str, int] = {}
    if job.seconds:
        kwargs["seconds"] = job.seconds
    if job.minutes:
        kwargs["minutes"] = job.minutes
    if job.hours:
        kwargs["hours"] = job.hours
    if job.days:
        kwargs["days"] = job.days
    return IntervalTrigger(**kwargs, timezone=timezone)


def describe_job_time(job: ScheduleJob) -> str:
    """Deskripsi singkat jadwal waktu dari sebuah ScheduleJob."""
    if job.trigger == "date":
        return f"Sekali kirim: {job.run_at}"
    if job.trigger == "cron":
        return f"Cron: {job.cron}"
    parts: list[str] = []
    if job.days:
        parts.append(f"{job.days} hari")
    if job.hours:
        parts.append(f"{job.hours} jam")
    if job.minutes:
        parts.append(f"{job.minutes} menit")
    if job.seconds:
        parts.append(f"{job.seconds} detik")
    return "Interval: setiap " + " ".join(parts)


DIVISION_LABELS: dict[str, str] = {
    "provisioning": "📦 Provisioning",
    "assurance": "🛠️ Assurance",
    "maintenance": "🔧 Maintenance",
}

ADING_TECH_CHANNELS: dict[str, str] = {
    "ARIFIN": "-1002202217652",
    "MUHAMMAD RISQI": "-1005839757356",
    "AHMAD SYAHRIZAL RAMADHANI": "-1002280689139",
    "ANJELLO": "-1002960116555",
    "ANDI MUHAMMAD RAJAB": "-1003818907805",
    "MUHAMMAD NAZAR ALFATH": "-1004329000380",
    "ALIF JUNAIDI": "-1002975699950",
}

ADING_TECH_MENTIONS: dict[str, str] = {
    "ARIFIN": "@Mimpi_bergadang",
    "ANJELLO": "@embu_mamo_SK",
}

ADING_AUTO_ASSIGN_GROUP_ID: int = -1003939570872
_ADING_AUTO_ASSIGN_DEDUP: dict[str, float] = {}


def build_main_menu_keyboard() -> InlineKeyboardMarkup:
    """Keyboard menu awal bot dengan 3 divisi utama + menu Setting."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📦 Provisioning", callback_data="menu:provisioning")],
            [InlineKeyboardButton("🛠️ Assurance", callback_data="menu:assurance")],
            [InlineKeyboardButton("🔧 Maintenance", callback_data="menu:maintenance")],
            [InlineKeyboardButton("⚙️ Setting", callback_data="menu:setting")],
        ]
    )


def build_autosender_menu_keyboard() -> InlineKeyboardMarkup:
    """Keyboard menu Setting (kelola semua jadwal, target, preset tim, admin, backup)."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✨ Custom Pesan & Atur Waktu", callback_data="menu:custom")],
            [
                InlineKeyboardButton("📋 Semua Jadwal", callback_data="menu:list"),
                InlineKeyboardButton("📇 Kelola Target", callback_data="menu:targets"),
            ],
            [
                InlineKeyboardButton("👥 Preset Tim", callback_data="menu:presets"),
                InlineKeyboardButton("📜 Riwayat Kirim", callback_data="menu:history"),
            ],
            [
                InlineKeyboardButton("👑 Kelola Admin", callback_data="menu:admins"),
                InlineKeyboardButton("👷 Kelola Teknisi", callback_data="tech:menu"),
            ],
            [
                InlineKeyboardButton("💾 Backup Data", callback_data="menu:backup"),
                InlineKeyboardButton("🎛️ Filter STO", callback_data="sto:menu"),
            ],
            [
                InlineKeyboardButton("🔐 Auto OTP Teknisi", callback_data="otp:menu"),
                InlineKeyboardButton("🔑 Password Login", callback_data="cred:menu"),
            ],
            [
                InlineKeyboardButton("🆔 Cek Chat ID", callback_data="menu:chatid"),
                InlineKeyboardButton("🔄 Reload", callback_data="menu:reload"),
            ],
            [InlineKeyboardButton("⬅️ Kembali ke Menu Awal", callback_data="menu:home")],
        ]
    )


def build_provisioning_menu_keyboard() -> InlineKeyboardMarkup:
    """Sub-menu Provisioning (terintegrasi dengan ADING Mobile -> WFM FLOW)."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📱 ADING Mobile & Web (Auto-Dispatch)", callback_data="menu:ading")],
            [
                InlineKeyboardButton("👷 Assign WO / AO / SC (Lensa Ops)", callback_data="ops:assign:prov"),
                InlineKeyboardButton("📜 Riwayat Assign", callback_data="ops:history:prov:all:0"),
            ],
            [InlineKeyboardButton("🔍 Cek Status Order (WO/AO/SC)", callback_data="ops:status:prov")],
            [InlineKeyboardButton("✅ Checklist Hasil Pekerjaan", callback_data="chk:list:provisioning:0")],
            [InlineKeyboardButton("📶 Ukur / Restart ONT", callback_data="prov:ont:ukur")],
            [
                InlineKeyboardButton("📋 List PSB Hari Ini", callback_data="prov:psblist"),
                InlineKeyboardButton("📊 Rekap PSB", callback_data="prov:rekap_xlsx"),
            ],
            [
                InlineKeyboardButton("🖥️ Status WFM & Channel", callback_data="prov:wfmstatus"),
                InlineKeyboardButton("📡 Tes 7 Channel", callback_data="prov:testchannels"),
            ],
            [
                InlineKeyboardButton("✨ Buat Jadwal Provisioning", callback_data="custom:new"),
                InlineKeyboardButton("📋 Jadwal Provisioning", callback_data="menu:list:provisioning"),
            ],
            [InlineKeyboardButton("⬅️ Kembali ke Menu Awal", callback_data="menu:home")],
        ]
    )


def build_ading_menu_keyboard(auto_assign_enabled: bool = True) -> InlineKeyboardMarkup:
    """Sub-menu khusus integrasi ADING Mobile di dalam Provisioning."""
    aa_lbl = "🤖 Auto-Assign ADING: ON ✅" if auto_assign_enabled else "🤖 Auto-Assign ADING: OFF ❌"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "⬇️ Download ADING Mobile APK",
                    url="https://github.com/abzrt/ading-android-app/raw/main/Ading%20Mobile.apk",
                )
            ],
            [
                InlineKeyboardButton(
                    "🌐 Download ADING Web Extension (.zip)",
                    url="https://github.com/abzrt/ading-android-app/raw/main/ADING-Web-Extension.zip",
                )
            ],
            [InlineKeyboardButton("🌐 Buka Web ADING (ading.web.id)", url="https://ading.web.id/")],
            [InlineKeyboardButton(aa_lbl, callback_data="ading:autoassign:toggle")],
            [InlineKeyboardButton("👷 Mapping Teknisi (Channel + Pribadi)", callback_data="ading:techmap")],
            [
                InlineKeyboardButton("🧪 Test Kirim ADING", callback_data="ading:test"),
                InlineKeyboardButton("🆔 Cek Chat / Topic ID", callback_data="menu:chatid"),
            ],
            [
                InlineKeyboardButton("⬅️ Kembali ke Provisioning", callback_data="menu:provisioning"),
                InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
            ],
        ]
    )


def _is_oss_owner(update: Update) -> bool:
    """Hanya izinkan Telegram User ID pemilik utama (default 217411824 / OSS_OWNER_ID) untuk kontrol OSS Bridge."""
    user = update.effective_user
    if not user:
        return False
    try:
        owner_id = int(os.getenv("OSS_OWNER_ID", "217411824").strip() or "217411824")
    except ValueError:
        owner_id = 217411824
    return int(user.id) == owner_id


def build_assurance_menu_keyboard(show_oss_ctrl: bool = False) -> InlineKeyboardMarkup:
    """Sub-menu Assurance."""
    rows = [
        [InlineKeyboardButton("📊 List Closing Tiket", callback_data="assur:closing")],
        [InlineKeyboardButton("✅ Checklist Hasil Pekerjaan", callback_data="chk:list:assurance:0")],
        [
            InlineKeyboardButton("👷 Assign INC (Lensa Ops)", callback_data="ops:assign:assur"),
            InlineKeyboardButton("📜 Riwayat Assign", callback_data="ops:history:assur:all:0"),
        ],
        [InlineKeyboardButton("➕ Add WO (Lensa Ops)", callback_data="ops:addwo:assur")],
        [InlineKeyboardButton("🔍 Cek Status Tiket (INC)", callback_data="ops:status:assur")],
    ]
    if show_oss_ctrl:
        rows.append([InlineKeyboardButton("🖥️ OSS Bridge (Start/Stop)", callback_data="oss:bridge:menu")])
    rows.extend(
        [
            [
                InlineKeyboardButton("✨ Buat Jadwal Assurance", callback_data="custom:new"),
                InlineKeyboardButton("📋 Jadwal Assurance", callback_data="menu:list:assurance"),
            ],
            [InlineKeyboardButton("⬅️ Kembali ke Menu Awal", callback_data="menu:home")],
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_maintenance_menu_keyboard() -> InlineKeyboardMarkup:
    """Sub-menu Maintenance."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Checklist Hasil Pekerjaan", callback_data="chk:list:maintenance:0")],
            [
                InlineKeyboardButton("✨ Buat Jadwal Maintenance", callback_data="custom:new"),
                InlineKeyboardButton("📋 Jadwal Maintenance", callback_data="menu:list:maintenance"),
            ],
            [InlineKeyboardButton("⬅️ Kembali ke Menu Awal", callback_data="menu:home")],
        ]
    )


def build_custom_menu_keyboard() -> InlineKeyboardMarkup:
    """Sub-menu terpadu untuk custom pesan dan pengaturan waktu."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("➕ Buat Pesan Custom Baru", callback_data="custom:new")],
            [InlineKeyboardButton("✏️ Edit Pesan & Waktu Jadwal", callback_data="custom:edit")],
            [InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data="menu:home")],
        ]
    )


def build_back_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data="menu:home")]]
    )


def build_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="wiz:cancel")]])


def target_type_icon(target_type: str) -> str:
    return {
        "group": "👥",
        "supergroup": "👥",
        "user": "👤",
        "private": "👤",
        "channel": "📢",
    }.get(target_type.lower(), "📌")


def parse_single_target_id(raw: str) -> int | str:
    val = raw.strip()
    if val.startswith("@"):
        return val
    return int(val)


def parse_target_entry(raw: str) -> tuple[str | None, int | str]:
    """Parse input 'Nama | ID' atau hanya 'ID' / '@username'."""
    text = raw.strip()
    if not text:
        raise ValueError("Input tidak boleh kosong.")
    if "|" in text:
        label_part, id_part = text.split("|", 1)
        label = label_part.strip() or None
        raw_id = id_part.strip()
    else:
        label = None
        raw_id = text

    parsed_ids = parse_chat_ids(raw_id)
    if len(parsed_ids) != 1:
        raise ValueError("Masukkan 1 target saja per kali tambah (contoh: `Grup Tim | -1001234567890`).")
    return label, parsed_ids[0]


def format_targets_menu(known_groups: dict[str, dict[str, str]]) -> tuple[str, InlineKeyboardMarkup]:
    """Susun tampilan menu Kelola Target (Grup, User, Channel, Lainnya)."""
    lines = ["<b>📇 Kelola Target (Grup / User / Channel / Lainnya)</b>\n"]
    if known_groups:
        sorted_items = sorted(known_groups.items(), key=lambda kv: (kv[1].get("type", ""), kv[1].get("title", "").lower()))
        for cid_str, info in sorted_items:
            icon = target_type_icon(info.get("type", "other"))
            title = html.escape(info.get("title") or f"Target {cid_str}")
            lines.append(f"• {icon} <b>{title}</b> (<code>{html.escape(cid_str)}</code>)")
    else:
        lines.append("<i>Belum ada target tersimpan. Tambahkan lewat tombol di bawah!</i>")

    lines.append("\nPilih jenis target yang ingin ditambahkan:")
    buttons: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("➕ 👥 Grup", callback_data="tgtadd:group"),
            InlineKeyboardButton("➕ 👤 User", callback_data="tgtadd:user"),
        ],
        [
            InlineKeyboardButton("➕ 📢 Channel", callback_data="tgtadd:channel"),
            InlineKeyboardButton("➕ 📌 Lainnya", callback_data="tgtadd:other"),
        ],
    ]
    if known_groups:
        buttons.append([InlineKeyboardButton("🔄 Refresh Nama Grup/Target", callback_data="tgtrefresh")])

    for cid_str, info in sorted(known_groups.items(), key=lambda kv: kv[1].get("title", "").lower()):
        icon = target_type_icon(info.get("type", "other"))
        title = info.get("title") or cid_str
        if len(title) > 22:
            title = title[:19] + "..."
        buttons.append([InlineKeyboardButton(f"🗑️ Hapus {icon} {title}", callback_data=f"tgtdel:{cid_str}")])

    buttons.append([InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data="menu:home")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def build_target_picker_keyboard(
    current_chat_id: int,
    known_groups: dict[str, dict[str, str]],
    selected_ids: list[int | str],
    prefix: str = "wiztgt",
) -> InlineKeyboardMarkup:
    """Bangun keyboard checklist untuk memilih 1 atau banyak grup / user / channel target."""
    selected_str = {str(x) for x in selected_ids}
    buttons: list[list[InlineKeyboardButton]] = []

    # Tombol chat pribadi saat ini
    cur_mark = "☑️" if str(current_chat_id) in selected_str else "⬜"
    buttons.append(
        [
            InlineKeyboardButton(
                f"{cur_mark} 📍 Chat ini ({current_chat_id})",
                callback_data=f"{prefix}:toggle:{current_chat_id}",
            )
        ]
    )

    # Daftar grup / user / channel yang tersimpan (diurutkan sesuai nama)
    sorted_groups = sorted(
        known_groups.items(),
        key=lambda kv: kv[1].get("title", "").lower(),
    )
    for cid_str, info in sorted_groups:
        if cid_str == str(current_chat_id):
            continue
        title = info.get("title") or f"Target {cid_str}"
        if len(title) > 28:
            title = title[:25] + "..."
        icon = target_type_icon(info.get("type", "group"))
        mark = "☑️" if cid_str in selected_str else "⬜"
        buttons.append(
            [
                InlineKeyboardButton(
                    f"{mark} {icon} {title}",
                    callback_data=f"{prefix}:toggle:{cid_str}",
                )
            ]
        )

    # Tombol aksi bawah
    action_row: list[InlineKeyboardButton] = []
    if selected_ids:
        action_row.append(
            InlineKeyboardButton(
                f"✅ Lanjut ({len(selected_ids)} dipilih)",
                callback_data=f"{prefix}:done",
            )
        )
    action_row.append(InlineKeyboardButton("❌ Batal", callback_data="wiz:cancel"))
    buttons.append(action_row)
    return InlineKeyboardMarkup(buttons)


def remember_group(
    bot_data: dict[str, Any],
    chat_id: int | str,
    title: str,
    chat_type: str = "group",
    username: str | None = None,
) -> None:
    """Simpan atau perbarui target (grup/user/channel/lainnya) ke groups.json."""
    config: BotConfig = bot_data["config"]
    groups: dict[str, dict[str, str]] = bot_data.setdefault("known_groups", {})
    key = str(chat_id)
    prev = groups.get(key) or {}
    new_entry: dict[str, str] = {"title": title or f"Target {chat_id}", "type": chat_type}
    resolved_uname = (username if username is not None else prev.get("username", "") or "").lstrip("@").strip()
    if resolved_uname:
        new_entry["username"] = resolved_uname
    if prev != new_entry:
        groups[key] = new_entry
        save_known_groups(config.resolved_groups_file, groups)


def forget_group(bot_data: dict[str, Any], chat_id: int | str) -> None:
    """Hapus target dari groups.json."""
    config: BotConfig = bot_data["config"]
    groups: dict[str, dict[str, str]] = bot_data.setdefault("known_groups", {})
    if groups.pop(str(chat_id), None) is not None:
        save_known_groups(config.resolved_groups_file, groups)


def remember_manual_mentions(bot_data: dict[str, Any], mentions: list[str]) -> None:
    """Simpan tag manual yang diketik user ke scope '_saved' agar bisa diklik lagi lain kali."""
    if not mentions:
        return
    config: BotConfig = bot_data["config"]
    members: dict[str, dict[str, dict[str, str]]] = bot_data.setdefault("known_members", {})
    saved = members.setdefault("_saved", {})
    changed = False
    for token in mentions:
        key = token.lower()
        label = token.split(":", 1)[0] if ":" in token else token
        entry = {"label": label, "token": token}
        if saved.get(key) != entry:
            saved[key] = entry
            changed = True
    if changed:
        save_known_members(config.resolved_members_file, members)


async def collect_mention_candidates(
    bot: Bot,
    bot_data: dict[str, Any],
    chat_ids: list[int | str],
) -> list[dict[str, str]]:
    """Kumpulkan HANYA user yang disimpan sendiri di Kelola Target (👤 User) & tag manual tersimpan."""
    candidates: list[dict[str, str]] = []
    seen_tokens: set[str] = set()

    # 1. Ambil user yang disimpan sendiri di Kelola Target (type == user / private)
    known_groups: dict[str, dict[str, str]] = bot_data.get("known_groups", {})
    for cid_str, info in known_groups.items():
        ttype = (info.get("type") or "").lower()
        if ttype not in ("user", "private"):
            continue
        title = (info.get("title") or cid_str).replace(":", " ").strip()
        saved_uname = (info.get("username") or "").lstrip("@").strip()
        if cid_str.startswith("@"):
            token = cid_str
            label = f"{title} ({cid_str})" if title.lower() != cid_str.lower() else cid_str
        elif saved_uname:
            token = f"@{saved_uname}"
            label = f"{title} (@{saved_uname})"
        else:
            token = f"{title}:{cid_str}"
            label = title
        if token.lower() not in seen_tokens:
            seen_tokens.add(token.lower())
            candidates.append({"label": label, "token": token})

    # 2. Ambil tag manual yang pernah diketik user sendiri (_saved)
    members: dict[str, dict[str, dict[str, str]]] = bot_data.get("known_members", {})
    for info in members.get("_saved", {}).values():
        token = info.get("token", "")
        if token and token.lower() not in seen_tokens:
            seen_tokens.add(token.lower())
            candidates.append({"label": info.get("label") or token, "token": token})

    candidates.sort(key=lambda item: item["label"].lower())
    return candidates[:24]


def build_mentions_picker_keyboard(
    candidates: list[dict[str, str]],
    selected_tokens: list[str],
    prefix: str = "wiztag",
    allow_clear: bool = False,
    preset_names: list[str] | None = None,
) -> InlineKeyboardMarkup:
    """Bangun keyboard checklist untuk memilih siapa saja (atau preset tim) yang akan di-tag."""
    selected_lower = {t.lower() for t in selected_tokens}
    buttons: list[list[InlineKeyboardButton]] = []

    if preset_names:
        prow: list[InlineKeyboardButton] = []
        for pidx, pname in enumerate(preset_names[:8]):
            short = pname if len(pname) <= 18 else pname[:15] + "..."
            prow.append(InlineKeyboardButton(f"👥 Tim: {short}", callback_data=f"{prefix}:p:{pidx}"))
            if len(prow) == 2:
                buttons.append(prow)
                prow = []
        if prow:
            buttons.append(prow)

    row: list[InlineKeyboardButton] = []
    for idx, item in enumerate(candidates):
        label = item["label"]
        if len(label) > 22:
            label = label[:19] + "..."
        mark = "☑️" if item["token"].lower() in selected_lower else "⬜"
        row.append(InlineKeyboardButton(f"{mark} {label}", callback_data=f"{prefix}:t:{idx}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    action_row: list[InlineKeyboardButton] = []
    if selected_tokens:
        action_row.append(
            InlineKeyboardButton(f"✅ Selesai ({len(selected_tokens)} di-tag)", callback_data=f"{prefix}:done")
        )
    else:
        action_row.append(
            InlineKeyboardButton("⏭️ Lewati (Tanpa Tag)", callback_data=f"{prefix}:done")
        )
    if allow_clear and selected_tokens:
        action_row.append(InlineKeyboardButton("🧹 Kosongkan", callback_data=f"{prefix}:clear"))
    buttons.append(action_row)
    buttons.append([InlineKeyboardButton("❌ Batal", callback_data="wiz:cancel")])
    return InlineKeyboardMarkup(buttons)


def format_presets_menu(presets: dict[str, list[str]]) -> tuple[str, InlineKeyboardMarkup]:
    """Susun tampilan menu Preset Tim / Shift Tag."""
    lines = ["<b>👥 Preset Tim / Shift Tag</b>\n"]
    if presets:
        for name, tokens in sorted(presets.items(), key=lambda kv: kv[0].lower()):
            compact = "".join(name.split())
            preview = ", ".join(t.split(":", 1)[0] for t in tokens)
            lines.append(f"• <b>{html.escape(name)}</b> (ketik <code>@{html.escape(compact)}</code>)\n  Anggota: <code>{html.escape(preview)}</code>")
    else:
        lines.append("<i>Belum ada preset tim. Buat preset supaya bisa tag 1 tim sekaligus dalam 1 klik!</i>")

    buttons: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("➕ Buat Preset Tim Baru", callback_data="preset:new")]
    ]
    for idx, name in enumerate(sorted(presets.keys(), key=str.lower)):
        buttons.append([InlineKeyboardButton(f"🗑️ Hapus Tim: {name[:22]}", callback_data=f"presetdel:{idx}")])
    buttons.append([InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data="menu:home")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def format_history_menu(history: list[dict[str, Any]]) -> tuple[str, InlineKeyboardMarkup]:
    """Susun tampilan Riwayat Pengiriman terakhir."""
    lines = ["<b>📜 Riwayat Pengiriman Terakhir</b>\n"]
    if not history:
        lines.append("<i>Belum ada riwayat pengiriman tercatat.</i>")
    else:
        for entry in history[:15]:
            icon = "✅" if entry.get("status") == "ok" else "❌"
            ts = html.escape(str(entry.get("timestamp", "-")))
            jid = html.escape(str(entry.get("job_id", "-")))
            cid = html.escape(str(entry.get("chat_id", "-")))
            err = entry.get("error")
            line = f"{icon} <code>{ts}</code> | <code>{jid}</code> → <code>{cid}</code>"
            if err:
                line += f"\n    <i>{html.escape(str(err)[:80])}</i>"
            lines.append(line)

    markup = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔄 Refresh Riwayat", callback_data="menu:history")],
            [InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data="menu:home")],
        ]
    )
    return "\n".join(lines), markup


def build_active_hours_prompt(job_id: str, current_label: str) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        f"<b>🕒 Atur Jam Operasional</b> (<code>{html.escape(job_id)}</code>)\n\n"
        f"Saat ini: <code>{html.escape(current_label)}</code>\n\n"
        "Pilih tombol cepat di bawah atau <b>ketik bebas</b>:\n"
        "• <code>08:00-17:00</code> (setiap hari jam 08:00–17:00 WITA)\n"
        "• <code>08:00-17:00 sen-jum</code> (Senin–Jumat saja)\n"
        "• <code>08:00-17:00 sen,rab,jum</code> (hari tertentu)\n"
        "• <code>24 jam</code> (nonaktifkan batasan jam)"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🏢 Jam Kerja (08:00-17:00 Sen-Jum)", callback_data="hours:q:08:00-17:00 sen-jum")],
            [InlineKeyboardButton("☀️ Harian (08:00-21:00 Setiap Hari)", callback_data="hours:q:08:00-21:00 semua")],
            [
                InlineKeyboardButton("🌐 24 Jam (Tanpa Batas)", callback_data="hours:q:24 jam"),
                InlineKeyboardButton("❌ Batal", callback_data="wiz:cancel"),
            ],
        ]
    )
    return text, keyboard


def extract_chat_title(chat_obj: Any) -> str:
    """Ambil nama terbaik dari objek Chat Telegram."""
    title = getattr(chat_obj, "title", None)
    if title:
        return str(title)
    full_name = getattr(chat_obj, "full_name", None)
    if full_name:
        return str(full_name)
    first_name = getattr(chat_obj, "first_name", None)
    last_name = getattr(chat_obj, "last_name", None)
    combined = " ".join(p for p in [first_name, last_name] if p).strip()
    if combined:
        return combined
    username = getattr(chat_obj, "username", None)
    if username:
        return f"@{username}"
    return str(getattr(chat_obj, "id", ""))


async def resolve_chat_target_details(
    bot: Bot,
    target_id: int | str,
    default_type: str = "other",
    known_groups: dict[str, dict[str, str]] | None = None,
) -> tuple[int | str, str, str, bool, str | None]:
    """Resolve nama asli, tipe, & username dari Telegram (mendukung migrasi supergroup, fallback -100, & get_chat_member).

    Mengembalikan (resolved_id, resolved_title, resolved_type, fetched_ok, username).
    """
    candidates: list[int | str] = [target_id]
    if isinstance(target_id, int):
        s_id = str(target_id)
        if default_type in ("group", "channel") and not s_id.startswith("-100"):
            candidates.append(int(f"-100{abs(target_id)}"))
        elif target_id < 0 and not s_id.startswith("-100"):
            candidates.append(int(f"-100{abs(target_id)}"))

    for cand in candidates:
        try:
            chat_obj = await bot.get_chat(cand)
            resolved_type = getattr(chat_obj, "type", None) or default_type
            uname = getattr(chat_obj, "username", None)
            return chat_obj.id, extract_chat_title(chat_obj), str(resolved_type), True, uname
        except ChatMigrated as migrated:
            try:
                chat_obj = await bot.get_chat(migrated.new_chat_id)
                resolved_type = getattr(chat_obj, "type", None) or "supergroup"
                uname = getattr(chat_obj, "username", None)
                return chat_obj.id, extract_chat_title(chat_obj), str(resolved_type), True, uname
            except TelegramError:
                return migrated.new_chat_id, str(migrated.new_chat_id), "supergroup", False, None
        except TelegramError as exc:
            logger.info("get_chat(%s) gagal: %s", cand, exc)
            continue

    # Fallback untuk user numerik yang belum pernah /start bot: cari di grup yang dikenal bot
    if isinstance(target_id, int) and target_id > 0 and known_groups:
        for gid_str, info in known_groups.items():
            gtype = (info.get("type") or "").lower()
            if gtype not in ("group", "supergroup"):
                continue
            try:
                gid = int(gid_str)
            except ValueError:
                continue
            try:
                member = await bot.get_chat_member(gid, target_id)
                user_obj = getattr(member, "user", None)
                if user_obj:
                    uname = getattr(user_obj, "username", None)
                    return target_id, extract_chat_title(user_obj), "user", True, uname
            except TelegramError:
                continue

    return target_id, str(target_id), default_type, False, None


async def resolve_chat_target(
    bot: Bot,
    target_id: int | str,
    default_type: str = "other",
) -> tuple[int | str, str, str, bool]:
    """Resolve nama asli & ID final dari Telegram (kompatibel dengan signature lama)."""
    final_id, title, rtype, fetched_ok, _ = await resolve_chat_target_details(bot, target_id, default_type)
    return final_id, title, rtype, fetched_ok


async def track_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Otomatis catat/hapus grup saat bot ditambahkan atau dikeluarkan."""
    member = update.my_chat_member
    if not member or not member.chat:
        return
    chat = member.chat
    if chat.type not in ("group", "supergroup", "channel"):
        return

    new_status = member.new_chat_member.status
    if new_status in (ChatMember.MEMBER, ChatMember.ADMINISTRATOR):
        remember_group(context.bot_data, chat.id, chat.title or f"Grup {chat.id}", chat.type)
        logger.info("Grup tercatat otomatis: %s (%s)", chat.title, chat.id)
    elif new_status in (ChatMember.LEFT, ChatMember.BANNED):
        forget_group(context.bot_data, chat.id)
        logger.info("Grup dihapus dari daftar (bot keluar): %s (%s)", chat.title, chat.id)


async def track_group_activity(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Otomatis catat nama grup saat ada pesan/aktivitas atau migrasi supergroup."""
    msg = update.effective_message
    chat = update.effective_chat
    if not chat or chat.type not in ("group", "supergroup", "channel"):
        return

    if msg and msg.migrate_to_chat_id:
        old_id = chat.id
        new_id = msg.migrate_to_chat_id
        forget_group(context.bot_data, old_id)
        remember_group(context.bot_data, new_id, chat.title or f"Grup {new_id}", "supergroup")
        logger.info("Grup bermigrasi ke supergroup: %s -> %s", old_id, new_id)
        return

    remember_group(context.bot_data, chat.id, chat.title or f"Grup {chat.id}", chat.type)

    # Auto-catat ke List PSB harian & aktifkan anti-spam jika ada kiriman order (termasuk manual/forward) di channel teknisi
    if chat.type == "channel" and msg and str(chat.id) in ADING_TECH_CHANNELS.values():
        post_txt = (msg.caption or msg.text or "").strip()
        if post_txt:
            cust_nm = extract_customer_name_from_caption(post_txt)
            wo_keys = extract_wo_keys("", post_txt)
            wo_key = wo_keys[0] if wo_keys else ""
            cfg: BotConfig | None = context.bot_data.get("config")
            if cfg is not None:
                if cust_nm or wo_key:
                    tech_lbl = resolve_psb_tech_label([chat.title or ""], chat.title or "", "", [str(chat.id)])
                    sto_nm = extract_sto_from_caption(post_txt)
                    record_psb_daily_dispatch(cfg.schedules_file.parent, cfg.tzinfo, tech_lbl, wo_key, cust_nm, sto=sto_nm)
                if wo_key and getattr(msg, "message_id", None):
                    await replace_previous_wo_messages(
                        context.bot,
                        cfg.schedules_file.parent,
                        wo_key,
                        [{"chat_id": chat.id, "message_id": msg.message_id}],
                        extra_keys=wo_keys[1:],
                    )

    # Auto-Assign Lensa Ops saat teknisi update SN ONT di grup ADING - NUNUKAN
    if chat.id == ADING_AUTO_ASSIGN_GROUP_ID and msg:
        g_txt = (msg.caption or msg.text or "").strip()
        if g_txt:
            ent_uids: list[int] = []
            for ent in list(getattr(msg, "entities", None) or []) + list(getattr(msg, "caption_entities", None) or []):
                u_obj = getattr(ent, "user", None)
                if u_obj is not None and getattr(u_obj, "id", None) is not None:
                    ent_uids.append(int(u_obj.id))
                u_url = str(getattr(ent, "url", "") or "")
                m_u = re.search(r"tg://user\?id=(\d+)", u_url)
                if m_u:
                    ent_uids.append(int(m_u.group(1)))
            asyncio.create_task(
                _handle_ading_auto_assign(
                    context.application,
                    int(chat.id),
                    g_txt,
                    list(dict.fromkeys(ent_uids)),
                )
            )

    # Pasif perbarui @username jika pengirim sudah tersimpan di Kelola Target (tanpa menambah user baru)
    user = update.effective_user
    if user and not getattr(user, "is_bot", False) and getattr(user, "username", None):
        uid_str = str(user.id)
        known_groups: dict[str, dict[str, str]] = context.bot_data.get("known_groups", {})
        if uid_str in known_groups:
            info = known_groups[uid_str]
            remember_group(
                context.bot_data,
                uid_str,
                info.get("title") or extract_chat_title(user),
                info.get("type", "user"),
                username=user.username,
            )


def build_flexible_time_prompt(config: BotConfig, title: str) -> tuple[str, InlineKeyboardMarkup]:
    """Teks panduan + tombol cepat untuk pengaturan waktu bebas."""
    now = datetime.now(config.tzinfo)
    t_5m = now + timedelta(minutes=5)
    t_30m = now + timedelta(minutes=30)
    t_1h = now + timedelta(hours=1)

    text = (
        f"<b>{title}</b>\n\n"
        f"🕒 Waktu realtime: <code>{now.strftime('%Y-%m-%d %H:%M:%S %Z')}</code>\n\n"
        "Pilih menu pengaturan (<b>Per Menit</b>, <b>Per Jam</b>, <b>Per Hari</b>), tombol cepat, atau <b>ketik waktu bebas</b>:\n"
        "• <b>Per menit:</b> <code>per menit</code>, <code>setiap 5 menit</code>, <code>per 15 menit sen-jum</code>\n"
        "• <b>Per jam:</b> <code>per jam</code>, <code>setiap 2 jam</code>, <code>per 3 jam sen,rab,jum</code>\n"
        "• <b>Per hari tertentu:</b> <code>sen,rab,jum 08:00</code>, <code>sen-jum 09:30</code>, <code>setiap hari 08:00</code>\n"
        "• <b>Tanggal &amp; jam:</b> <code>2026-11-23 15:30</code>, <code>15:30</code>, <code>besok 08:00</code>\n"
        "• <b>Dari sekarang:</b> <code>+10 menit</code>, <code>+2 jam</code>, <code>+30 detik</code>\n"
        "• <b>Cron 5-kolom:</b> <code>0 9 * * 1-5</code>"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⏱️ Atur Per Menit", callback_data="time:mode:minute"),
                InlineKeyboardButton("🕐 Atur Per Jam", callback_data="time:mode:hour"),
            ],
            [
                InlineKeyboardButton("📅 Pilih Hari (Per Hari Apa Saja)", callback_data="time:mode:days"),
            ],
            [
                InlineKeyboardButton(f"⏱️ +5 menit ({t_5m.strftime('%H:%M')})", callback_data="time:quick:+5 menit"),
                InlineKeyboardButton(f"⏱️ +30 menit ({t_30m.strftime('%H:%M')})", callback_data="time:quick:+30 menit"),
            ],
            [
                InlineKeyboardButton(f"🕐 +1 jam ({t_1h.strftime('%H:%M')})", callback_data="time:quick:+1 jam"),
                InlineKeyboardButton("🌅 Besok 08:00", callback_data="time:quick:besok 08:00"),
            ],
            [
                InlineKeyboardButton("🔁 Harian 08:00", callback_data="time:quick:setiap hari 08:00"),
                InlineKeyboardButton("❌ Batal", callback_data="wiz:cancel"),
            ],
        ]
    )
    return text, keyboard


def build_minute_schedule_prompt(title: str) -> tuple[str, InlineKeyboardMarkup]:
    """Sub-menu pengaturan jadwal kirim per menit."""
    text = (
        f"<b>⏱️ {title} — Kirim Per Menit</b>\n\n"
        "Pilih interval menit di bawah, atau <b>ketik angka menit</b> (contoh: <code>7</code>, <code>setiap 12 menit</code>, "
        "atau <code>setiap 10 menit sen-jum</code>):"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Setiap 1 Menit", callback_data="time:quick:setiap 1 menit"),
                InlineKeyboardButton("Setiap 5 Menit", callback_data="time:quick:setiap 5 menit"),
            ],
            [
                InlineKeyboardButton("Setiap 10 Menit", callback_data="time:quick:setiap 10 menit"),
                InlineKeyboardButton("Setiap 15 Menit", callback_data="time:quick:setiap 15 menit"),
            ],
            [
                InlineKeyboardButton("Setiap 30 Menit", callback_data="time:quick:setiap 30 menit"),
                InlineKeyboardButton("Setiap 45 Menit", callback_data="time:quick:setiap 45 menit"),
            ],
            [
                InlineKeyboardButton("⬅️ Kembali", callback_data="time:mode:back"),
                InlineKeyboardButton("❌ Batal", callback_data="wiz:cancel"),
            ],
        ]
    )
    return text, keyboard


def build_hour_schedule_prompt(title: str) -> tuple[str, InlineKeyboardMarkup]:
    """Sub-menu pengaturan jadwal kirim per jam."""
    text = (
        f"<b>🕐 {title} — Kirim Per Jam</b>\n\n"
        "Pilih interval jam di bawah, atau <b>ketik angka jam</b> (contoh: <code>5</code>, <code>setiap 4 jam</code>, "
        "atau <code>setiap 2 jam sen-jum</code>):"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Setiap 1 Jam", callback_data="time:quick:setiap 1 jam"),
                InlineKeyboardButton("Setiap 2 Jam", callback_data="time:quick:setiap 2 jam"),
            ],
            [
                InlineKeyboardButton("Setiap 3 Jam", callback_data="time:quick:setiap 3 jam"),
                InlineKeyboardButton("Setiap 4 Jam", callback_data="time:quick:setiap 4 jam"),
            ],
            [
                InlineKeyboardButton("Setiap 6 Jam", callback_data="time:quick:setiap 6 jam"),
                InlineKeyboardButton("Setiap 12 Jam", callback_data="time:quick:setiap 12 jam"),
            ],
            [
                InlineKeyboardButton("⬅️ Kembali", callback_data="time:mode:back"),
                InlineKeyboardButton("❌ Batal", callback_data="wiz:cancel"),
            ],
        ]
    )
    return text, keyboard


def build_day_picker_prompt(title: str, selected_days: list[int]) -> tuple[str, InlineKeyboardMarkup]:
    """Checklist interaktif untuk memilih hari apa saja jadwal akan dikirim."""
    selected_set = set(selected_days)
    chosen_text = format_days_short(selected_days) if selected_days else "(belum dipilih)"
    text = (
        f"<b>📅 {title} — Pilih Hari Pengiriman</b>\n\n"
        f"Hari dipilih: <code>{html.escape(chosen_text)}</code>\n\n"
        "Centang hari apa saja yang diinginkan lalu klik <b>✅ Lanjut</b>, "
        "atau langsung ketik (contoh: <code>sen,rab,jum 08:00</code>):"
    )
    row1 = [
        InlineKeyboardButton(
            f"{'☑️' if d in selected_set else '⬜'} {DAY_LABELS[d]}",
            callback_data=f"time:day:t:{d}",
        )
        for d in (1, 2, 3, 4)
    ]
    row2 = [
        InlineKeyboardButton(
            f"{'☑️' if d in selected_set else '⬜'} {DAY_LABELS[d]}",
            callback_data=f"time:day:t:{d}",
        )
        for d in (5, 6, 7)
    ]
    buttons: list[list[InlineKeyboardButton]] = [
        row1,
        row2,
        [
            InlineKeyboardButton("🏢 Sen–Jum", callback_data="time:day:p:work"),
            InlineKeyboardButton("🌴 Sab–Min", callback_data="time:day:p:weekend"),
            InlineKeyboardButton("📆 Semua", callback_data="time:day:p:all"),
        ],
    ]
    if selected_days:
        buttons.append(
            [InlineKeyboardButton(f"✅ Lanjut Atur Jam/Interval ({len(selected_set)} hari)", callback_data="time:day:next")]
        )
    buttons.append(
        [
            InlineKeyboardButton("⬅️ Kembali", callback_data="time:mode:back"),
            InlineKeyboardButton("❌ Batal", callback_data="wiz:cancel"),
        ]
    )
    return text, InlineKeyboardMarkup(buttons)


def build_day_time_prompt(title: str, selected_days: list[int]) -> tuple[str, InlineKeyboardMarkup]:
    """Pilih jam tetap / per menit / per jam untuk hari-hari yang sudah dicentang."""
    chosen_text = format_days_short(selected_days)
    text = (
        f"<b>📅 {title} — Atur Jam / Interval</b>\n\n"
        f"Hari dipilih: <code>{html.escape(chosen_text)}</code>\n\n"
        "Pilih jam atau interval di bawah, atau <b>ketik bebas</b>:\n"
        "• Jam tertentu: <code>08:30</code> atau <code>14:00</code>\n"
        "• Per menit di hari tsb: <code>setiap 10 menit</code> atau <code>10 menit</code>\n"
        "• Per jam di hari tsb: <code>setiap 2 jam</code> atau <code>2 jam</code>"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🕗 08:00", callback_data="time:dayapply:08:00"),
                InlineKeyboardButton("🕘 09:00", callback_data="time:dayapply:09:00"),
                InlineKeyboardButton("🕛 12:00", callback_data="time:dayapply:12:00"),
                InlineKeyboardButton("🕔 17:00", callback_data="time:dayapply:17:00"),
            ],
            [
                InlineKeyboardButton("⏱️ Tiap 15 Menit", callback_data="time:dayapply:setiap 15 menit"),
                InlineKeyboardButton("⏱️ Tiap 30 Menit", callback_data="time:dayapply:setiap 30 menit"),
            ],
            [
                InlineKeyboardButton("🕐 Tiap 1 Jam", callback_data="time:dayapply:setiap 1 jam"),
                InlineKeyboardButton("🕐 Tiap 2 Jam", callback_data="time:dayapply:setiap 2 jam"),
            ],
            [
                InlineKeyboardButton("⬅️ Ubah Hari", callback_data="time:mode:days"),
                InlineKeyboardButton("❌ Batal", callback_data="wiz:cancel"),
            ],
        ]
    )
    return text, keyboard


def _resolve_time_text_with_mode(raw_text: str, user_data: dict[str, Any]) -> str:
    """Sesuaikan input teks bebas sesuai submenu waktu (per menit, per jam, atau per hari)."""
    text = raw_text.strip()
    mode = user_data.get("time_input_mode")
    if mode == "minute" and text.isdigit():
        return f"setiap {text} menit"
    if mode == "hour" and text.isdigit():
        return f"setiap {text} jam"
    if mode == "days_time":
        selected_days: list[int] = sorted(set(user_data.get("time_selected_days", [])))
        if selected_days:
            days_csv = ",".join(DAY_LABELS[d].lower() for d in selected_days if d in DAY_LABELS)
            low = re.sub(r"\s+", " ", text.lower())
            if text.isdigit():
                return f"setiap {text} menit {days_csv}"
            if re.fullmatch(r"\d{1,2}:\d{2}", low):
                return f"{days_csv} {text}"
            if low in ("permenit", "per menit", "setiap menit", "tiap menit", "perjam", "per jam", "setiap jam", "tiap jam"):
                return f"{text} {days_csv}"
            if re.fullmatch(r"(?:(?:setiap|tiap|interval|per)\s+)?\d+\s*(?:detik|dtk|menit|mnt|jam|hari)", low):
                prefix = "" if any(low.startswith(p) for p in ("setiap ", "tiap ", "interval ", "per ")) else "setiap "
                return f"{prefix}{text} {days_csv}"
    return text


async def resolve_mention_usernames_for_chat(
    bot: Bot,
    chat_id: int | str,
    user_ids: list[str],
    saved_targets: dict[str, dict[str, str]] | None = None,
    config: BotConfig | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Resolve @username Telegram untuk setiap User ID numerik di grup target via get_chat_member.

    Jika user memiliki @username di Telegram, otomatis upgrade ke @username agar mention
    100% aktif (biru, bisa diklik, dan mengirim notifikasi) walaupun user belum pernah /start bot.
    """
    uid_usernames: dict[str, str] = {}
    warnings: list[str] = []
    targets_updated = False

    for uid_str in user_ids:
        if saved_targets and uid_str in saved_targets:
            cached_uname = (saved_targets[uid_str].get("username") or "").lstrip("@").strip()
            if cached_uname:
                uid_usernames[uid_str] = cached_uname

        if not uid_str.isdigit():
            continue
        uid_int = int(uid_str)

        resolved_user: Any = None
        if isinstance(chat_id, int) and chat_id < 0:
            try:
                member = await bot.get_chat_member(chat_id, uid_int)
                resolved_user = getattr(member, "user", None)
                status = getattr(member, "status", "")
                if status in (ChatMember.LEFT, ChatMember.BANNED):
                    warnings.append(f"User ID {uid_str} bukan anggota aktif grup {chat_id} (status: {status}).")
            except TelegramError as exc:
                logger.info("get_chat_member(%s, %s) gagal: %s", chat_id, uid_int, exc)
                if uid_str not in uid_usernames:
                    warnings.append(f"User ID {uid_str} tidak ditemukan di grup {chat_id}.")

        if resolved_user is None and uid_str not in uid_usernames:
            try:
                resolved_user = await bot.get_chat(uid_int)
            except TelegramError:
                pass

        raw_uname = getattr(resolved_user, "username", None) if resolved_user else None
        uname = raw_uname.lstrip("@").strip() if isinstance(raw_uname, str) else ""
        if uname:
            uid_usernames[uid_str] = uname
            if saved_targets is not None and uid_str in saved_targets:
                if saved_targets[uid_str].get("username") != uname:
                    saved_targets[uid_str]["username"] = uname
                    targets_updated = True

    if targets_updated and config is not None and saved_targets is not None:
        save_known_groups(config.resolved_groups_file, saved_targets)

    return uid_usernames, warnings


_STATE_FILE_LOCKS: dict[int, asyncio.Lock] = {}
_WO_STORE_LOCKS: dict[int, asyncio.Lock] = {}


def _get_loop_lock(registry: dict[int, asyncio.Lock]) -> asyncio.Lock:
    lid = id(asyncio.get_running_loop())
    lock = registry.get(lid)
    if lock is None:
        lock = asyncio.Lock()
        registry[lid] = lock
    return lock


def _normalize_chat_id(chat_id: int | str) -> int | str:
    if isinstance(chat_id, int):
        return chat_id
    s = str(chat_id).strip()
    if s and (s.isdigit() or (s.startswith("-") and s[1:].isdigit())):
        return int(s)
    return s


async def _safe_delete_message(
    bot: Any,
    chat_id: int | str,
    message_id: int,
    max_retries: int = 2,
) -> bool:
    """Hapus pesan Telegram dengan retry ringan & logging (mendukung chat pribadi, grup, channel, & @username)."""
    norm_cid = _normalize_chat_id(chat_id)
    attempts = max(1, max_retries)
    for attempt in range(attempts):
        try:
            await bot.delete_message(chat_id=norm_cid, message_id=int(message_id))
            return True
        except RetryAfter as exc:
            if attempt + 1 < attempts:
                wait_sec = min(float(getattr(exc, "retry_after", 1.0)), 5.0)
                await asyncio.sleep(max(0.0, wait_sec))
            else:
                logger.warning("Gagal auto-delete msg %s di chat %s (rate-limit): %s", message_id, norm_cid, exc)
        except TelegramError as exc:
            err_low = str(exc).lower()
            if any(k in err_low for k in ("message to delete not found", "message identifier is not specified")):
                return True
            if any(k in err_low for k in ("message can't be deleted", "not enough rights", "chat not found")):
                logger.warning("Auto-delete ditolak Telegram (msg %s di chat %s): %s", message_id, norm_cid, exc)
                return False
            if attempt + 1 < attempts:
                await asyncio.sleep(0.5)
            else:
                logger.warning("Gagal auto-delete msg %s di chat %s: %s", message_id, norm_cid, exc)
    return False


async def send_self_preview_message(
    bot: Bot,
    self_chat_id: int,
    message: str,
    mentions: list[str] | None = None,
    photo: str | None = None,
    parse_mode: str | None = "HTML",
    target_chat_ids: list[int | str] | None = None,
    saved_targets: dict[str, dict[str, str]] | None = None,
    tag_presets: dict[str, list[str]] | None = None,
    config: BotConfig | None = None,
    document: str | None = None,
    require_ack: bool = False,
) -> tuple[bool, str | None, list[str]]:
    """Kirim preview hasil pesan custom langsung ke diri sendiri (chat pribadi admin)."""
    now = datetime.now(config.tzinfo) if config else datetime.now()
    expanded_message = render_dynamic_placeholders(message, now)
    uid_usernames: dict[str, str] = {}
    warnings: list[str] = []

    numeric_uids = extract_mention_user_ids(
        expanded_message,
        mentions=mentions,
        saved_targets=saved_targets,
        tag_presets=tag_presets,
    )
    if numeric_uids:
        group_ids = [cid for cid in (target_chat_ids or []) if isinstance(cid, int) and cid < 0]
        if group_ids:
            for gid in group_ids:
                resolved_map, w = await resolve_mention_usernames_for_chat(
                    bot,
                    gid,
                    numeric_uids,
                    saved_targets=saved_targets,
                    config=config,
                )
                uid_usernames.update(resolved_map)
                for item in w:
                    if item not in warnings:
                        warnings.append(item)
        else:
            resolved_map, _ = await resolve_mention_usernames_for_chat(
                bot,
                self_chat_id,
                numeric_uids,
                saved_targets=saved_targets,
                config=config,
            )
            uid_usernames.update(resolved_map)

    final_text = render_message_with_mentions(
        expanded_message,
        mentions,
        parse_mode,
        saved_targets=saved_targets,
        tag_presets=tag_presets,
        uid_usernames=uid_usernames,
    )
    reply_markup = (
        InlineKeyboardMarkup([[InlineKeyboardButton("✅ Sudah Dikerjakan (Preview)", callback_data="ack:noop")]])
        if require_ack
        else None
    )

    try:
        sent_msg: Any = None
        if photo:
            photo_path = Path(photo)
            if photo_path.exists() and photo_path.is_file():
                with photo_path.open("rb") as photo_file:
                    sent_msg = await bot.send_photo(
                        chat_id=self_chat_id,
                        photo=photo_file,
                        caption=final_text or None,
                        parse_mode=parse_mode,
                        reply_markup=reply_markup,
                    )
            else:
                sent_msg = await bot.send_photo(
                    chat_id=self_chat_id,
                    photo=photo,
                    caption=final_text or None,
                    parse_mode=parse_mode,
                    reply_markup=reply_markup,
                )
        elif document:
            doc_path = Path(document)
            if doc_path.exists() and doc_path.is_file():
                with doc_path.open("rb") as doc_file:
                    sent_msg = await bot.send_document(
                        chat_id=self_chat_id,
                        document=doc_file,
                        caption=final_text or None,
                        parse_mode=parse_mode,
                        reply_markup=reply_markup,
                    )
            else:
                sent_msg = await bot.send_document(
                    chat_id=self_chat_id,
                    document=document,
                    caption=final_text or None,
                    parse_mode=parse_mode,
                    reply_markup=reply_markup,
                )
        else:
            sent_msg = await bot.send_message(
                chat_id=self_chat_id,
                text=final_text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
            )
        sent_mid = getattr(sent_msg, "message_id", None) if sent_msg is not None else None
        if config is not None and isinstance(sent_mid, int):
            await replace_previous_wo_messages(
                bot,
                config.schedules_file.parent,
                f"SELF_PREVIEW:{self_chat_id}",
                [{"chat_id": self_chat_id, "message_id": sent_mid}],
            )
        return True, None, warnings
    except TelegramError as exc:
        logger.error("Gagal mengirim preview ke diri sendiri (%s): %s", self_chat_id, exc)
        return False, str(exc), warnings


async def _notify_admins_delivery_failure(
    bot: Bot,
    config: BotConfig,
    job: ScheduleJob,
    failures: list[tuple[int | str, str]],
) -> None:
    """Kirim notifikasi ke admin jika ada pengiriman jadwal yang gagal."""
    if not failures:
        return
    extra = load_extra_admins(config.resolved_admins_file)
    admin_ids = set(config.admin_ids) | extra
    if not admin_ids:
        return
    failed_chat_ids = {cid for cid, _ in failures}
    detail_lines = "\n".join(
        f"• <code>{html.escape(str(cid))}</code>: <i>{html.escape(err[:120])}</i>"
        for cid, err in failures[:5]
    )
    alert_text = (
        f"⚠️ <b>Gagal Kirim Jadwal</b> (<code>{html.escape(job.id)}</code>)\n"
        f"Nama: <b>{html.escape(job.name)}</b>\n\n"
        f"{detail_lines}"
    )
    for admin_id in sorted(admin_ids):
        if admin_id in failed_chat_ids:
            continue
        try:
            await bot.send_message(chat_id=admin_id, text=alert_text, parse_mode="HTML")
        except TelegramError:
            continue


async def send_scheduled_message(
    bot: Bot,
    job: ScheduleJob,
    saved_targets: dict[str, dict[str, str]] | None = None,
    tag_presets: dict[str, list[str]] | None = None,
    config: BotConfig | None = None,
    ignore_window: bool = False,
    diagnostics: list[str] | None = None,
    max_retries: int = 2,
    retry_delay: float = 1.0,
) -> tuple[int, int]:
    """Kirim pesan dari satu ScheduleJob ke semua chat_ids."""
    now = datetime.now(config.tzinfo) if config else datetime.now()
    if not ignore_window and not is_within_active_window(job, now):
        logger.info(
            "Melewati job '%s' karena di luar jam operasional (%s)",
            job.id,
            format_active_window(job.active_hours, job.active_days),
        )
        return 0, 0

    runtime_state: dict[str, Any] | None = None
    if config is not None and (job.auto_delete_prev or job.require_ack):
        runtime_state = load_runtime_state(config.resolved_state_file)
        if not ignore_window and job.require_ack:
            today_str = now.strftime("%Y-%m-%d")
            if runtime_state.get("ack_dates", {}).get(job.id) == today_str:
                logger.info("Melewati job '%s' karena sudah ditandai selesai hari ini (%s)", job.id, today_str)
                return 0, 0

    expanded_message = render_dynamic_placeholders(job.message, now)
    success = 0
    failed = 0
    failures: list[tuple[int | str, str]] = []
    pending_last_messages: dict[str, int] = {}
    numeric_uids = extract_mention_user_ids(
        expanded_message,
        mentions=job.mentions,
        saved_targets=saved_targets,
        tag_presets=tag_presets,
    )
    ack_markup = (
        InlineKeyboardMarkup([[InlineKeyboardButton("✅ Sudah Dikerjakan", callback_data=f"ack:done:{job.id}")]])
        if job.require_ack
        else None
    )

    for chat_id in job.chat_ids:
        err_msg: str | None = None
        uid_usernames: dict[str, str] = {}
        chat_warnings: list[str] = []
        if numeric_uids:
            uid_usernames, chat_warnings = await resolve_mention_usernames_for_chat(
                bot,
                chat_id,
                numeric_uids,
                saved_targets=saved_targets,
                config=config,
            )
            if chat_warnings:
                for w in chat_warnings:
                    logger.warning("Mention warning [%s]: %s", job.id, w)
                if diagnostics is not None:
                    diagnostics.extend(chat_warnings)

        final_text = render_message_with_mentions(
            expanded_message,
            job.mentions,
            job.parse_mode,
            saved_targets=saved_targets,
            tag_presets=tag_presets,
            uid_usernames=uid_usernames,
        )

        extra_kwargs: dict[str, Any] = {}
        if job.thread_id is not None:
            extra_kwargs["message_thread_id"] = job.thread_id
        if ack_markup is not None:
            extra_kwargs["reply_markup"] = ack_markup

        sent_msg: Any = None
        attempts = max(1, max_retries)
        for attempt in range(attempts):
            try:
                if job.photo:
                    photo_path = Path(job.photo)
                    if photo_path.exists() and photo_path.is_file():
                        with photo_path.open("rb") as photo_file:
                            sent_msg = await bot.send_photo(
                                chat_id=chat_id,
                                photo=photo_file,
                                caption=final_text or None,
                                parse_mode=job.parse_mode,
                                **extra_kwargs,
                            )
                    else:
                        sent_msg = await bot.send_photo(
                            chat_id=chat_id,
                            photo=job.photo,
                            caption=final_text or None,
                            parse_mode=job.parse_mode,
                            **extra_kwargs,
                        )
                elif job.document:
                    doc_path = Path(job.document)
                    if doc_path.exists() and doc_path.is_file():
                        with doc_path.open("rb") as doc_file:
                            sent_msg = await bot.send_document(
                                chat_id=chat_id,
                                document=doc_file,
                                caption=final_text or None,
                                parse_mode=job.parse_mode,
                                **extra_kwargs,
                            )
                    else:
                        sent_msg = await bot.send_document(
                            chat_id=chat_id,
                            document=job.document,
                            caption=final_text or None,
                            parse_mode=job.parse_mode,
                            **extra_kwargs,
                        )
                else:
                    sent_msg = await bot.send_message(
                        chat_id=chat_id,
                        text=final_text,
                        parse_mode=job.parse_mode,
                        **extra_kwargs,
                    )
                err_msg = None
                break
            except RetryAfter as exc:
                err_msg = str(exc)
                if attempt + 1 < attempts:
                    wait_sec = min(float(getattr(exc, "retry_after", retry_delay)), 5.0)
                    await asyncio.sleep(max(0.0, wait_sec))
                else:
                    logger.error("Gagal mengirim job '%s' ke chat_id=%s (rate-limit): %s", job.id, chat_id, exc)
            except TelegramError as exc:
                err_msg = str(exc)
                if attempt + 1 < attempts:
                    await asyncio.sleep(max(0.0, retry_delay))
                else:
                    logger.error("Gagal mengirim job '%s' ke chat_id=%s: %s", job.id, chat_id, exc)

        if err_msg is None:
            success += 1
            logger.info("Job '%s' terkirim ke chat_id=%s", job.id, chat_id)

            if job.auto_delete_prev and runtime_state is not None and sent_msg is not None:
                sent_mid = getattr(sent_msg, "message_id", None)
                if isinstance(sent_mid, int):
                    actual_cid = getattr(getattr(sent_msg, "chat", None), "id", None) or _normalize_chat_id(chat_id)
                    job_prev_map = runtime_state.get("last_messages", {}).get(job.id, {})
                    prev_candidates: list[int] = []
                    for k in (str(chat_id), str(actual_cid)):
                        raw_prev = job_prev_map.get(k)
                        if isinstance(raw_prev, int):
                            prev_candidates.append(raw_prev)
                        elif isinstance(raw_prev, str) and raw_prev.strip().isdigit():
                            prev_candidates.append(int(raw_prev.strip()))
                    for prev_mid in dict.fromkeys(prev_candidates):
                        if prev_mid != sent_mid:
                            await _safe_delete_message(bot, actual_cid, prev_mid)
                    pending_last_messages[str(chat_id)] = sent_mid
                    if str(actual_cid) != str(chat_id):
                        pending_last_messages[str(actual_cid)] = sent_mid

            # Cek apakah Telegram me-strip sebagian tg://user?id= (biasanya karena user tanpa @username & privasi/belum /start)
            remaining_id_links = len(
                [uid for uid in numeric_uids if uid not in uid_usernames]
            )
            if remaining_id_links > 0 and sent_msg is not None:
                raw_entities = (
                    getattr(sent_msg, "caption_entities", None)
                    if (job.photo or job.document)
                    else getattr(sent_msg, "entities", None)
                )
                if isinstance(raw_entities, (list, tuple)):
                    active_text_mentions = sum(1 for e in raw_entities if getattr(e, "type", "") == "text_mention")
                    if active_text_mentions < remaining_id_links:
                        stripped = remaining_id_links - active_text_mentions
                        warn_msg = (
                            f"{stripped} user tanpa @username tidak ter-mention oleh Telegram "
                            "(minta user tersebut pasang @username Telegram atau klik /start ke bot)."
                        )
                        logger.warning("Mention stripped [%s -> %s]: %s", job.id, chat_id, warn_msg)
                        if diagnostics is not None and warn_msg not in diagnostics:
                            diagnostics.append(warn_msg)
        else:
            failed += 1
            failures.append((chat_id, err_msg))

        if config is not None:
            append_delivery_history(
                config.resolved_history_file,
                {
                    "timestamp": now.strftime("%d/%m %H:%M:%S %Z"),
                    "job_id": job.id,
                    "job_name": job.name,
                    "chat_id": str(chat_id),
                    "status": "ok" if err_msg is None else "failed",
                    "error": err_msg,
                },
            )

        await asyncio.sleep(0.05)

    if pending_last_messages and config is not None:
        async with _get_loop_lock(_STATE_FILE_LOCKS):
            fresh_state = load_runtime_state(config.resolved_state_file)
            fresh_state.setdefault("last_messages", {}).setdefault(job.id, {}).update(pending_last_messages)
            save_runtime_state(config.resolved_state_file, fresh_state)

    if failures and config is not None and not ignore_window:
        await _notify_admins_delivery_failure(bot, config, job, failures)

    return success, failed


def register_jobs(
    scheduler: AsyncIOScheduler,
    bot: Bot | None,
    jobs: list[ScheduleJob],
    config: BotConfig,
    saved_targets: dict[str, dict[str, str]] | None = None,
    tag_presets: dict[str, list[str]] | None = None,
) -> int:
    """Daftarkan ulang semua jadwal aktif ke scheduler."""
    scheduler.remove_all_jobs()
    active_count = 0
    now = datetime.now(config.tzinfo)

    for job in jobs:
        if not job.enabled:
            logger.info("Melewati jadwal nonaktif/dijeda: %s (%s)", job.id, job.name)
            continue

        trigger = build_trigger(job, config.tzinfo)
        if job.trigger == "date":
            next_fire = trigger.get_next_fire_time(None, now)
            if next_fire is None or next_fire <= now:
                logger.info("Melewati jadwal tanggal yang sudah lewat: %s (%s)", job.id, job.run_at)
                continue

        scheduler.add_job(
            send_scheduled_message,
            trigger=trigger,
            args=[bot, job, saved_targets, tag_presets, config, False],
            id=job.id,
            name=job.name,
            replace_existing=True,
            misfire_grace_time=60,
        )
        active_count += 1
        logger.info("Terjadwal: [%s] %s (%s)", job.id, job.name, trigger)

    return active_count


def get_all_admin_ids(config: BotConfig, bot_data: dict[str, Any] | None = None) -> set[int]:
    """Gabungkan Owner (ADMIN_IDS dari env) + admin tambahan dari admins.json."""
    extra: set[int] = set()
    if bot_data is not None:
        extra = set(bot_data.get("extra_admins", set()))
    return set(config.admin_ids) | extra


def is_admin(update: Update, config: BotConfig, bot_data: dict[str, Any] | None = None) -> bool:
    """Cek apakah pengirim adalah admin (jika belum ada admin sama sekali, semua diizinkan)."""
    all_admins = get_all_admin_ids(config, bot_data)
    if not all_admins:
        return True
    user = update.effective_user
    return bool(user and user.id in all_admins)


AVAILABLE_TECH_DIVISIONS = ("ASSURANCE", "MAINTENANCE", "PROVISIONING")


def normalize_tech_sto(raw: str) -> str:
    val = str(raw or "").strip().upper()
    return val if val in AVAILABLE_STOS else ""


def normalize_tech_division(raw: str) -> str:
    val = str(raw or "").strip().upper()
    aliases = {
        "ASSUR": "ASSURANCE",
        "ASSURANCE": "ASSURANCE",
        " gangguan": "ASSURANCE",
        "GANGGUAN": "ASSURANCE",
        "MT": "MAINTENANCE",
        "MAINT": "MAINTENANCE",
        "MAINTENANCE": "MAINTENANCE",
        "PROV": "PROVISIONING",
        "PROVI": "PROVISIONING",
        "PROVISIONING": "PROVISIONING",
    }
    return aliases.get(val, "")


def load_tech_users(state_dir: Path) -> dict[str, dict[str, str]]:
    """Muat daftar teknisi terverifikasi (akses terbatas) lengkap dengan STO & Divisi."""
    path = state_dir / "tech_access.json"
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            return {
                str(k).strip(): {
                    "name": str(v.get("name") or "").strip(),
                    "nik": str(v.get("nik") or "").strip(),
                    "sto": normalize_tech_sto(str(v.get("sto") or "")) or str(v.get("sto") or "").strip().upper(),
                    "division": normalize_tech_division(str(v.get("division") or "")) or str(v.get("division") or "").strip().upper(),
                    "username": str(v.get("username") or "").strip(),
                    "approved_at": str(v.get("approved_at") or "").strip(),
                }
                for k, v in loaded.items()
                if isinstance(v, dict) and str(k).strip().lstrip("-").isdigit()
            }
    except Exception:
        pass
    return {}


def save_tech_users(state_dir: Path, data: dict[str, dict[str, str]]) -> None:
    path = state_dir / "tech_access.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("Gagal menyimpan tech_access.json: %s", exc)


def load_tech_pending(state_dir: Path) -> dict[str, dict[str, str]]:
    """Muat daftar pengajuan verifikasi teknisi yang menunggu persetujuan admin."""
    path = state_dir / "tech_pending.json"
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            return {
                str(k).strip(): {
                    "name": str(v.get("name") or "").strip(),
                    "nik": str(v.get("nik") or "").strip(),
                    "sto": str(v.get("sto") or "").strip().upper(),
                    "division": str(v.get("division") or "").strip().upper(),
                    "username": str(v.get("username") or "").strip(),
                    "requested_at": str(v.get("requested_at") or "").strip(),
                }
                for k, v in loaded.items()
                if isinstance(v, dict) and str(k).strip().lstrip("-").isdigit()
            }
    except Exception:
        pass
    return {}


def save_tech_pending(state_dir: Path, data: dict[str, dict[str, str]]) -> None:
    path = state_dir / "tech_pending.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("Gagal menyimpan tech_pending.json: %s", exc)


def load_lensa_tech_cache(state_dir: Path) -> list[dict[str, str]]:
    """Muat cache daftar teknisi Lensa Ops (value=NIK, label=Nama - NIK [STO/DIV])."""
    path = state_dir / "lensa_tech_cache.json"
    if not path.exists():
        return []
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, list):
            return [
                {"value": str(x.get("value") or "").strip(), "label": str(x.get("label") or "").strip()}
                for x in loaded
                if isinstance(x, dict) and (x.get("value") or x.get("label"))
            ]
    except Exception:
        pass
    return []


def save_lensa_tech_cache(state_dir: Path, techs: list[dict[str, str]]) -> None:
    """Gabungkan & simpan daftar teknisi Lensa Ops ke cache lokal."""
    if not techs:
        return
    existing = load_lensa_tech_cache(state_dir)
    merged: dict[str, dict[str, str]] = {}
    for item in existing + techs:
        val = str(item.get("value") or "").strip()
        lbl = str(item.get("label") or val).strip()
        key = val or lbl.lower()
        if key:
            merged[key] = {"value": val, "label": lbl}
    path = state_dir / "lensa_tech_cache.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(list(merged.values()), ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("Gagal menyimpan lensa_tech_cache.json: %s", exc)


def parse_lensa_tech_label(item: dict[str, str]) -> dict[str, str]:
    """Ekstrak nama, NIK, STO, dan divisi dari label teknisi Lensa Ops."""
    val = str(item.get("value") or "").strip()
    lbl = str(item.get("label") or val).strip()
    sto = ""
    div = ""
    core = lbl
    br_m = re.search(r"\[([^\]]+)\]\s*$", lbl)
    if br_m:
        core = lbl[: br_m.start()].strip()
        parts = [p.strip().upper() for p in re.split(r"[/,;|\s]+", br_m.group(1)) if p.strip()]
        for p in parts:
            if not sto and p in AVAILABLE_STOS:
                sto = p
            if not div:
                nd = normalize_tech_division(p)
                if nd:
                    div = nd
    name_part = core
    nik_part = val
    if " - " in core:
        left, right = core.rsplit(" - ", 1)
        if right.strip():
            name_part = left.strip()
            if not nik_part:
                nik_part = right.strip()
    return {
        "name": name_part.strip() or lbl,
        "nik": nik_part.strip(),
        "sto": sto,
        "division": div,
        "label": lbl,
    }


def _norm_name_tokens(text: str) -> str:
    return re.sub(r"[^a-z0-9\s]", " ", str(text or "").lower()).strip()


def match_lensa_technician(
    query_name: str,
    state_dir: Path,
    bot_data: dict[str, Any] | None = None,
    *,
    nik_hint: str = "",
    limit: int = 5,
) -> list[dict[str, str]]:
    """Cari kandidat teknisi di cache Lensa Ops dengan fuzzy matching untuk mengatasi typo."""
    pool: list[dict[str, str]] = list(load_lensa_tech_cache(state_dir))
    if bot_data:
        for sess in (bot_data.get("ops_pending") or {}).values():
            if isinstance(sess, dict):
                pool.extend(sess.get("all_technicians") or sess.get("technicians") or [])
    seen_keys: set[str] = set()
    parsed: list[dict[str, str]] = []
    for item in pool:
        if not isinstance(item, dict):
            continue
        p = parse_lensa_tech_label(item)
        key = p["nik"] or p["name"].lower()
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)
        parsed.append(p)

    clean_nik = str(nik_hint or "").strip()
    if clean_nik:
        exact_nik = [p for p in parsed if p["nik"] == clean_nik]
        if exact_nik:
            return exact_nik[:limit]

    q_norm = " ".join(_norm_name_tokens(query_name).split())
    if not q_norm:
        return []

    scored: list[tuple[float, dict[str, str]]] = []
    q_tokens = q_norm.split()
    for p in parsed:
        c_norm = " ".join(_norm_name_tokens(p["name"]).split())
        if not c_norm:
            continue
        if q_norm == c_norm:
            score = 1.0
        elif q_norm in c_norm or c_norm in q_norm:
            score = 0.92
        else:
            full_ratio = difflib.SequenceMatcher(None, q_norm, c_norm).ratio()
            c_tokens = c_norm.split()
            tok_scores = [
                max((difflib.SequenceMatcher(None, qt, ct).ratio() for ct in c_tokens), default=0.0)
                for qt in q_tokens
            ]
            tok_avg = sum(tok_scores) / len(tok_scores) if tok_scores else 0.0
            score = max(full_ratio, tok_avg * 0.95)
        if score >= 0.58:
            scored.append((score, p))

    scored.sort(key=lambda x: (-x[0], x[1]["name"]))
    return [item for _, item in scored[:limit]]


def get_tech_user(update: Update, config: BotConfig) -> dict[str, str] | None:
    user = update.effective_user
    if not user:
        return None
    techs = load_tech_users(config.schedules_file.parent)
    return techs.get(str(user.id))


def get_tech_commands(division: str = "") -> list[BotCommand]:
    """Daftar command Telegram sederhana khusus teknisi sesuai divisinya."""
    div = str(division or "").strip().upper()
    is_prov = div == "PROVISIONING"
    assign_desc = "Assign WO / AO / SC (Lensa Ops)" if is_prov else "Assign INC (Lensa Ops)"
    cek_desc = "Cek status WO / AO / SC (Lensa Ops)" if is_prov else "Cek status tiket INC (Lensa Ops)"
    return [
        BotCommand("menu", "Buka menu teknisi"),
        BotCommand("assign", assign_desc),
        BotCommand("cek", cek_desc),
        BotCommand("ukuront", "Ukur / Restart ONT via I-Booster"),
        BotCommand("cancel", "Batalkan proses saat ini"),
    ]


def _is_tech_chat(chat_id: int, config: BotConfig, bot_data: dict[str, Any] | None = None) -> bool:
    return (int(chat_id) not in get_all_admin_ids(config, bot_data)) and (
        str(chat_id) in load_tech_users(config.schedules_file.parent)
    )


def is_tech_allowed(update: Update, config: BotConfig, bot_data: dict[str, Any] | None = None) -> bool:
    return is_admin(update, config, bot_data) or (get_tech_user(update, config) is not None)


def _tech_otp_linked(update: Update, config: BotConfig) -> bool:
    user = update.effective_user
    if not user:
        return False
    return str(user.id) in load_tech_otp_sessions(config.schedules_file.parent)


def build_tech_menu_keyboard(tech_info: dict[str, str] | None = None, *, otp_linked: bool = False) -> InlineKeyboardMarkup:
    """Menu terkunci khusus Teknisi (Assurance/Maintenance -> Assign INC; Provisioning -> Assign WO/AO/SC)."""
    div = str((tech_info or {}).get("division") or "").upper()
    is_prov = div == "PROVISIONING"
    assign_btn = (
        InlineKeyboardButton("👷 Assign WO / AO / SC (Lensa Ops)", callback_data="ops:assign:prov")
        if is_prov
        else InlineKeyboardButton("👷 Assign INC (Lensa Ops)", callback_data="ops:assign:assur")
    )
    cek_btn = (
        InlineKeyboardButton("🔍 Cek Status Order (WO/AO/SC)", callback_data="ops:status:prov")
        if is_prov
        else InlineKeyboardButton("🔍 Cek Status Tiket (INC)", callback_data="ops:status:assur")
    )
    otp_btn = (
        InlineKeyboardButton("🔌 Putuskan Auto-OTP (Aktif)", callback_data="tech:otpunlink")
        if otp_linked
        else InlineKeyboardButton("🔗 Hubungkan Auto-OTP", callback_data="tech:otplink")
    )
    return InlineKeyboardMarkup(
        [
            [assign_btn],
            [cek_btn],
            [InlineKeyboardButton("📶 Ukur / Restart ONT", callback_data="prov:ont:ukur")],
            [otp_btn],
        ]
    )


def format_otp_menu(state_dir: Path, known_groups: dict[str, dict[str, str]]) -> tuple[str, InlineKeyboardMarkup]:
    cfg = load_otp_config(state_dir)
    techs = load_tech_users(state_dir)
    linked_sessions = load_tech_otp_sessions(state_dir)
    enabled = bool(cfg.get("enabled", True))
    src_mode = str(cfg.get("source_mode") or "dns_only")
    dm_on = bool(cfg.get("send_to_tech_dm", True))
    bcast_on = bool(cfg.get("broadcast_all_techs", True))
    adm_on = bool(cfg.get("send_to_admins", True))
    targets = [str(c) for c in (cfg.get("target_chat_ids") or [])]
    recent = cfg.get("recent") or []

    linked_names = [
        f"🟢 {html.escape(str((techs.get(u) or {}).get('name') or u))}"
        for u in sorted(linked_sessions.keys())
    ]
    lines = [
        "<b>🔐 Auto OTP Teknisi (Auto-Forward seperti TeleFeed)</b>\n",
        f"• Status Listener: {'🟢 <b>AKTIF</b>' if enabled else '🔴 <b>NONAKTIF</b>'}",
        f"• Sumber Bot: <b>{'@d_n_s_bot saja' if src_mode == 'dns_only' else 'Semua Bot Telegram'}</b>",
        f"• Sesi Teknisi Terhubung ({len(linked_sessions)}): {', '.join(linked_names) if linked_names else '<i>belum ada</i>'}",
        f"• Kirim ke DM Teknisi (auto-match): {'✅ ON' if dm_on else '❌ OFF'}",
        f"• Broadcast Semua Teknisi (jika tanpa nama): {'✅ ON' if bcast_on else '❌ OFF'}",
        f"• Kirim ke Admin: {'✅ ON' if adm_on else '❌ OFF'}",
    ]
    if targets:
        tgt_names = []
        for c in targets:
            lbl = (known_groups.get(c) or {}).get("title") or (techs.get(c) or {}).get("name") or "Chat"
            tgt_names.append(f"<code>{html.escape(c)}</code> ({html.escape(str(lbl))})")
        lines.append(f"• Tujuan Tambahan ({len(targets)}): {', '.join(tgt_names)}")
    else:
        lines.append("• Tujuan Tambahan: <i>(belum dipilih)</i>")

    if recent:
        lines.append("\n<b>📜 5 OTP Terakhir:</b>")
        for r in recent[:5]:
            lines.append(
                f"• <code>{html.escape(str(r.get('time') or '-'))}</code> | "
                f"🤖 {html.escape(str(r.get('bot') or '-'))} | "
                f"👷 {html.escape(str(r.get('tech') or '-'))} | "
                f"🔑 <code>{html.escape(str(r.get('code') or '-'))}</code>"
            )
    else:
        lines.append("\n<i>Belum ada OTP yang diteruskan.</i>")

    buttons: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("🔴 Matikan Auto OTP" if enabled else "🟢 Aktifkan Auto OTP", callback_data="otp:toggle"),
            InlineKeyboardButton(
                "🎯 Sumber: @d_n_s_bot" if src_mode == "dns_only" else "🎯 Sumber: Semua Bot",
                callback_data="otp:togglesrc",
            ),
        ],
        [
            InlineKeyboardButton(f"👷 DM Teknisi: {'ON' if dm_on else 'OFF'}", callback_data="otp:toggledm"),
            InlineKeyboardButton(f"📢 Semua Teknisi: {'ON' if bcast_on else 'OFF'}", callback_data="otp:togglebcast"),
        ],
        [InlineKeyboardButton(f"👑 Kirim ke Admin: {'ON' if adm_on else 'OFF'}", callback_data="otp:toggleadm")],
    ]
    # Tampilkan SEMUA grup & channel (tanpa batas 8)
    group_items = [
        (cid_str, ginfo)
        for cid_str, ginfo in sorted(known_groups.items(), key=lambda kv: (kv[1].get("title") or "").lower())
        if str(ginfo.get("type") or "") in ("group", "supergroup", "channel")
    ]
    for cid_str, ginfo in group_items:
        mark = "✅" if cid_str in targets else "⬜"
        gtitle = str(ginfo.get("title") or cid_str)[:28]
        buttons.append([InlineKeyboardButton(f"{mark} Grup: {gtitle}", callback_data=f"otp:grp:{cid_str}")])

    # Tampilkan SEMUA teknisi terdaftar (2 tombol per baris agar rapi)
    tech_btns: list[InlineKeyboardButton] = []
    for uid_str, tinfo in sorted(techs.items(), key=lambda kv: (kv[1].get("name") or "").lower()):
        mark = "✅" if uid_str in targets else "⬜"
        tname = str(tinfo.get("name") or uid_str)[:18]
        tech_btns.append(InlineKeyboardButton(f"{mark} 👷 {tname}", callback_data=f"otp:grp:{uid_str}"))
    for i in range(0, len(tech_btns), 2):
        buttons.append(tech_btns[i : i + 2])

    if targets:
        buttons.append([InlineKeyboardButton("🗑️ Hapus Semua Tujuan Tambahan", callback_data="otp:cleargroups")])
    buttons.append(
        [
            InlineKeyboardButton("⬅️ Kembali ke Setting", callback_data="menu:setting"),
            InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
        ]
    )
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def format_techs_menu(state_dir: Path) -> tuple[str, InlineKeyboardMarkup]:
    techs = load_tech_users(state_dir)
    pending = load_tech_pending(state_dir)
    lines = [
        "<b>👷 Database &amp; Kelola Teknisi</b>\n",
        "Teknisi terverifikasi hanya bisa membuka 2 menu: <b>Assign INC</b> (terkunci ke profil) &amp; <b>Ukur / Restart ONT</b>.\n",
    ]
    buttons: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("➕ Tambah Teknisi Manual", callback_data="tech:add")]
    ]
    if pending:
        lines.append(f"<b>⏳ Menunggu Verifikasi Admin ({len(pending)}):</b>")
        for uid, pinfo in sorted(pending.items()):
            nm = pinfo.get("name") or "-"
            nk = pinfo.get("nik") or "-"
            st = pinfo.get("sto") or "-"
            dv = pinfo.get("division") or "-"
            lines.append(
                f"• <code>{html.escape(uid)}</code> — <b>{html.escape(nm)}</b> | {html.escape(nk)} | <b>{html.escape(st)}</b> | {html.escape(dv)}"
            )
            buttons.append(
                [
                    InlineKeyboardButton(f"✅ Setujui {nm[:14]}", callback_data=f"tech:approve:{uid}"),
                    InlineKeyboardButton(f"❌ Tolak {nm[:14]}", callback_data=f"tech:reject:{uid}"),
                ]
            )
        lines.append("")

    if techs:
        lines.append(f"<b>✅ Teknisi Terverifikasi ({len(techs)}):</b>")
        grouped: dict[str, dict[str, list[tuple[str, dict[str, str]]]]] = {}
        for uid, info in sorted(techs.items(), key=lambda item: (item[1].get("sto") or "ZZZ", item[1].get("division") or "ZZZ", item[1].get("name") or "")):
            st = info.get("sto") or "Belum Diatur"
            dv = info.get("division") or "Umum"
            grouped.setdefault(st, {}).setdefault(dv, []).append((uid, info))
        for st, div_map in grouped.items():
            st_count = sum(len(v) for v in div_map.values())
            lines.append(f"\n🏢 <b>STO {html.escape(st)}</b> ({st_count})")
            for dv, items in div_map.items():
                lines.append(f"  📂 <i>{html.escape(dv)}</i>")
                for uid, info in items:
                    nm = info.get("name") or "-"
                    nk = info.get("nik") or "-"
                    lines.append(f"  • <b>{html.escape(nm)}</b> ({html.escape(nk)}) — <code>{html.escape(uid)}</code>")
                    buttons.append([InlineKeyboardButton(f"🗑️ Hapus {nm[:16]} ({st}/{dv[:5]})", callback_data=f"tech:del:{uid}")])
    else:
        lines.append("<i>Belum ada teknisi terdaftar.</i>")
    buttons.append(
        [
            InlineKeyboardButton("⬅️ Kembali ke Setting", callback_data="menu:setting"),
            InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
        ]
    )
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


async def deny_access(update: Update, *, allow_register: bool = True, state_dir: Path | None = None) -> None:
    """Kirim pesan penolakan akses untuk non-admin beserta tombol daftar teknisi."""
    user = update.effective_user
    uid = user.id if user else "N/A"
    pending_info = load_tech_pending(state_dir).get(str(uid)) if (state_dir and user) else None
    if pending_info:
        msg = (
            "⏳ <b>Verifikasi Anda Sedang Menunggu Persetujuan Admin.</b>\n\n"
            f"• Nama: <b>{html.escape(pending_info.get('name') or '-')}</b>\n"
            f"• NIK: <code>{html.escape(pending_info.get('nik') or '-')}</code>\n"
            f"• STO: <b>{html.escape(pending_info.get('sto') or '-')}</b>\n"
            f"• Divisi: <b>{html.escape(pending_info.get('division') or '-')}</b>\n"
            f"• User ID: <code>{uid}</code>"
        )
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Ubah / Daftar Ulang", callback_data="techreg:start")]])
    else:
        msg = (
            "⛔ <b>Akses belum terdaftar.</b>\n"
            "Jika Anda teknisi Assurance / Maintenance / Provisioning, silakan ajukan verifikasi diri agar akses menu teknisi diaktifkan.\n\n"
            f"User ID kamu: <code>{uid}</code>"
        )
        kb = (
            InlineKeyboardMarkup([[InlineKeyboardButton("📝 Daftar / Verifikasi Teknisi", callback_data="techreg:start")]])
            if allow_register
            else None
        )
    if update.callback_query:
        await update.callback_query.answer("Akses ditolak / belum terverifikasi.", show_alert=True)
    elif update.message:
        await update.message.reply_html(msg, reply_markup=kb)


def format_admins_menu(config: BotConfig, extra_admins: set[int]) -> tuple[str, InlineKeyboardMarkup]:
    """Susun tampilan menu Kelola Admin."""
    lines = ["<b>👑 Kelola Admin Bot</b>\n"]
    if config.admin_ids:
        lines.append("<b>Owner (dari ADMIN_IDS):</b>")
        for uid in sorted(config.admin_ids):
            lines.append(f"• 👑 <code>{uid}</code> <i>(permanen)</i>")
    else:
        lines.append("⚠️ <i>ADMIN_IDS di env masih kosong.</i>")

    lines.append("")
    if extra_admins:
        lines.append("<b>Admin Tambahan:</b>")
        for uid in sorted(extra_admins):
            lines.append(f"• 👤 <code>{uid}</code>")
    else:
        lines.append("<i>Belum ada admin tambahan.</i>")

    if not config.admin_ids and not extra_admins:
        lines.append("\n⚠️ <b>Mode Terbuka:</b> Tambahkan minimal 1 admin agar bot terkunci hanya untuk admin!")

    buttons: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("➕ Tambah Admin (User ID)", callback_data="admin:add")]
    ]
    for uid in sorted(extra_admins):
        if uid not in config.admin_ids:
            buttons.append([InlineKeyboardButton(f"🗑️ Hapus Admin {uid}", callback_data=f"admin:del:{uid}")])
    buttons.append([InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data="menu:home")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def format_main_menu_text(update: Update, config: BotConfig, active_count: int) -> str:
    chat = update.effective_chat
    chat_id = chat.id if chat else "N/A"
    now_str = datetime.now(config.tzinfo).strftime("%Y-%m-%d %H:%M:%S %Z")
    return (
        "<b>🤖 Menu Utama — Telegram AutoSender</b>\n\n"
        f"🕒 Waktu realtime: <code>{now_str}</code>\n"
        f"🆔 Chat ID ini: <code>{chat_id}</code>\n"
        f"📅 Jadwal aktif: <b>{active_count}</b>\n\n"
        "Pilih menu di bawah ini:"
    )


def purge_expired_date_jobs(
    jobs: list[ScheduleJob],
    tz: Any,
    now: datetime | None = None,
) -> tuple[list[ScheduleJob], list[ScheduleJob]]:
    """Pisahkan jadwal sekali kirim (date) yang waktunya sudah lewat."""
    current = now or datetime.now(tz)
    kept: list[ScheduleJob] = []
    removed: list[ScheduleJob] = []
    for job in jobs:
        if job.trigger == "date" and job.run_at:
            try:
                if parse_run_at(job.run_at, tz) <= current:
                    removed.append(job)
                    continue
            except ValueError:
                pass
        kept.append(job)
    return kept, removed


def duplicate_schedule_job(context: ContextTypes.DEFAULT_TYPE, source_job_id: str) -> ScheduleJob | None:
    """Duplikat jadwal yang sudah ada dalam 1 klik (status awal dijeda agar aman diedit dulu)."""
    config: BotConfig = context.bot_data["config"]
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    source = next((j for j in jobs if j.id == source_job_id), None)
    if not source:
        return None

    existing_ids = {j.id for j in jobs}
    base_id = f"{source.id}_copy"
    new_id = base_id
    counter = 2
    while new_id in existing_ids:
        new_id = f"{base_id}{counter}"
        counter += 1

    cloned = ScheduleJob(
        id=new_id,
        name=f"{source.name[:24]} (Salinan)",
        trigger=source.trigger,
        chat_ids=list(source.chat_ids),
        message=source.message,
        enabled=False,
        parse_mode=source.parse_mode,
        photo=source.photo,
        document=source.document,
        thread_id=source.thread_id,
        auto_delete_prev=source.auto_delete_prev,
        require_ack=source.require_ack,
        mentions=list(source.mentions),
        active_hours=source.active_hours,
        active_days=list(source.active_days) if source.active_days else None,
        division=source.division,
        run_at=source.run_at,
        cron=source.cron,
        seconds=source.seconds,
        minutes=source.minutes,
        hours=source.hours,
        days=source.days,
    )
    cloned.validate()
    jobs.append(cloned)
    save_schedules(config.schedules_file, jobs)

    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    register_jobs(
        scheduler,
        context.bot,
        jobs,
        config,
        context.bot_data.get("known_groups"),
        context.bot_data.get("tag_presets"),
    )
    context.bot_data["jobs"] = jobs
    return cloned


def _job_message_preview(job: ScheduleJob, max_len: int = 60) -> str:
    """Ambil cuplikan singkat isi pesan/media sebuah jadwal sebagai penanda di daftar."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", job.message or ""))
    plain = re.sub(r"\s+", " ", plain).strip()
    prefix = "🖼️ " if job.photo else ("📎 " if job.document else "")
    if not plain:
        if job.photo:
            return "🖼️ Foto"
        if job.document:
            return "📎 Dokumen"
        return "(tanpa pesan)"
    text = f"{prefix}{plain}"
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def format_jobs_list_and_keyboard(
    scheduler: AsyncIOScheduler,
    jobs: list[ScheduleJob] | None = None,
    division: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Susun teks daftar jadwal (aktif & dijeda) beserta tombol Edit, Tes, & Hapus, opsional difilter per divisi."""
    scheduled_map = {ap_job.id: ap_job for ap_job in scheduler.get_jobs()}
    all_jobs = jobs if jobs is not None else []
    div_key = division.strip().lower() if division else None
    div_label = DIVISION_LABELS.get(div_key, div_key.title()) if div_key else None
    if div_key:
        display_jobs = [j for j in all_jobs if (j.division or "").strip().lower() == div_key]
    else:
        display_jobs = all_jobs

    back_cb = f"menu:{div_key}" if div_key in DIVISION_LABELS else "menu:home"
    back_text = f"⬅️ Kembali ke {div_label}" if div_label else "⬅️ Kembali ke Menu Utama"

    if not display_jobs and (div_key or not scheduled_map):
        empty_msg = (
            f"Belum ada jadwal tersimpan untuk divisi <b>{div_label}</b>.\n"
            "Klik <b>✨ Custom Pesan &amp; Atur Waktu</b> untuk menambahkan."
            if div_label
            else "Belum ada jadwal tersimpan.\nKlik <b>✨ Custom Pesan &amp; Atur Waktu</b> untuk menambahkan."
        )
        return (
            empty_msg,
            InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("✨ Custom Pesan & Atur Waktu", callback_data="menu:custom")],
                    [InlineKeyboardButton(back_text, callback_data=back_cb)],
                ]
            ),
        )

    header = f"<b>📋 Daftar Jadwal — {div_label}:</b>\n" if div_label else "<b>📋 Semua Daftar Jadwal:</b>\n"
    lines = [header]
    buttons: list[list[InlineKeyboardButton]] = []
    expired_count = 0

    if display_jobs:
        for idx, job in enumerate(display_jobs, start=1):
            ap_job = scheduled_map.get(job.id)
            if not job.enabled:
                status_icon = "⏸️"
                next_run = "Dijeda (Pause)"
            elif ap_job and ap_job.next_run_time:
                status_icon = "🟢"
                next_run = ap_job.next_run_time.strftime("%Y-%m-%d %H:%M:%S %Z")
            else:
                status_icon = "⚪"
                next_run = "Sudah lewat"
                if job.trigger == "date":
                    expired_count += 1

            win_str = ""
            if job.active_hours or job.active_days:
                win_str = f"\n  🕒 Jam aktif: <code>{format_active_window(job.active_hours, job.active_days)}</code>"
            div_badge = f" [{DIVISION_LABELS[job.division]}]" if (not div_key and job.division in DIVISION_LABELS) else ""
            msg_preview = _job_message_preview(job, max_len=65)
            btn_preview = _job_message_preview(job, max_len=14)

            lines.append(
                f"{idx}. {status_icon} <b>{html.escape(job.name)}</b>{div_badge} (<code>{job.id}</code>)\n"
                f"  💬 <i>{html.escape(msg_preview)}</i>\n"
                f"  ⏰ Berikutnya: <code>{next_run}</code>{win_str}"
            )
            buttons.append(
                [
                    InlineKeyboardButton(f"⚙️ #{idx} {btn_preview}", callback_data=f"editpick:{job.id}"),
                    InlineKeyboardButton("👤 Tes Diri", callback_data=f"job:testself:{job.id}"),
                    InlineKeyboardButton("🚀 Tes", callback_data=f"job:test:{job.id}"),
                    InlineKeyboardButton("🗑️ Hapus", callback_data=f"job:del:{job.id}"),
                ]
            )
    else:
        for ap_job in scheduled_map.values():
            next_run = (
                ap_job.next_run_time.strftime("%Y-%m-%d %H:%M:%S %Z")
                if ap_job.next_run_time
                else "-"
            )
            lines.append(
                f"🟢 <b>{html.escape(ap_job.name)}</b> (<code>{ap_job.id}</code>)\n"
                f"  ⏰ Berikutnya: <code>{next_run}</code>"
            )
            buttons.append(
                [
                    InlineKeyboardButton(f"⚙️ Kelola {ap_job.id}", callback_data=f"editpick:{ap_job.id}"),
                    InlineKeyboardButton("👤 Tes Diri", callback_data=f"job:testself:{ap_job.id}"),
                    InlineKeyboardButton("🚀 Tes", callback_data=f"job:test:{ap_job.id}"),
                    InlineKeyboardButton("🗑️ Hapus", callback_data=f"job:del:{ap_job.id}"),
                ]
            )

    if expired_count > 0:
        buttons.append(
            [InlineKeyboardButton(f"🧹 Bersihkan Jadwal Kadaluarsa ({expired_count})", callback_data="job:cleanup")]
        )
    buttons.append([InlineKeyboardButton(back_text, callback_data=back_cb)])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def apply_schedule_spec(job: ScheduleJob, spec: dict[str, Any]) -> None:
    """Terapkan hasil parse_flexible_schedule ke sebuah ScheduleJob."""
    job.trigger = spec["trigger"]
    job.run_at = spec.get("run_at")
    job.cron = spec.get("cron")
    job.days = spec.get("days")
    job.hours = spec.get("hours")
    job.minutes = spec.get("minutes")
    job.seconds = spec.get("seconds")
    if "active_days" in spec:
        job.active_days = spec.get("active_days")
    job.enabled = True
    job.validate()


def save_new_custom_job(
    context: ContextTypes.DEFAULT_TYPE,
    chat_ids: list[int | str],
    spec: dict[str, Any],
    custom_msg: str,
    mentions: list[str] | None = None,
    photo: str | None = None,
    document: str | None = None,
) -> ScheduleJob:
    """Buat, simpan ke schedules.json, dan daftarkan jadwal custom baru."""
    config: BotConfig = context.bot_data["config"]
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    existing_ids = {j.id for j in jobs}

    stamp = datetime.now(config.tzinfo).strftime("%Y%m%d_%H%M")
    base_id = f"custom_{stamp}"
    job_id = base_id
    counter = 2
    while job_id in existing_ids:
        job_id = f"{base_id}_{counter}"
        counter += 1

    active_division = (
        str(context.user_data.get("active_division")).strip().lower()
        if (context.user_data and context.user_data.get("active_division"))
        else None
    )
    if active_division not in DIVISION_LABELS:
        active_division = None

    new_job = ScheduleJob(
        id=job_id,
        name=f"Custom ({spec['label'][:28]})",
        trigger=spec["trigger"],
        run_at=spec.get("run_at"),
        cron=spec.get("cron"),
        days=spec.get("days"),
        hours=spec.get("hours"),
        minutes=spec.get("minutes"),
        seconds=spec.get("seconds"),
        chat_ids=chat_ids,
        message=custom_msg,
        photo=photo,
        document=document,
        mentions=list(mentions or []),
        active_days=spec.get("active_days"),
        division=active_division,
        enabled=True,
        parse_mode="HTML",
    )
    new_job.validate()

    jobs.append(new_job)
    save_schedules(config.schedules_file, jobs)

    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    register_jobs(
        scheduler,
        context.bot,
        jobs,
        config,
        context.bot_data.get("known_groups"),
        context.bot_data.get("tag_presets"),
    )
    context.bot_data["jobs"] = jobs
    return new_job


# ==================== COMMAND HANDLERS ====================


async def cmd_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        tech_info = get_tech_user(update, config)
        if tech_info is not None:
            t_lbl = tech_info.get("name") or (update.effective_user.full_name if update.effective_user else "Teknisi")
            t_nik = tech_info.get("nik") or "-"
            t_sto = tech_info.get("sto") or "-"
            t_div = tech_info.get("division") or "-"
            assign_desc = "Assign WO / AO / SC" if t_div == "PROVISIONING" else "Assign INC"
            sent_t = await update.message.reply_html(
                f"<b>👷 Menu Teknisi — {html.escape(t_lbl)}</b>\n"
                f"🪪 NIK: <code>{html.escape(t_nik)}</code> | 🏢 STO: <b>{html.escape(t_sto)}</b> | 📂 <b>{html.escape(t_div)}</b>\n\n"
                "Akses Anda khusus untuk:\n"
                f"• <b>{assign_desc}</b> (terkunci ke profil &amp; STO Anda)\n"
                "• <b>Ukur / Restart ONT</b>",
                reply_markup=build_tech_menu_keyboard(tech_info, otp_linked=_tech_otp_linked(update, config)),
            )
            if getattr(context, "bot", None) and update.effective_chat and getattr(sent_t, "message_id", None):
                await replace_previous_wo_messages(
                    context.bot,
                    config.schedules_file.parent,
                    f"MAIN_MENU:{update.effective_chat.id}",
                    [{"chat_id": update.effective_chat.id, "message_id": sent_t.message_id}],
                    preserve_message_ids=[update.message.message_id] if getattr(update.message, "message_id", None) else None,
                )
            return
        await deny_access(update, state_dir=config.schedules_file.parent)
        return
    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    text = format_main_menu_text(update, config, len(scheduler.get_jobs()))
    sent_m = await update.message.reply_html(text, reply_markup=build_main_menu_keyboard())
    if getattr(context, "bot", None) and update.effective_chat and getattr(sent_m, "message_id", None):
        await replace_previous_wo_messages(
            context.bot,
            config.schedules_file.parent,
            f"MAIN_MENU:{update.effective_chat.id}",
            [{"chat_id": update.effective_chat.id, "message_id": sent_m.message_id}],
            preserve_message_ids=[update.message.message_id] if getattr(update.message, "message_id", None) else None,
        )


async def cmd_admins(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return
    extra_admins: set[int] = context.bot_data.get("extra_admins", set())
    text, markup = format_admins_menu(config, extra_admins)
    await update.message.reply_html(text, reply_markup=markup)


async def cmd_chatid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return
    user = update.effective_user
    user_id = user.id if user else "N/A"
    thread_id = getattr(update.message, "message_thread_id", None)
    thread_line = f"\n🧵 Topic ID: <code>{thread_id}</code>" if thread_id is not None else ""
    await update.message.reply_html(
        f"🆔 Chat ID: <code>{update.effective_chat.id}</code>\n"
        f"📌 Tipe: <code>{update.effective_chat.type}</code>\n"
        f"👤 User ID: <code>{user_id}</code>{thread_line}",
        reply_markup=build_back_menu_keyboard(),
    )


_TELEGRAM_FORMAT_ENTITY_TYPES = frozenset(
    {
        "bold",
        "italic",
        "underline",
        "strikethrough",
        "spoiler",
        "code",
        "pre",
        "text_link",
        "text_mention",
        "blockquote",
        "expandable_blockquote",
        "custom_emoji",
    }
)


def _extract_formatted_text(
    message: Any,
    *,
    is_caption: bool = False,
    after_separator: str | None = None,
) -> str:
    """Ambil teks/caption sambil mempertahankan formatting native Telegram sebagai HTML."""
    raw_val = str(getattr(message, "caption" if is_caption else "text", None) or "")
    entities = getattr(message, "caption_entities" if is_caption else "entities", None) or ()
    fmt_entities = [e for e in entities if getattr(e, "type", None) in _TELEGRAM_FORMAT_ENTITY_TYPES]
    if fmt_entities:
        use_html = True
        if after_separator is not None:
            sep_idx = raw_val.find(after_separator)
            if sep_idx == -1:
                use_html = False
            else:
                sep_u16 = len(raw_val[:sep_idx].encode("utf-16-le")) // 2
                if any(e.offset <= sep_u16 < e.offset + e.length for e in fmt_entities) or not any(
                    e.offset > sep_u16 for e in fmt_entities
                ):
                    use_html = False
        if use_html:
            html_val = getattr(message, "caption_html" if is_caption else "text_html", None)
            if html_val:
                return str(html_val).strip()
    return raw_val.strip()


async def cmd_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Shortcut cepat: /schedule <waktu bebas> | <pesan custom>."""
    if not update.message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return

    raw_text = _extract_formatted_text(update.message, after_separator="|")
    parts = raw_text.split(None, 1)
    if len(parts) < 2 or "|" not in parts[1]:
        await update.message.reply_html(
            "<b>Format cepat /schedule:</b>\n"
            "<code>/schedule 2026-11-23 15:30 | Pesan custom kamu</code>\n"
            "<code>/schedule +10 menit | Pengingat 10 menit lagi</code>\n"
            "<code>/schedule setiap hari 08:00 | Selamat pagi!</code>\n"
            "<code>/schedule setiap 30 menit | Minum air putih</code>\n\n"
            "Atau klik tombol <b>✨ Custom Pesan &amp; Atur Waktu</b> di /menu!",
            reply_markup=build_main_menu_keyboard(),
        )
        return

    when_raw, custom_msg = parts[1].split("|", 1)
    custom_msg = custom_msg.strip()
    if not custom_msg:
        await update.message.reply_text("Pesan custom tidak boleh kosong.")
        return

    try:
        spec = parse_flexible_schedule(when_raw, config.tzinfo)
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return

    new_job = save_new_custom_job(context, [update.effective_chat.id], spec, custom_msg)
    await update.message.reply_html(
        "<b>✅ Jadwal pesan custom tersimpan!</b>\n\n"
        f"ID: <code>{new_job.id}</code>\n"
        f"⏰ Waktu: <code>{html.escape(spec['label'])}</code>\n"
        f"🎯 Target Chat ID: <code>{update.effective_chat.id}</code>\n"
        f"✉️ Pesan:\n{html.escape(custom_msg)}",
        reply_markup=build_back_menu_keyboard(),
    )


async def cmd_setpesan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Perintah cepat: /setpesan <job_id> | <pesan custom baru>."""
    if not update.message:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return

    raw_text = _extract_formatted_text(update.message, after_separator="|")
    parts = raw_text.split(None, 1)
    if len(parts) < 2 or "|" not in parts[1]:
        await update.message.reply_html(
            "Gunakan format:\n<code>/setpesan &lt;job_id&gt; | Pesan custom baru</code>\n\n"
            "Atau gunakan <b>✨ Custom Pesan &amp; Atur Waktu</b> di /menu.",
            reply_markup=build_main_menu_keyboard(),
        )
        return

    target_id, new_text = parts[1].split("|", 1)
    target_id = target_id.strip()
    new_text = new_text.strip()
    if not new_text:
        await update.message.reply_text("Pesan custom baru tidak boleh kosong.")
        return

    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)
    if not matched:
        await update.message.reply_html(f"Job ID <code>{html.escape(target_id)}</code> tidak ditemukan.")
        return

    matched.message = new_text
    save_schedules(config.schedules_file, jobs)
    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    register_jobs(
        scheduler,
        context.bot,
        jobs,
        config,
        context.bot_data.get("known_groups"),
        context.bot_data.get("tag_presets"),
    )
    context.bot_data["jobs"] = jobs

    await update.message.reply_html(
        f"<b>✅ Pesan untuk <code>{matched.id}</code> berhasil diubah!</b>\n\n"
        f"{html.escape(new_text)}",
        reply_markup=build_back_menu_keyboard(),
    )


async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return

    if not context.args:
        await update.message.reply_html("Gunakan: <code>/delete &lt;job_id&gt;</code>")
        return

    target_id = context.args[0].strip()
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    remaining = [j for j in jobs if j.id != target_id]
    if len(remaining) == len(jobs):
        await update.message.reply_html(f"Job ID <code>{html.escape(target_id)}</code> tidak ditemukan.")
        return

    save_schedules(config.schedules_file, remaining)
    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    register_jobs(
        scheduler,
        context.bot,
        remaining,
        config,
        context.bot_data.get("known_groups"),
        context.bot_data.get("tag_presets"),
    )
    context.bot_data["jobs"] = remaining

    await update.message.reply_html(
        f"🗑️ Jadwal <code>{html.escape(target_id)}</code> berhasil dihapus.",
        reply_markup=build_back_menu_keyboard(),
    )


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return

    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    text, markup = format_jobs_list_and_keyboard(scheduler, context.bot_data.get("jobs", []))
    await update.message.reply_html(text, reply_markup=markup)


async def cmd_test(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return

    if not context.args:
        await update.message.reply_html("Gunakan: <code>/test &lt;job_id&gt;</code>")
        return

    target_id = context.args[0].strip()
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)
    if not matched:
        await update.message.reply_html(f"Job ID <code>{html.escape(target_id)}</code> tidak ditemukan.")
        return

    await update.message.reply_html(f"🚀 Mengirim tes untuk job <code>{matched.id}</code>...")
    diag: list[str] = []
    success, failed = await send_scheduled_message(
        context.bot,
        matched,
        context.bot_data.get("known_groups"),
        context.bot_data.get("tag_presets"),
        config,
        ignore_window=True,
        diagnostics=diag,
    )
    diag_text = ""
    if diag:
        diag_lines = "\n".join(f"• {html.escape(d)}" for d in diag[:5])
        diag_text = f"\n\n⚠️ <b>Catatan Mention:</b>\n{diag_lines}"
    await update.message.reply_html(
        f"Selesai tes <code>{matched.id}</code>: {success} terkirim, {failed} gagal.{diag_text}",
        reply_markup=build_back_menu_keyboard(),
    )


async def cmd_reload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return

    try:
        jobs = load_schedules(config.schedules_file)
        scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
        count = register_jobs(
            scheduler,
            context.bot,
            jobs,
            config,
            context.bot_data.get("known_groups"),
            context.bot_data.get("tag_presets"),
        )
        context.bot_data["jobs"] = jobs
        await update.message.reply_html(
            f"🔄 Berhasil memuat ulang <code>{config.schedules_file}</code>. "
            f"Total jadwal aktif: <b>{count}</b>.",
            reply_markup=build_back_menu_keyboard(),
        )
    except Exception as exc:
        logger.exception("Gagal memuat ulang jadwal")
        await update.message.reply_text(f"Gagal memuat ulang jadwal: {exc}")


# ==================== WIZARD CUSTOM PESAN & ATUR WAKTU ====================


async def wiz_new_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Langkah 1 (Buat Baru): Pilih target grup/chat dari checklist atau ketik manual."""
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()

    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END

    chat = update.effective_chat
    chat_id = chat.id if chat else 0
    context.user_data["wiz"] = {"selected_ids": []}

    known_groups: dict[str, dict[str, str]] = context.bot_data.get("known_groups", {})
    keyboard = build_target_picker_keyboard(chat_id, known_groups, [], prefix="wiztgt")
    hint_groups = (
        f"Tersedia <b>{len(known_groups)} grup</b> siap pilih."
        if known_groups
        else "<i>Belum ada grup terdeteksi (kirim 1 pesan di grup tempat bot berada agar muncul otomatis di sini).</i>"
    )
    await query.edit_message_text(
        "<b>➕ Buat Pesan Custom Baru (1/4) — Pilih Target</b>\n\n"
        f"{hint_groups}\n\n"
        "Centang 1 atau lebih grup/chat di bawah lalu klik <b>✅ Lanjut</b>, "
        "atau langsung <b>ketik Chat ID manual</b> (pisah koma):",
        parse_mode="HTML",
        reply_markup=keyboard,
    )
    return ASK_TARGET


async def wiz_target_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()

    target_id = parse_single_target_id(query.data.split(":", 2)[2])
    wiz = context.user_data.setdefault("wiz", {})
    selected: list[int | str] = list(wiz.get("selected_ids", []))
    if target_id in selected:
        selected.remove(target_id)
    else:
        selected.append(target_id)
    wiz["selected_ids"] = selected

    chat = update.effective_chat
    chat_id = chat.id if chat else 0
    known_groups: dict[str, dict[str, str]] = context.bot_data.get("known_groups", {})
    keyboard = build_target_picker_keyboard(chat_id, known_groups, selected, prefix="wiztgt")
    await query.edit_message_reply_markup(reply_markup=keyboard)
    return ASK_TARGET


async def wiz_target_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    wiz = context.user_data.setdefault("wiz", {})
    selected: list[int | str] = list(wiz.get("selected_ids", []))
    if not selected:
        await query.answer("Pilih minimal 1 grup atau chat terlebih dahulu!", show_alert=True)
        return ASK_TARGET

    await query.answer()
    wiz["chat_ids"] = selected
    context.user_data.pop("time_input_mode", None)
    context.user_data.pop("time_selected_days", None)
    config: BotConfig = context.bot_data["config"]
    text, keyboard = build_flexible_time_prompt(config, "⏰ Atur Waktu Kirim Bebas (2/4)")
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
    return ASK_DATETIME


async def wiz_target_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return ASK_TARGET

    try:
        raw_chat_ids = parse_chat_ids(update.message.text)
    except ValueError as exc:
        await update.message.reply_text(str(exc), reply_markup=build_cancel_keyboard())
        return ASK_TARGET

    resolved_ids: list[int | str] = []
    for cid in raw_chat_ids:
        default_type = "channel" if isinstance(cid, str) else ("group" if cid < 0 else "user")
        final_id, title, rtype, fetched_ok = await resolve_chat_target(context.bot, cid, default_type)
        resolved_ids.append(final_id)
        if fetched_ok or (isinstance(final_id, int) and final_id < 0):
            remember_group(context.bot_data, final_id, title, rtype)

    context.user_data["wiz"] = {"chat_ids": resolved_ids}
    context.user_data.pop("time_input_mode", None)
    context.user_data.pop("time_selected_days", None)
    config: BotConfig = context.bot_data["config"]
    text, keyboard = build_flexible_time_prompt(config, "⏰ Atur Waktu Kirim Bebas (2/4)")
    await update.message.reply_html(text, reply_markup=keyboard)
    return ASK_DATETIME


async def _handle_time_mode_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    base_title: str,
    stay_state: int,
) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()

    mode = query.data.split(":", 2)[2]
    config: BotConfig = context.bot_data["config"]
    if mode == "minute":
        context.user_data["time_input_mode"] = "minute"
        text, keyboard = build_minute_schedule_prompt(base_title)
    elif mode == "hour":
        context.user_data["time_input_mode"] = "hour"
        text, keyboard = build_hour_schedule_prompt(base_title)
    elif mode == "days":
        context.user_data["time_input_mode"] = "days"
        selected_days = list(context.user_data.get("time_selected_days", []))
        text, keyboard = build_day_picker_prompt(base_title, selected_days)
    else:
        context.user_data.pop("time_input_mode", None)
        text, keyboard = build_flexible_time_prompt(config, base_title)

    await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
    return stay_state


async def _handle_time_day_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    base_title: str,
    stay_state: int,
) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END

    action = query.data.split(":", 2)[2]
    selected: list[int] = sorted(set(context.user_data.get("time_selected_days", [])))

    if action == "next":
        if not selected:
            await query.answer("Pilih minimal 1 hari terlebih dahulu!", show_alert=True)
            return stay_state
        await query.answer()
        context.user_data["time_input_mode"] = "days_time"
        text, keyboard = build_day_time_prompt(base_title, selected)
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
        return stay_state

    await query.answer()
    if action.startswith("t:"):
        day_num = int(action.split(":", 1)[1])
        if day_num in selected:
            selected.remove(day_num)
        else:
            selected.append(day_num)
            selected.sort()
    elif action == "p:work":
        selected = [1, 2, 3, 4, 5]
    elif action == "p:weekend":
        selected = [6, 7]
    elif action == "p:all":
        selected = [1, 2, 3, 4, 5, 6, 7]

    context.user_data["time_selected_days"] = selected
    text, keyboard = build_day_picker_prompt(base_title, selected)
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
    return stay_state


def _build_day_apply_expression(raw_apply: str, selected_days: list[int]) -> str:
    days_csv = ",".join(DAY_LABELS[d].lower() for d in sorted(set(selected_days)) if d in DAY_LABELS)
    if not days_csv:
        return raw_apply
    if re.fullmatch(r"\d{1,2}:\d{2}", raw_apply.strip()):
        return f"{days_csv} {raw_apply.strip()}"
    return f"{raw_apply.strip()} {days_csv}"


async def wiz_time_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await _handle_time_mode_menu(update, context, "⏰ Atur Waktu Kirim Bebas (2/4)", ASK_DATETIME)


async def wiz_time_day_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await _handle_time_day_menu(update, context, "⏰ Atur Waktu Kirim Bebas (2/4)", ASK_DATETIME)


async def wiz_time_day_apply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()

    raw_apply = query.data.split(":", 2)[2]
    selected_days: list[int] = list(context.user_data.get("time_selected_days", []))
    expr = _build_day_apply_expression(raw_apply, selected_days)
    config: BotConfig = context.bot_data["config"]
    spec = parse_flexible_schedule(expr, config.tzinfo)
    context.user_data.pop("time_input_mode", None)
    context.user_data.pop("time_selected_days", None)
    context.user_data.setdefault("wiz", {})["spec"] = spec

    await query.edit_message_text(
        "<b>✉️ Input Pesan Custom (3/4)</b>\n\n"
        f"⏰ Waktu dipilih: <code>{html.escape(spec['label'])}</code>\n\n"
        "Silakan ketik isi pesan custom (atau kirim foto/dokumen) yang ingin dikirim otomatis.\n"
        "<i>Tips: dukung <code>@username</code>, <code>@[Nama](UserID)</code>, serta variabel dinamis "
        "<code>{hari}</code>, <code>{tanggal}</code>, <code>{jam}</code>!</i>",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return ASK_MESSAGE


async def wiz_datetime_quick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()

    expr = query.data.split(":", 2)[2]
    config: BotConfig = context.bot_data["config"]
    spec = parse_flexible_schedule(expr, config.tzinfo)
    context.user_data.pop("time_input_mode", None)
    context.user_data.pop("time_selected_days", None)
    context.user_data.setdefault("wiz", {})["spec"] = spec

    await query.edit_message_text(
        "<b>✉️ Input Pesan Custom (3/4)</b>\n\n"
        f"⏰ Waktu dipilih: <code>{html.escape(spec['label'])}</code>\n\n"
        "Silakan ketik isi pesan custom (atau kirim foto/dokumen) yang ingin dikirim otomatis.\n"
        "<i>Tips: dukung <code>@username</code>, <code>@[Nama](UserID)</code>, serta variabel dinamis "
        "<code>{hari}</code>, <code>{tanggal}</code>, <code>{jam}</code>!</i>",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return ASK_MESSAGE


async def wiz_datetime_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return ASK_DATETIME

    config: BotConfig = context.bot_data["config"]
    resolved_input = _resolve_time_text_with_mode(update.message.text, context.user_data)
    try:
        spec = parse_flexible_schedule(resolved_input, config.tzinfo)
    except ValueError as exc:
        await update.message.reply_text(str(exc), reply_markup=build_cancel_keyboard())
        return ASK_DATETIME

    context.user_data.pop("time_input_mode", None)
    context.user_data.pop("time_selected_days", None)
    context.user_data.setdefault("wiz", {})["spec"] = spec
    await update.message.reply_html(
        "<b>✉️ Input Pesan Custom (3/4)</b>\n\n"
        f"⏰ Waktu dipilih: <code>{html.escape(spec['label'])}</code>\n\n"
        "Silakan ketik isi pesan custom yang ingin dikirim otomatis.\n"
        "<i>Tips: boleh langsung tulis <code>@username</code> atau <code>@[Nama](UserID)</code> di dalam pesan!</i>",
        reply_markup=build_cancel_keyboard(),
    )
    return ASK_MESSAGE


async def wiz_message_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return ASK_MESSAGE

    photo_id: str | None = None
    document_id: str | None = None
    if update.message.photo:
        photo_id = update.message.photo[-1].file_id
        custom_msg = _extract_formatted_text(update.message, is_caption=True)
    elif update.message.document:
        document_id = update.message.document.file_id
        custom_msg = _extract_formatted_text(update.message, is_caption=True)
    elif update.message.text:
        custom_msg = _extract_formatted_text(update.message)
    else:
        return ASK_MESSAGE

    if not custom_msg and not photo_id and not document_id:
        await update.message.reply_text("Pesan, foto, atau dokumen tidak boleh kosong:", reply_markup=build_cancel_keyboard())
        return ASK_MESSAGE

    wiz = context.user_data.setdefault("wiz", {})
    wiz["message"] = custom_msg
    wiz["photo"] = photo_id
    wiz["document"] = document_id
    wiz["mentions"] = []

    candidates = await collect_mention_candidates(context.bot, context.bot_data, wiz.get("chat_ids", []))
    presets: dict[str, list[str]] = context.bot_data.get("tag_presets", {})
    preset_names = sorted(presets.keys(), key=str.lower)
    wiz["mention_candidates"] = candidates
    wiz["preset_names"] = preset_names

    keyboard = build_mentions_picker_keyboard(candidates, [], prefix="wiztag", preset_names=preset_names)
    hint = (
        f"Tersedia <b>{len(candidates)} user tersimpan</b>"
        + (f" &amp; <b>{len(preset_names)} preset tim</b>" if preset_names else "")
        + " yang siap dipilih."
        if (candidates or preset_names)
        else "<i>Belum ada user tersimpan — tambahkan lewat 📇 Kelola Target (👤 User) atau ketik manual di bawah.</i>"
    )
    await update.message.reply_html(
        "<b>🏷️ Tag / Mention Username (4/4 — Opsional)</b>\n\n"
        f"{hint}\n\n"
        "Klik centang nama / preset tim di bawah lalu klik <b>✅ Selesai</b>, "
        "atau ketik manual (contoh: <code>@budi @ani</code> / <code>Budi:123456789</code>):",
        reply_markup=keyboard,
    )
    return ASK_MENTIONS


async def wiz_mentions_preset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()

    pidx = int(query.data.split(":", 2)[2])
    wiz = context.user_data.setdefault("wiz", {})
    preset_names: list[str] = wiz.get("preset_names", [])
    if not (0 <= pidx < len(preset_names)):
        return ASK_MENTIONS

    pname = preset_names[pidx]
    presets: dict[str, list[str]] = context.bot_data.get("tag_presets", {})
    team_tokens = presets.get(pname, [])

    selected: list[str] = list(wiz.get("mentions", []))
    sel_lower = {t.lower() for t in selected}
    if all(t.lower() in sel_lower for t in team_tokens):
        # Toggle off jika semua anggota tim sudah tercentang
        team_lower = {t.lower() for t in team_tokens}
        selected = [t for t in selected if t.lower() not in team_lower]
    else:
        for t in team_tokens:
            if t.lower() not in sel_lower:
                sel_lower.add(t.lower())
                selected.append(t)
    wiz["mentions"] = selected

    candidates: list[dict[str, str]] = wiz.get("mention_candidates", [])
    keyboard = build_mentions_picker_keyboard(candidates, selected, prefix="wiztag", preset_names=preset_names)
    await query.edit_message_reply_markup(reply_markup=keyboard)
    return ASK_MENTIONS


async def wiz_mentions_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()

    idx = int(query.data.split(":", 2)[2])
    wiz = context.user_data.setdefault("wiz", {})
    candidates: list[dict[str, str]] = wiz.get("mention_candidates", [])
    if not (0 <= idx < len(candidates)):
        return ASK_MENTIONS

    token = candidates[idx]["token"]
    selected: list[str] = list(wiz.get("mentions", []))
    existing = next((t for t in selected if t.lower() == token.lower()), None)
    if existing:
        selected.remove(existing)
    else:
        selected.append(token)
    wiz["mentions"] = selected

    keyboard = build_mentions_picker_keyboard(
        candidates,
        selected,
        prefix="wiztag",
        preset_names=wiz.get("preset_names", []),
    )
    await query.edit_message_reply_markup(reply_markup=keyboard)
    return ASK_MENTIONS


async def wiz_mentions_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()
    return await _show_wiz_confirmation(update, context)


async def wiz_mentions_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return ASK_MENTIONS

    try:
        typed = parse_mentions(update.message.text)
    except ValueError as exc:
        await update.message.reply_text(str(exc), reply_markup=build_cancel_keyboard())
        return ASK_MENTIONS

    remember_manual_mentions(context.bot_data, typed)
    wiz = context.user_data.setdefault("wiz", {})
    merged: list[str] = list(wiz.get("mentions", []))
    seen = {t.lower() for t in merged}
    for token in typed:
        if token.lower() not in seen:
            seen.add(token.lower())
            merged.append(token)
    wiz["mentions"] = merged
    return await _show_wiz_confirmation(update, context)


async def _show_wiz_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    wiz = context.user_data.setdefault("wiz", {})
    spec: dict[str, Any] = wiz["spec"]
    chat_ids = wiz["chat_ids"]
    custom_msg: str = wiz["message"]
    photo_id: str | None = wiz.get("photo")
    document_id: str | None = wiz.get("document")
    mentions: list[str] = wiz.get("mentions", [])
    tags_preview = " ".join(mentions) if mentions else "(tidak ada)"
    photo_line = "🖼️ Foto: <code>Terlampir</code>\n" if photo_id else ("📎 Dokumen: <code>Terlampir</code>\n" if document_id else "")

    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("👤 Tes ke Diri Sendiri", callback_data="wiz:testself")],
            [
                InlineKeyboardButton("✅ Simpan Jadwal", callback_data="wiz:save"),
                InlineKeyboardButton("❌ Batal", callback_data="wiz:cancel"),
            ],
        ]
    )
    text = (
        "<b>🔍 Konfirmasi Pesan Terjadwal</b>\n\n"
        f"🎯 Target: <code>{chat_ids}</code>\n"
        f"⏰ Waktu: <code>{html.escape(spec['label'])}</code>\n"
        f"{photo_line}"
        f"🏷️ Tag: <code>{html.escape(tags_preview)}</code>\n"
        f"✉️ Pesan:\n{html.escape(custom_msg or '(tanpa teks)')}\n\n"
        "Klik <b>👤 Tes ke Diri Sendiri</b> untuk melihat hasil jadinya dulu, atau <b>✅ Simpan Jadwal</b> untuk mengaktifkan."
    )
    if update.callback_query:
        await update.callback_query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
    elif update.message:
        await update.message.reply_html(text, reply_markup=keyboard)
    return CONFIRM_SAVE


async def wiz_confirm_test_self(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Kirim preview pesan custom yang sedang dibuat ke diri sendiri tanpa keluar dari konfirmasi."""
    query = update.callback_query
    if not query:
        return ConversationHandler.END

    wiz = context.user_data.get("wiz")
    if not wiz or "message" not in wiz:
        await query.answer("Sesi pembuatan jadwal kedaluwarsa.", show_alert=True)
        return ConversationHandler.END

    user = update.effective_user
    chat = update.effective_chat
    self_chat_id = user.id if user else (chat.id if chat else 0)
    if not self_chat_id:
        await query.answer("Chat ID pribadi tidak ditemukan.", show_alert=True)
        return CONFIRM_SAVE

    config: BotConfig = context.bot_data["config"]
    ok, err_msg, warnings = await send_self_preview_message(
        context.bot,
        self_chat_id=self_chat_id,
        message=wiz["message"],
        mentions=wiz.get("mentions", []),
        photo=wiz.get("photo"),
        document=wiz.get("document"),
        parse_mode="HTML",
        target_chat_ids=wiz.get("chat_ids", []),
        saved_targets=context.bot_data.get("known_groups"),
        tag_presets=context.bot_data.get("tag_presets"),
        config=config,
    )
    if ok:
        await query.answer("✅ Preview pesan terkirim ke chat kamu!", show_alert=False)
        if warnings:
            warn_lines = "\n".join(f"• {html.escape(w)}" for w in warnings[:5])
            await context.bot.send_message(
                chat_id=self_chat_id,
                text=f"⚠️ <b>Catatan Preview Mention:</b>\n{warn_lines}",
                parse_mode="HTML",
            )
    else:
        await query.answer(f"Gagal kirim preview: {(err_msg or '')[:150]}", show_alert=True)
    return CONFIRM_SAVE


async def wiz_confirm_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()

    wiz = context.user_data.pop("wiz", None)
    if not wiz or "spec" not in wiz or "message" not in wiz:
        await query.edit_message_text(
            "Sesi pembuatan jadwal kedaluwarsa. Silakan mulai lagi dari /menu.",
            reply_markup=build_main_menu_keyboard(),
        )
        return ConversationHandler.END

    spec: dict[str, Any] = wiz["spec"]
    chat_ids: list[int | str] = wiz["chat_ids"]
    custom_msg: str = wiz["message"]
    photo_id: str | None = wiz.get("photo")
    document_id: str | None = wiz.get("document")
    mentions: list[str] = wiz.get("mentions", [])

    new_job = save_new_custom_job(
        context,
        chat_ids,
        spec,
        custom_msg,
        mentions=mentions,
        photo=photo_id,
        document=document_id,
    )
    tags_label = " ".join(mentions) if mentions else "-"
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("👤 Tes ke Diri Sendiri", callback_data=f"job:testself:{new_job.id}"),
                InlineKeyboardButton("🚀 Tes ke Target", callback_data=f"job:test:{new_job.id}"),
            ],
            [InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data="menu:home")],
        ]
    )
    await query.edit_message_text(
        "<b>✅ Jadwal berhasil disimpan &amp; aktif!</b>\n\n"
        f"ID: <code>{new_job.id}</code>\n"
        f"⏰ Waktu: <code>{html.escape(spec['label'])}</code>\n"
        f"🎯 Target: <code>{chat_ids}</code>\n"
        f"🏷️ Tag: <code>{html.escape(tags_label)}</code>",
        parse_mode="HTML",
        reply_markup=keyboard,
    )
    return ConversationHandler.END


# ==================== EDIT PESAN & WAKTU JADWAL ====================


async def edit_list_jobs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Tampilkan daftar semua jadwal agar user memilih jadwal yang ingin diedit pesan/waktunya."""
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()

    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END

    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    if not jobs:
        await query.edit_message_text(
            "Belum ada jadwal tersimpan. Buat dulu lewat <b>➕ Buat Pesan Custom Baru</b>.",
            parse_mode="HTML",
            reply_markup=build_custom_menu_keyboard(),
        )
        return ConversationHandler.END

    buttons = [
        [
            InlineKeyboardButton(
                f"{'🟢' if j.enabled else '⏸️'} {idx}. {_job_message_preview(j, max_len=36)}",
                callback_data=f"editpick:{j.id}",
            )
        ]
        for idx, j in enumerate(jobs, start=1)
    ]
    buttons.append([InlineKeyboardButton("❌ Batal", callback_data="wiz:cancel")])

    await query.edit_message_text(
        "<b>✏️ Edit Pesan &amp; Waktu Jadwal</b>\n\n"
        "Pilih jadwal yang ingin kamu ubah:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    return EDIT_SELECT_JOB


async def edit_show_actions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Tampilkan detail jadwal terpilih dengan tombol Ubah Pesan & Ubah Waktu."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()

    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END

    target_id = query.data.split(":", 1)[1]
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)
    if not matched:
        await query.edit_message_text(
            f"Jadwal <code>{html.escape(target_id)}</code> tidak ditemukan.",
            parse_mode="HTML",
            reply_markup=build_back_menu_keyboard(),
        )
        return ConversationHandler.END

    context.user_data["edit_job_id"] = matched.id
    tags_display = " ".join(matched.mentions) if matched.mentions else "(tidak ada)"
    status_display = "🟢 Aktif" if matched.enabled else "⏸️ Dijeda (Pause)"
    toggle_label = "⏸️ Pause Jadwal" if matched.enabled else "▶️ Aktifkan Jadwal"
    hours_display = format_active_window(matched.active_hours, matched.active_days)
    media_display = "🖼️ Foto" if matched.photo else ("📎 Dokumen" if matched.document else "-")
    thread_display = f"<code>{matched.thread_id}</code>" if matched.thread_id is not None else "General"
    autodel_label = "🧹 Anti-Spam: ON" if matched.auto_delete_prev else "🧹 Anti-Spam: OFF"
    ack_label = "✅ Tombol Selesai: ON" if matched.require_ack else "✅ Tombol Selesai: OFF"

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✏️ Ubah Pesan/Media", callback_data="editact:msg"),
                InlineKeyboardButton("⏰ Ubah Waktu", callback_data="editact:time"),
            ],
            [
                InlineKeyboardButton("🎯 Ubah Chat ID", callback_data="editact:target"),
                InlineKeyboardButton("🏷️ Ubah Tag", callback_data="editact:mentions"),
            ],
            [
                InlineKeyboardButton("🕒 Jam Operasional", callback_data="editact:hours"),
                InlineKeyboardButton("🧵 Topic ID", callback_data="editact:thread"),
            ],
            [
                InlineKeyboardButton(autodel_label, callback_data="editact:autodel"),
                InlineKeyboardButton(ack_label, callback_data="editact:ack"),
            ],
            [
                InlineKeyboardButton(toggle_label, callback_data="editact:toggle"),
                InlineKeyboardButton("📋 Duplikat Jadwal", callback_data="editact:dup"),
            ],
            [
                InlineKeyboardButton("📦 Ke Provisioning", callback_data="editdiv:provisioning"),
                InlineKeyboardButton("🛠️ Ke Assurance", callback_data="editdiv:assurance"),
                InlineKeyboardButton("🔧 Ke Maintenance", callback_data="editdiv:maintenance"),
            ],
            [
                InlineKeyboardButton("👤 Tes ke Diri Sendiri", callback_data=f"job:testself:{matched.id}"),
                InlineKeyboardButton("🚀 Tes ke Target", callback_data=f"job:test:{matched.id}"),
            ],
            [
                InlineKeyboardButton("❌ Tutup", callback_data="wiz:cancel"),
            ],
        ]
    )
    await query.edit_message_text(
        f"<b>⚙️ Kelola Jadwal: {html.escape(matched.name)}</b> (<code>{matched.id}</code>)\n\n"
        f"📌 <b>Status:</b> {status_display}\n"
        f"⏰ <b>Waktu:</b> <code>{html.escape(describe_job_time(matched))}</code>\n"
        f"🕒 <b>Jam Operasional:</b> <code>{html.escape(hours_display)}</code>\n"
        f"🎯 <b>Target:</b> <code>{matched.chat_ids}</code> | 🧵 <b>Topic:</b> {thread_display}\n"
        f"📎 <b>Lampiran:</b> {media_display}\n"
        f"🏷️ <b>Tag:</b> <code>{html.escape(tags_display)}</code>\n"
        f"✉️ <b>Pesan:</b>\n{html.escape(matched.message or '(kosong)')}\n\n"
        "Apa yang ingin kamu ubah?",
        parse_mode="HTML",
        reply_markup=keyboard,
    )
    return EDIT_ACTION


async def edit_toggle_enabled(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Pause atau aktifkan kembali jadwal dalam 1 klik."""
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()

    target_id = context.user_data.get("edit_job_id", "")
    config: BotConfig = context.bot_data["config"]
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)
    if not matched:
        await query.edit_message_text("Jadwal tidak ditemukan.", reply_markup=build_back_menu_keyboard())
        return ConversationHandler.END

    matched.enabled = not matched.enabled
    save_schedules(config.schedules_file, jobs)
    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    register_jobs(
        scheduler,
        context.bot,
        jobs,
        config,
        context.bot_data.get("known_groups"),
        context.bot_data.get("tag_presets"),
    )
    context.bot_data["jobs"] = jobs

    # Refresh tampilan detail jadwal
    query.data = f"editpick:{matched.id}"
    return await edit_show_actions(update, context)


async def edit_toggle_autodel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Aktifkan/matikan anti-spam (auto-hapus pesan sebelumnya sebelum kirim baru)."""
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()

    target_id = context.user_data.get("edit_job_id", "")
    config: BotConfig = context.bot_data["config"]
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)
    if not matched:
        await query.edit_message_text("Jadwal tidak ditemukan.", reply_markup=build_back_menu_keyboard())
        return ConversationHandler.END

    matched.auto_delete_prev = not matched.auto_delete_prev
    save_schedules(config.schedules_file, jobs)
    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    register_jobs(scheduler, context.bot, jobs, config, context.bot_data.get("known_groups"), context.bot_data.get("tag_presets"))
    context.bot_data["jobs"] = jobs

    query.data = f"editpick:{matched.id}"
    return await edit_show_actions(update, context)


async def edit_toggle_ack(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Aktifkan/matikan tombol konfirmasi '✅ Sudah Dikerjakan' di pesan grup."""
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()

    target_id = context.user_data.get("edit_job_id", "")
    config: BotConfig = context.bot_data["config"]
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)
    if not matched:
        await query.edit_message_text("Jadwal tidak ditemukan.", reply_markup=build_back_menu_keyboard())
        return ConversationHandler.END

    matched.require_ack = not matched.require_ack
    # Reset status selesai hari ini saat toggle ulang agar bisa diuji/dipakai lagi
    state = load_runtime_state(config.resolved_state_file)
    if state.get("ack_dates", {}).pop(matched.id, None) is not None:
        save_runtime_state(config.resolved_state_file, state)

    save_schedules(config.schedules_file, jobs)
    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    register_jobs(scheduler, context.bot, jobs, config, context.bot_data.get("known_groups"), context.bot_data.get("tag_presets"))
    context.bot_data["jobs"] = jobs

    query.data = f"editpick:{matched.id}"
    return await edit_show_actions(update, context)


async def edit_duplicate_job(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Duplikat jadwal terpilih lalu langsung buka menu kelola salinannya."""
    query = update.callback_query
    if not query:
        return ConversationHandler.END

    target_id = context.user_data.get("edit_job_id", "")
    cloned = duplicate_schedule_job(context, target_id)
    if not cloned:
        await query.answer("Jadwal tidak ditemukan.", show_alert=True)
        return ConversationHandler.END

    await query.answer(f"📋 Salinan '{cloned.id}' dibuat (status Pause — silakan ubah waktu lalu aktifkan)!", show_alert=True)
    query.data = f"editpick:{cloned.id}"
    return await edit_show_actions(update, context)


async def edit_ask_thread(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Minta Topic / Thread ID untuk grup Forum."""
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()

    target_id = context.user_data.get("edit_job_id", "")
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)
    cur = str(matched.thread_id) if (matched and matched.thread_id is not None) else "General (tanpa topic)"
    await query.edit_message_text(
        f"<b>🧵 Atur Topic / Thread ID</b> (<code>{html.escape(target_id)}</code>)\n\n"
        f"Saat ini: <code>{html.escape(cur)}</code>\n\n"
        "Ketik angka <b>Topic ID</b> dari grup Forum (kirim <code>/chatid</code> di dalam topik tujuan untuk melihat ID-nya), "
        "atau ketik <code>off</code> untuk mengirim ke General:",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return EDIT_NEW_THREAD


async def edit_save_thread(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return EDIT_NEW_THREAD
    raw = update.message.text.strip().lower()
    if raw in ("off", "hapus", "none", "general", "0", "-"):
        new_thread: int | None = None
    else:
        try:
            new_thread = int(raw)
            if new_thread <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text(
                "Topic ID harus berupa angka positif (contoh: 42) atau ketik 'off' untuk General:",
                reply_markup=build_cancel_keyboard(),
            )
            return EDIT_NEW_THREAD

    target_id = context.user_data.pop("edit_job_id", None)
    config: BotConfig = context.bot_data["config"]
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)
    if not matched:
        await update.message.reply_text("Sesi edit kedaluwarsa. Buka /menu lagi.", reply_markup=build_main_menu_keyboard())
        return ConversationHandler.END

    matched.thread_id = new_thread
    save_schedules(config.schedules_file, jobs)
    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    register_jobs(scheduler, context.bot, jobs, config, context.bot_data.get("known_groups"), context.bot_data.get("tag_presets"))
    context.bot_data["jobs"] = jobs

    label = str(new_thread) if new_thread is not None else "General (tanpa topic)"
    await update.message.reply_html(
        f"<b>✅ Topic ID untuk <code>{matched.id}</code> diperbarui!</b>\n\n"
        f"🧵 <b>Topic:</b> <code>{html.escape(label)}</code>",
        reply_markup=build_back_menu_keyboard(),
    )
    return ConversationHandler.END


async def edit_ask_hours(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()

    target_id = context.user_data.get("edit_job_id", "")
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)
    current = format_active_window(matched.active_hours, matched.active_days) if matched else "24 Jam"
    text, keyboard = build_active_hours_prompt(target_id, current)
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
    return EDIT_NEW_HOURS


async def _apply_edited_hours(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    active_hours: str | None,
    active_days: list[int] | None,
    raw_expr: str | None = None,
) -> int:
    target_id = context.user_data.pop("edit_job_id", None)
    config: BotConfig = context.bot_data["config"]
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)
    if not matched:
        if update.callback_query:
            await update.callback_query.edit_message_text("Sesi edit kedaluwarsa.", reply_markup=build_main_menu_keyboard())
        elif update.message:
            await update.message.reply_text("Sesi edit kedaluwarsa.", reply_markup=build_main_menu_keyboard())
        return ConversationHandler.END

    # Pertahankan field yang tidak disebut saat user hanya mengubah jam saja atau hari saja
    if active_hours is None and active_days is not None:
        matched.active_days = active_days
    elif active_hours is not None and active_days is None and raw_expr and len(raw_expr.strip().split()) == 1:
        matched.active_hours = active_hours
    else:
        matched.active_hours = active_hours
        matched.active_days = active_days
    save_schedules(config.schedules_file, jobs)
    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    register_jobs(
        scheduler,
        context.bot,
        jobs,
        config,
        context.bot_data.get("known_groups"),
        context.bot_data.get("tag_presets"),
    )
    context.bot_data["jobs"] = jobs

    label = format_active_window(matched.active_hours, matched.active_days)
    msg = (
        f"<b>✅ Jam operasional untuk <code>{matched.id}</code> diperbarui!</b>\n\n"
        f"🕒 <b>Jam Aktif:</b> <code>{html.escape(label)}</code>"
    )
    if update.callback_query:
        await update.callback_query.edit_message_text(msg, parse_mode="HTML", reply_markup=build_back_menu_keyboard())
    elif update.message:
        await update.message.reply_html(msg, reply_markup=build_back_menu_keyboard())
    return ConversationHandler.END


async def edit_save_hours_quick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()
    expr = query.data.split(":", 2)[2]
    ah, ad = parse_active_window(expr)
    return await _apply_edited_hours(update, context, ah, ad, raw_expr=expr)


async def edit_save_hours_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return EDIT_NEW_HOURS
    try:
        ah, ad = parse_active_window(update.message.text)
    except ValueError as exc:
        await update.message.reply_text(str(exc), reply_markup=build_cancel_keyboard())
        return EDIT_NEW_HOURS
    return await _apply_edited_hours(update, context, ah, ad, raw_expr=update.message.text)


async def edit_ask_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()

    target_id = context.user_data.get("edit_job_id", "")
    await query.edit_message_text(
        f"<b>✏️ Input Pesan Custom Baru</b> (<code>{html.escape(target_id)}</code>)\n\n"
        "Silakan <b>ketik pesan baru, kirim foto, atau kirim dokumen</b> (mendukung HTML, "
        "variabel dinamis <code>{hari}</code> <code>{tanggal}</code> <code>{jam}</code>, serta <code>@username</code>):",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return EDIT_NEW_MESSAGE


async def edit_ask_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()

    context.user_data.pop("time_input_mode", None)
    context.user_data.pop("time_selected_days", None)
    target_id = context.user_data.get("edit_job_id", "")
    config: BotConfig = context.bot_data["config"]
    text, keyboard = build_flexible_time_prompt(
        config,
        f"⏰ Atur Waktu Baru untuk {html.escape(target_id)}",
    )
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
    return EDIT_NEW_TIME


async def edit_ask_target(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()

    target_id = context.user_data.get("edit_job_id", "")
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)
    current_targets: list[int | str] = list(matched.chat_ids) if matched else []
    context.user_data["edit_selected_ids"] = list(current_targets)

    chat = update.effective_chat
    chat_id = chat.id if chat else 0
    known_groups: dict[str, dict[str, str]] = context.bot_data.get("known_groups", {})
    keyboard = build_target_picker_keyboard(chat_id, known_groups, current_targets, prefix="edittgt")

    await query.edit_message_text(
        f"<b>🎯 Ubah Target Chat ID</b> (<code>{html.escape(target_id)}</code>)\n\n"
        f"Target saat ini: <code>{current_targets}</code>\n\n"
        "Centang grup/chat tujuan di bawah lalu klik <b>✅ Lanjut</b>, "
        "atau <b>ketik Chat ID baru</b> (pisah koma):",
        parse_mode="HTML",
        reply_markup=keyboard,
    )
    return EDIT_NEW_TARGET


async def edit_target_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()

    cid = parse_single_target_id(query.data.split(":", 2)[2])
    selected: list[int | str] = list(context.user_data.get("edit_selected_ids", []))
    if cid in selected:
        selected.remove(cid)
    else:
        selected.append(cid)
    context.user_data["edit_selected_ids"] = selected

    chat = update.effective_chat
    chat_id = chat.id if chat else 0
    known_groups: dict[str, dict[str, str]] = context.bot_data.get("known_groups", {})
    keyboard = build_target_picker_keyboard(chat_id, known_groups, selected, prefix="edittgt")
    await query.edit_message_reply_markup(reply_markup=keyboard)
    return EDIT_NEW_TARGET


async def edit_target_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    selected: list[int | str] = list(context.user_data.pop("edit_selected_ids", []))
    if not selected:
        await query.answer("Pilih minimal 1 grup atau chat terlebih dahulu!", show_alert=True)
        return EDIT_NEW_TARGET
    await query.answer()
    return await _apply_edited_target(update, context, selected)


async def _apply_edited_target(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    chat_ids: list[int | str],
) -> int:
    target_id = context.user_data.pop("edit_job_id", None)
    config: BotConfig = context.bot_data["config"]
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)

    if not matched:
        if update.callback_query:
            await update.callback_query.edit_message_text(
                "Sesi edit kedaluwarsa. Buka /menu lagi.",
                reply_markup=build_main_menu_keyboard(),
            )
        elif update.message:
            await update.message.reply_text("Sesi edit kedaluwarsa. Buka /menu lagi.", reply_markup=build_main_menu_keyboard())
        return ConversationHandler.END

    matched.chat_ids = chat_ids
    save_schedules(config.schedules_file, jobs)

    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    register_jobs(
        scheduler,
        context.bot,
        jobs,
        config,
        context.bot_data.get("known_groups"),
        context.bot_data.get("tag_presets"),
    )
    context.bot_data["jobs"] = jobs

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📦 Ke Provisioning", callback_data=f"editdiv:provisioning:{matched.id}"),
                InlineKeyboardButton("🛠️ Ke Assurance", callback_data=f"editdiv:assurance:{matched.id}"),
                InlineKeyboardButton("🔧 Ke Maintenance", callback_data=f"editdiv:maintenance:{matched.id}"),
            ],
            [
                InlineKeyboardButton("👤 Tes ke Diri Sendiri", callback_data=f"job:testself:{matched.id}"),
                InlineKeyboardButton("🚀 Tes ke Target", callback_data=f"job:test:{matched.id}"),
            ],
            [InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data="menu:home")],
        ]
    )
    msg = (
        f"<b>✅ Target Chat ID untuk <code>{matched.id}</code> berhasil diubah!</b>\n\n"
        f"🎯 <b>Target baru:</b> <code>{chat_ids}</code>"
    )
    if update.callback_query:
        await update.callback_query.edit_message_text(msg, parse_mode="HTML", reply_markup=keyboard)
    elif update.message:
        await update.message.reply_html(msg, reply_markup=keyboard)
    return ConversationHandler.END


async def edit_save_target_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return EDIT_NEW_TARGET

    try:
        raw_chat_ids = parse_chat_ids(update.message.text)
    except ValueError as exc:
        await update.message.reply_text(str(exc), reply_markup=build_cancel_keyboard())
        return EDIT_NEW_TARGET

    resolved_ids: list[int | str] = []
    for cid in raw_chat_ids:
        default_type = "channel" if isinstance(cid, str) else ("group" if cid < 0 else "user")
        final_id, title, rtype, fetched_ok = await resolve_chat_target(context.bot, cid, default_type)
        resolved_ids.append(final_id)
        if fetched_ok or (isinstance(final_id, int) and final_id < 0):
            remember_group(context.bot_data, final_id, title, rtype)

    return await _apply_edited_target(update, context, resolved_ids)


async def edit_ask_mentions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()

    target_id = context.user_data.get("edit_job_id", "")
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)
    current_mentions: list[str] = list(matched.mentions) if matched else []
    chat_ids: list[int | str] = list(matched.chat_ids) if matched else []

    candidates = await collect_mention_candidates(context.bot, context.bot_data, chat_ids)
    # Pastikan tag yang sudah ada di job juga muncul di kandidat
    seen_c = {c["token"].lower() for c in candidates}
    for tok in current_mentions:
        if tok.lower() not in seen_c:
            candidates.append({"label": tok.split(":", 1)[0] if ":" in tok else tok, "token": tok})

    context.user_data["edit_mention_candidates"] = candidates
    context.user_data["edit_selected_mentions"] = list(current_mentions)

    current_tags = " ".join(current_mentions) if current_mentions else "(tidak ada)"
    keyboard = build_mentions_picker_keyboard(
        candidates,
        current_mentions,
        prefix="edittag",
        allow_clear=True,
    )
    await query.edit_message_text(
        f"<b>🏷️ Ubah Tag / Mention</b> (<code>{html.escape(target_id)}</code>)\n\n"
        f"Tag saat ini: <code>{html.escape(current_tags)}</code>\n\n"
        "Klik centang nama di bawah lalu klik <b>✅ Selesai</b>, "
        "atau ketik manual (contoh: <code>@budi @ani</code> / <code>Budi:123456789</code>):",
        parse_mode="HTML",
        reply_markup=keyboard,
    )
    return EDIT_NEW_MENTIONS


async def edit_mentions_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()

    idx = int(query.data.split(":", 2)[2])
    candidates: list[dict[str, str]] = context.user_data.get("edit_mention_candidates", [])
    if not (0 <= idx < len(candidates)):
        return EDIT_NEW_MENTIONS

    token = candidates[idx]["token"]
    selected: list[str] = list(context.user_data.get("edit_selected_mentions", []))
    existing = next((t for t in selected if t.lower() == token.lower()), None)
    if existing:
        selected.remove(existing)
    else:
        selected.append(token)
    context.user_data["edit_selected_mentions"] = selected

    keyboard = build_mentions_picker_keyboard(candidates, selected, prefix="edittag", allow_clear=True)
    await query.edit_message_reply_markup(reply_markup=keyboard)
    return EDIT_NEW_MENTIONS


async def edit_mentions_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()
    selected: list[str] = list(context.user_data.pop("edit_selected_mentions", []))
    context.user_data.pop("edit_mention_candidates", None)
    return await _apply_edited_mentions(update, context, selected)


async def edit_clear_mentions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()
    context.user_data.pop("edit_selected_mentions", None)
    context.user_data.pop("edit_mention_candidates", None)
    return await _apply_edited_mentions(update, context, [])


async def edit_save_mentions_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return EDIT_NEW_MENTIONS

    try:
        mentions = parse_mentions(update.message.text)
    except ValueError as exc:
        await update.message.reply_text(str(exc), reply_markup=build_cancel_keyboard())
        return EDIT_NEW_MENTIONS

    remember_manual_mentions(context.bot_data, mentions)
    context.user_data.pop("edit_selected_mentions", None)
    context.user_data.pop("edit_mention_candidates", None)
    return await _apply_edited_mentions(update, context, mentions)


async def _apply_edited_mentions(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    mentions: list[str],
) -> int:
    target_id = context.user_data.pop("edit_job_id", None)
    config: BotConfig = context.bot_data["config"]
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)

    if not matched:
        if update.callback_query:
            await update.callback_query.edit_message_text(
                "Sesi edit kedaluwarsa. Buka /menu lagi.",
                reply_markup=build_main_menu_keyboard(),
            )
        elif update.message:
            await update.message.reply_text("Sesi edit kedaluwarsa. Buka /menu lagi.", reply_markup=build_main_menu_keyboard())
        return ConversationHandler.END

    matched.mentions = mentions
    save_schedules(config.schedules_file, jobs)

    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    register_jobs(
        scheduler,
        context.bot,
        jobs,
        config,
        context.bot_data.get("known_groups"),
        context.bot_data.get("tag_presets"),
    )
    context.bot_data["jobs"] = jobs

    tags_label = " ".join(mentions) if mentions else "(kosong / dihapus)"
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📦 Ke Provisioning", callback_data=f"editdiv:provisioning:{matched.id}"),
                InlineKeyboardButton("🛠️ Ke Assurance", callback_data=f"editdiv:assurance:{matched.id}"),
                InlineKeyboardButton("🔧 Ke Maintenance", callback_data=f"editdiv:maintenance:{matched.id}"),
            ],
            [
                InlineKeyboardButton("👤 Tes ke Diri Sendiri", callback_data=f"job:testself:{matched.id}"),
                InlineKeyboardButton("🚀 Tes ke Target", callback_data=f"job:test:{matched.id}"),
            ],
            [InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data="menu:home")],
        ]
    )
    msg = (
        f"<b>✅ Tag / Mention untuk <code>{matched.id}</code> berhasil diperbarui!</b>\n\n"
        f"🏷️ <b>Tag baru:</b> <code>{html.escape(tags_label)}</code>"
    )
    if update.callback_query:
        await update.callback_query.edit_message_text(msg, parse_mode="HTML", reply_markup=keyboard)
    elif update.message:
        await update.message.reply_html(msg, reply_markup=keyboard)
    return ConversationHandler.END


async def edit_save_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return EDIT_NEW_MESSAGE

    photo_id: str | None = None
    document_id: str | None = None
    if update.message.photo:
        photo_id = update.message.photo[-1].file_id
        new_text = _extract_formatted_text(update.message, is_caption=True)
    elif update.message.document:
        document_id = update.message.document.file_id
        new_text = _extract_formatted_text(update.message, is_caption=True)
    elif update.message.text:
        new_text = _extract_formatted_text(update.message)
    else:
        return EDIT_NEW_MESSAGE

    if not new_text and not photo_id and not document_id:
        await update.message.reply_text("Pesan, foto, atau dokumen tidak boleh kosong:", reply_markup=build_cancel_keyboard())
        return EDIT_NEW_MESSAGE

    target_id = context.user_data.pop("edit_job_id", None)
    config: BotConfig = context.bot_data["config"]
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)
    if not matched:
        await update.message.reply_text("Sesi edit kedaluwarsa. Buka /menu lagi.", reply_markup=build_main_menu_keyboard())
        return ConversationHandler.END

    matched.message = new_text
    matched.photo = photo_id
    matched.document = document_id
    save_schedules(config.schedules_file, jobs)

    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    register_jobs(
        scheduler,
        context.bot,
        jobs,
        config,
        context.bot_data.get("known_groups"),
        context.bot_data.get("tag_presets"),
    )
    context.bot_data["jobs"] = jobs

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📦 Ke Provisioning", callback_data=f"editdiv:provisioning:{matched.id}"),
                InlineKeyboardButton("🛠️ Ke Assurance", callback_data=f"editdiv:assurance:{matched.id}"),
                InlineKeyboardButton("🔧 Ke Maintenance", callback_data=f"editdiv:maintenance:{matched.id}"),
            ],
            [
                InlineKeyboardButton("👤 Tes ke Diri Sendiri", callback_data=f"job:testself:{matched.id}"),
                InlineKeyboardButton("🚀 Tes ke Target", callback_data=f"job:test:{matched.id}"),
            ],
            [InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data="menu:home")],
        ]
    )
    photo_note = (
        "\n🖼️ <b>Foto baru terlampir!</b>"
        if photo_id
        else ("\n📎 <b>Dokumen baru terlampir!</b>" if document_id else "")
    )
    await update.message.reply_html(
        f"<b>✅ Pesan custom untuk <code>{matched.id}</code> berhasil diperbarui!</b>{photo_note}\n\n"
        f"<b>Pesan baru:</b>\n{html.escape(new_text or '(tanpa teks)')}",
        reply_markup=keyboard,
    )
    return ConversationHandler.END


async def _apply_edited_time(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    spec: dict[str, Any],
) -> int:
    target_id = context.user_data.pop("edit_job_id", None)
    config: BotConfig = context.bot_data["config"]
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == target_id), None)

    if not matched:
        if update.callback_query:
            await update.callback_query.edit_message_text(
                "Sesi edit kedaluwarsa. Buka /menu lagi.",
                reply_markup=build_main_menu_keyboard(),
            )
        elif update.message:
            await update.message.reply_text("Sesi edit kedaluwarsa. Buka /menu lagi.", reply_markup=build_main_menu_keyboard())
        return ConversationHandler.END

    apply_schedule_spec(matched, spec)
    save_schedules(config.schedules_file, jobs)

    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    register_jobs(
        scheduler,
        context.bot,
        jobs,
        config,
        context.bot_data.get("known_groups"),
        context.bot_data.get("tag_presets"),
    )
    context.bot_data["jobs"] = jobs

    msg = (
        f"<b>✅ Waktu kirim untuk <code>{matched.id}</code> berhasil diperbarui!</b>\n\n"
        f"⏰ <b>Jadwal baru:</b> <code>{html.escape(spec['label'])}</code>"
    )
    if update.callback_query:
        await update.callback_query.edit_message_text(msg, parse_mode="HTML", reply_markup=build_back_menu_keyboard())
    elif update.message:
        await update.message.reply_html(msg, reply_markup=build_back_menu_keyboard())
    return ConversationHandler.END


async def edit_time_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    target_id = context.user_data.get("edit_job_id", "")
    return await _handle_time_mode_menu(
        update,
        context,
        f"⏰ Atur Waktu Baru untuk {html.escape(target_id)}",
        EDIT_NEW_TIME,
    )


async def edit_time_day_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    target_id = context.user_data.get("edit_job_id", "")
    return await _handle_time_day_menu(
        update,
        context,
        f"⏰ Atur Waktu Baru untuk {html.escape(target_id)}",
        EDIT_NEW_TIME,
    )


async def edit_time_day_apply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()

    raw_apply = query.data.split(":", 2)[2]
    selected_days: list[int] = list(context.user_data.get("time_selected_days", []))
    expr = _build_day_apply_expression(raw_apply, selected_days)
    config: BotConfig = context.bot_data["config"]
    spec = parse_flexible_schedule(expr, config.tzinfo)
    context.user_data.pop("time_input_mode", None)
    context.user_data.pop("time_selected_days", None)
    return await _apply_edited_time(update, context, spec)


async def edit_save_time_quick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()

    expr = query.data.split(":", 2)[2]
    config: BotConfig = context.bot_data["config"]
    spec = parse_flexible_schedule(expr, config.tzinfo)
    context.user_data.pop("time_input_mode", None)
    context.user_data.pop("time_selected_days", None)
    return await _apply_edited_time(update, context, spec)


async def edit_save_time_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return EDIT_NEW_TIME

    config: BotConfig = context.bot_data["config"]
    resolved_input = _resolve_time_text_with_mode(update.message.text, context.user_data)
    try:
        spec = parse_flexible_schedule(resolved_input, config.tzinfo)
    except ValueError as exc:
        await update.message.reply_text(str(exc), reply_markup=build_cancel_keyboard())
        return EDIT_NEW_TIME

    context.user_data.pop("time_input_mode", None)
    context.user_data.pop("time_selected_days", None)
    return await _apply_edited_time(update, context, spec)


async def wiz_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("wiz", None)
    context.user_data.pop("edit_job_id", None)
    context.user_data.pop("tech_reg", None)
    context.user_data.pop("otp_code_buf", None)
    if update.effective_user:
        mgr: TechOtpLoginManager | None = context.bot_data.get("otp_login_mgr")
        if mgr is not None:
            await mgr.cancel(str(update.effective_user.id))
    config: BotConfig | None = context.bot_data.get("config")
    if config and not is_admin(update, config, context.bot_data):
        tech_info = get_tech_user(update, config)
        kb = (
            build_tech_menu_keyboard(tech_info, otp_linked=_tech_otp_linked(update, config))
            if tech_info is not None
            else InlineKeyboardMarkup([[InlineKeyboardButton("📝 Daftar / Verifikasi Teknisi", callback_data="techreg:start")]])
        )
    else:
        kb = build_main_menu_keyboard()
    if update.callback_query:
        await update.callback_query.answer("Dibatalkan")
        await update.callback_query.edit_message_text(
            "❌ Proses dibatalkan.",
            reply_markup=kb,
        )
        if config and getattr(context, "bot", None) and update.effective_chat and update.callback_query.message:
            await replace_previous_wo_messages(
                context.bot,
                config.schedules_file.parent,
                f"MAIN_MENU:{update.effective_chat.id}",
                [{"chat_id": update.effective_chat.id, "message_id": update.callback_query.message.message_id}],
            )
    elif update.message:
        sent_c = await update.message.reply_text(
            "❌ Proses dibatalkan.",
            reply_markup=kb,
        )
        if config and getattr(context, "bot", None) and update.effective_chat and getattr(sent_c, "message_id", None):
            await replace_previous_wo_messages(
                context.bot,
                config.schedules_file.parent,
                f"MAIN_MENU:{update.effective_chat.id}",
                [{"chat_id": update.effective_chat.id, "message_id": sent_c.message_id}],
            )
    return ConversationHandler.END


async def wiz_fallback_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Reset sesi wizard saat user mengirim /menu atau /start di tengah proses."""
    context.user_data.pop("wiz", None)
    context.user_data.pop("edit_job_id", None)
    await cmd_menu(update, context)
    return ConversationHandler.END


async def wiz_fallback_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Reset sesi wizard saat user menekan tombol navigasi menu/tes/hapus di tengah proses."""
    context.user_data.pop("wiz", None)
    context.user_data.pop("edit_job_id", None)
    await handle_menu_callback(update, context)
    return ConversationHandler.END


# ==================== CALLBACK MENU UMUM ====================


async def target_add_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Mulai input target baru (Grup / User / Channel / Lainnya)."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    await query.answer()

    target_type = query.data.split(":", 1)[1]
    context.user_data["target_add_type"] = target_type

    hints = {
        "group": ("👥 Tambah ID Grup", "<code>-1001234567890</code> atau <code>Grup Kantor | -1001234567890</code>"),
        "user": (
            "👤 Tambah User (untuk Tag/Mention)",
            "<code>@username</code>, <code>Budi | @username</code>, atau <code>Budi | 217411824</code>\n"
            "<i>(Disarankan pakai @username agar mention selalu aktif 100%)</i>",
        ),
        "channel": ("📢 Tambah ID / Username Channel", "<code>@namachannel</code>, <code>-1001234567890</code>, atau <code>Info Promo | @namachannel</code>"),
        "other": ("📌 Tambah Target Lainnya", "<code>Nama Bebas | ID_atau_@username</code>"),
    }
    title, example = hints.get(target_type, hints["other"])

    await query.edit_message_text(
        f"<b>{title}</b>\n\n"
        f"Ketik ID target (atau <code>Nama | ID</code>):\n"
        f"Contoh: {example}\n\n"
        "<i>Tips: Jika tidak menulis nama, bot otomatis mengambil nama aslinya dari Telegram jika terjangkau.</i>",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return TARGET_ADD_INPUT


async def target_add_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return TARGET_ADD_INPUT

    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END

    try:
        custom_label, target_id = parse_target_entry(update.message.text)
    except ValueError as exc:
        await update.message.reply_text(str(exc), reply_markup=build_cancel_keyboard())
        return TARGET_ADD_INPUT

    target_type = str(context.user_data.pop("target_add_type", "other"))
    known_groups_now: dict[str, dict[str, str]] = context.bot_data.get("known_groups", {})
    final_id, auto_title, auto_type, fetched_ok, fetched_uname = await resolve_chat_target_details(
        context.bot,
        target_id,
        target_type,
        known_groups=known_groups_now,
    )
    resolved_title = custom_label or auto_title
    resolved_type = auto_type if (fetched_ok and target_type == "other") else (auto_type if fetched_ok else target_type)

    remember_group(context.bot_data, final_id, resolved_title, resolved_type, username=fetched_uname)
    known_groups: dict[str, dict[str, str]] = context.bot_data.get("known_groups", {})
    text, markup = format_targets_menu(known_groups)

    uname_note = f" (@{html.escape(fetched_uname)})" if fetched_uname else ""
    note = ""
    if not custom_label and not fetched_ok:
        note = (
            "\n⚠️ <i>Nama asli belum terbaca oleh Telegram (pastikan bot sudah masuk ke grup/channel "
            "atau user sudah pernah klik /start, lalu tekan 🔄 Refresh Nama).</i>"
        )

    await update.message.reply_html(
        f"<b>✅ Target tersimpan!</b> {target_type_icon(resolved_type)} "
        f"<b>{html.escape(resolved_title)}</b>{uname_note} (<code>{html.escape(str(final_id))}</code>){note}\n\n{text}",
        reply_markup=markup,
    )
    return ConversationHandler.END


async def preset_new_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    await query.answer()
    context.user_data.pop("new_preset", None)
    await query.edit_message_text(
        "<b>👥 Buat Preset Tim Baru (1/2)</b>\n\n"
        "Ketik <b>nama tim/shift</b> (contoh: <code>Shift Pagi</code> atau <code>Tim QC</code>):",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return PRESET_ASK_NAME


async def preset_name_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return PRESET_ASK_NAME
    name = update.message.text.strip()
    if not name or len(name) > 40:
        await update.message.reply_text("Nama tim harus 1–40 karakter:", reply_markup=build_cancel_keyboard())
        return PRESET_ASK_NAME

    candidates = await collect_mention_candidates(context.bot, context.bot_data, [])
    context.user_data["new_preset"] = {"name": name, "candidates": candidates, "selected": []}
    keyboard = build_mentions_picker_keyboard(candidates, [], prefix="prpick")
    await update.message.reply_html(
        f"<b>👥 Pilih Anggota untuk '{html.escape(name)}' (2/2)</b>\n\n"
        "Klik centang user di bawah lalu klik <b>✅ Selesai</b>, "
        "atau ketik manual (contoh: <code>@budi @ani</code> / <code>Budi:123456789</code>):",
        reply_markup=keyboard,
    )
    return PRESET_PICK_MEMBERS


async def preset_pick_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()
    idx = int(query.data.split(":", 2)[2])
    np = context.user_data.setdefault("new_preset", {})
    candidates: list[dict[str, str]] = np.get("candidates", [])
    if not (0 <= idx < len(candidates)):
        return PRESET_PICK_MEMBERS
    tok = candidates[idx]["token"]
    selected: list[str] = list(np.get("selected", []))
    existing = next((t for t in selected if t.lower() == tok.lower()), None)
    if existing:
        selected.remove(existing)
    else:
        selected.append(tok)
    np["selected"] = selected
    await query.edit_message_reply_markup(reply_markup=build_mentions_picker_keyboard(candidates, selected, prefix="prpick"))
    return PRESET_PICK_MEMBERS


async def _save_new_preset(update: Update, context: ContextTypes.DEFAULT_TYPE, tokens: list[str]) -> int:
    np = context.user_data.pop("new_preset", None)
    if not np or not tokens:
        if update.callback_query:
            await update.callback_query.answer("Pilih minimal 1 anggota tim!", show_alert=True)
            return PRESET_PICK_MEMBERS
        if update.message:
            await update.message.reply_text("Masukkan minimal 1 anggota tim:", reply_markup=build_cancel_keyboard())
            return PRESET_PICK_MEMBERS
        return ConversationHandler.END

    name: str = np["name"]
    config: BotConfig = context.bot_data["config"]
    presets: dict[str, list[str]] = dict(context.bot_data.get("tag_presets", {}))
    presets[name] = tokens
    save_tag_presets(config.resolved_presets_file, presets)
    context.bot_data["tag_presets"] = presets

    # Update scheduler agar @NamaTim langsung aktif di job berjalan
    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    register_jobs(scheduler, context.bot, jobs, config, context.bot_data.get("known_groups"), presets)

    text, markup = format_presets_menu(presets)
    msg = f"<b>✅ Preset Tim '{html.escape(name)}' tersimpan!</b>\n\n{text}"
    if update.callback_query:
        await update.callback_query.edit_message_text(msg, parse_mode="HTML", reply_markup=markup)
    elif update.message:
        await update.message.reply_html(msg, reply_markup=markup)
    return ConversationHandler.END


async def preset_pick_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    np = context.user_data.get("new_preset", {})
    selected: list[str] = list(np.get("selected", []))
    if not selected:
        await query.answer("Pilih minimal 1 anggota tim terlebih dahulu!", show_alert=True)
        return PRESET_PICK_MEMBERS
    await query.answer()
    return await _save_new_preset(update, context, selected)


async def preset_pick_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return PRESET_PICK_MEMBERS
    try:
        typed = parse_mentions(update.message.text)
    except ValueError as exc:
        await update.message.reply_text(str(exc), reply_markup=build_cancel_keyboard())
        return PRESET_PICK_MEMBERS
    remember_manual_mentions(context.bot_data, typed)
    np = context.user_data.setdefault("new_preset", {})
    merged: list[str] = list(np.get("selected", []))
    seen = {t.lower() for t in merged}
    for tok in typed:
        if tok.lower() not in seen:
            seen.add(tok.lower())
            merged.append(tok)
    return await _save_new_preset(update, context, merged)


async def send_backup_files(chat_id: int, bot: Bot, config: BotConfig) -> int:
    """Kirim file JSON backup ke chat admin."""
    files = [
        config.schedules_file,
        config.resolved_groups_file,
        config.resolved_admins_file,
        config.resolved_presets_file,
        config.schedules_file.parent / "tech_access.json",
    ]
    sent = 0
    for fpath in files:
        if fpath.exists() and fpath.is_file():
            with fpath.open("rb") as fh:
                await bot.send_document(chat_id=chat_id, document=fh, filename=fpath.name)
            sent += 1
    return sent


def restore_backup_file(
    config: BotConfig,
    filename: str,
    raw_bytes: bytes,
    bot_data: dict[str, Any],
    bot: Bot | None = None,
) -> str:
    """Validasi dan pulihkan satu file backup JSON (schedules/groups/admins/presets)."""
    clean_name = Path(filename).name.lower()
    allowed = {"schedules.json", "groups.json", "admins.json", "presets.json", "tech_access.json"}
    if clean_name not in allowed:
        raise ValueError(
            f"Nama file '{filename}' tidak didukung. Upload salah satu: schedules.json, groups.json, admins.json, presets.json, atau tech_access.json."
        )

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"File JSON tidak valid: {exc}") from exc

    scheduler: AsyncIOScheduler | None = bot_data.get("scheduler")

    if clean_name == "schedules.json":
        if not isinstance(parsed, list):
            raise ValueError("Format schedules.json harus berupa JSON array.")
        tmp_path = config.schedules_file.with_suffix(".restore.tmp")
        try:
            tmp_path.write_text(json.dumps(parsed, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            validated_jobs = load_schedules(tmp_path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink()
        save_schedules(config.schedules_file, validated_jobs)
        bot_data["jobs"] = validated_jobs
        if scheduler is not None:
            register_jobs(
                scheduler,
                bot,
                validated_jobs,
                config,
                bot_data.get("known_groups"),
                bot_data.get("tag_presets"),
            )
        return f"schedules.json dipulihkan ({len(validated_jobs)} jadwal)."

    if clean_name == "groups.json":
        if not isinstance(parsed, dict):
            raise ValueError("Format groups.json harus berupa JSON object.")
        save_known_groups(config.resolved_groups_file, parsed)
        reloaded_groups = load_known_groups(config.resolved_groups_file)
        bot_data["known_groups"] = reloaded_groups
        if scheduler is not None:
            register_jobs(scheduler, bot, bot_data.get("jobs", []), config, reloaded_groups, bot_data.get("tag_presets"))
        return f"groups.json dipulihkan ({len(reloaded_groups)} target)."

    if clean_name == "admins.json":
        if not isinstance(parsed, list):
            raise ValueError("Format admins.json harus berupa JSON array berisi User ID.")
        restored_admins = {int(x) for x in parsed if isinstance(x, int) or (isinstance(x, str) and x.strip().isdigit())}
        save_extra_admins(config.resolved_admins_file, restored_admins)
        bot_data["extra_admins"] = restored_admins
        return f"admins.json dipulihkan ({len(restored_admins)} admin tambahan)."

    if clean_name == "tech_access.json":
        if not isinstance(parsed, dict):
            raise ValueError("Format tech_access.json harus berupa JSON object.")
        cleaned_techs = {
            str(k).strip(): v
            for k, v in parsed.items()
            if str(k).strip().isdigit() and isinstance(v, dict)
        }
        save_tech_users(config.schedules_file.parent, cleaned_techs)
        return f"tech_access.json dipulihkan ({len(cleaned_techs)} teknisi)."

    if not isinstance(parsed, dict):
        raise ValueError("Format presets.json harus berupa JSON object.")
    cleaned_presets = {
        str(k): [str(t) for t in v]
        for k, v in parsed.items()
        if isinstance(v, list) and v
    }
    save_tag_presets(config.resolved_presets_file, cleaned_presets)
    bot_data["tag_presets"] = cleaned_presets
    if scheduler is not None:
        register_jobs(scheduler, bot, bot_data.get("jobs", []), config, bot_data.get("known_groups"), cleaned_presets)
    return f"presets.json dipulihkan ({len(cleaned_presets)} preset tim)."


async def restore_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Mulai sesi restore backup JSON via tombol atau perintah /restore."""
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END

    prompt = (
        "<b>♻️ Restore Backup Konfigurasi</b>\n\n"
        "Kirim/upload salah satu file JSON hasil backup ke chat ini:\n"
        "• <code>schedules.json</code>\n"
        "• <code>groups.json</code>\n"
        "• <code>admins.json</code>\n"
        "• <code>presets.json</code>\n\n"
        "<i>Bot akan memvalidasi format JSON terlebih dahulu sebelum menimpa data saat ini.</i>"
    )
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(prompt, parse_mode="HTML", reply_markup=build_cancel_keyboard())
    elif update.message:
        await update.message.reply_html(prompt, reply_markup=build_cancel_keyboard())
    return RESTORE_UPLOAD


async def restore_receive_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.document:
        if update.message:
            await update.message.reply_text(
                "Silakan upload file dokumen JSON (contoh: schedules.json):",
                reply_markup=build_cancel_keyboard(),
            )
        return RESTORE_UPLOAD

    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END

    doc = update.message.document
    filename = doc.file_name or ""
    try:
        tg_file = await context.bot.get_file(doc.file_id)
        raw_bytes = bytes(await tg_file.download_as_bytearray())
        summary = restore_backup_file(config, filename, raw_bytes, context.bot_data, context.bot)
    except (ValueError, TelegramError) as exc:
        await update.message.reply_text(f"❌ Restore gagal: {exc}", reply_markup=build_cancel_keyboard())
        return RESTORE_UPLOAD

    await update.message.reply_html(
        f"<b>✅ Restore berhasil!</b>\n{html.escape(summary)}",
        reply_markup=build_back_menu_keyboard(),
    )
    return ConversationHandler.END


async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return
    count = await send_backup_files(update.effective_chat.id, context.bot, config)
    markup = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("♻️ Restore Backup (Upload JSON)", callback_data="backup:restore")],
            [InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data="menu:home")],
        ]
    )
    await update.message.reply_html(
        f"💾 <b>Backup selesai!</b> {count} file konfigurasi telah dikirim.",
        reply_markup=markup,
    )


async def cmd_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return
    history = load_delivery_history(config.resolved_history_file)
    text, markup = format_history_menu(history)
    await update.message.reply_html(text, reply_markup=markup)


async def cmd_presets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return
    presets: dict[str, list[str]] = context.bot_data.get("tag_presets", {})
    text, markup = format_presets_menu(presets)
    await update.message.reply_html(text, reply_markup=markup)


async def cmd_targets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return
    known_groups: dict[str, dict[str, str]] = context.bot_data.get("known_groups", {})
    text, markup = format_targets_menu(known_groups)
    await update.message.reply_html(text, reply_markup=markup)


async def admin_add_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    await query.answer()

    await query.edit_message_text(
        "<b>➕ Tambah Admin Baru</b>\n\n"
        "Ketik <b>User ID Telegram</b> orang yang ingin diberi akses bot "
        "(boleh lebih dari satu dipisah koma, contoh: <code>123456789, 987654321</code>).\n\n"
        "<i>Tips: Suruh orang tersebut klik Start di bot — bot akan menampilkan User ID mereka di pesan akses ditolak.</i>",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return ADMIN_ADD_ID


async def admin_add_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return ADMIN_ADD_ID

    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END

    try:
        new_ids = parse_user_ids(update.message.text)
    except ValueError as exc:
        await update.message.reply_text(str(exc), reply_markup=build_cancel_keyboard())
        return ADMIN_ADD_ID

    extra_admins: set[int] = set(context.bot_data.get("extra_admins", set()))
    extra_admins.update(new_ids)
    save_extra_admins(config.resolved_admins_file, extra_admins)
    context.bot_data["extra_admins"] = extra_admins

    text, markup = format_admins_menu(config, extra_admins)
    await update.message.reply_html(
        f"<b>✅ Berhasil menambahkan admin:</b> <code>{new_ids}</code>\n\n{text}",
        reply_markup=markup,
    )
    return ConversationHandler.END


async def handle_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    config: BotConfig = context.bot_data["config"]
    data = query.data

    # Tombol konfirmasi '✅ Sudah Dikerjakan' di grup boleh diklik oleh anggota grup (non-admin sekalipun)
    if data == "ack:noop":
        await query.answer("Tugas ini sudah ditandai selesai.")
        return

    if data.startswith("ack:done:"):
        job_id = data.split(":", 2)[2]
        user = update.effective_user
        actor = extract_chat_title(user) if user else "Anggota"
        now = datetime.now(config.tzinfo)
        today_str = now.strftime("%Y-%m-%d")

        async with _get_loop_lock(_STATE_FILE_LOCKS):
            state = load_runtime_state(config.resolved_state_file)
            state.setdefault("ack_dates", {})[job_id] = today_str
            save_runtime_state(config.resolved_state_file, state)

        append_delivery_history(
            config.resolved_history_file,
            {
                "timestamp": now.strftime("%d/%m %H:%M:%S %Z"),
                "job_id": job_id,
                "job_name": f"Selesai oleh {actor}",
                "chat_id": str(update.effective_chat.id if update.effective_chat else "-"),
                "status": "ok",
                "error": f"Ditandai selesai oleh {actor}",
            },
        )
        done_label = f"✅ Dikerjakan oleh {actor[:18]} ({now.strftime('%H:%M')})"
        try:
            await query.edit_message_reply_markup(
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(done_label, callback_data="ack:noop")]])
            )
        except TelegramError:
            pass
        await query.answer(f"✅ Ditandai selesai oleh {actor}! Pengingat hari ini dijeda.", show_alert=False)
        return

    _tech_cb_ok = (
        data == "menu:home"
        or data.startswith("prov:ont:doreboot:")
        or data.startswith("ops:page:")
        or data in ("ops:resetfilter", "ops:backpicker", "ops:statusref", "ops:addwo:pick", "sto:frompicker", "tech:otpunlink")
        or data.startswith("ops:pick:")
        or data.startswith("ops:confirm:")
        or data.startswith("sto:tog:")
        or data.startswith("sto:all:")
    )
    if not is_admin(update, config, context.bot_data):
        if not (_tech_cb_ok and is_tech_allowed(update, config, context.bot_data)):
            await deny_access(update)
            return

    await query.answer()
    scheduler: AsyncIOScheduler = context.bot_data["scheduler"]

    if data == "menu:home":
        if context.user_data is not None:
            context.user_data["active_division"] = None
        if not is_admin(update, config, context.bot_data):
            tech_info = get_tech_user(update, config) or {}
            t_lbl = tech_info.get("name") or (update.effective_user.full_name if update.effective_user else "Teknisi")
            t_nik = tech_info.get("nik") or "-"
            t_sto = tech_info.get("sto") or "-"
            t_div = tech_info.get("division") or "-"
            assign_desc = "Assign WO / AO / SC" if t_div == "PROVISIONING" else "Assign INC"
            await query.edit_message_text(
                f"<b>👷 Menu Teknisi — {html.escape(t_lbl)}</b>\n"
                f"🪪 NIK: <code>{html.escape(t_nik)}</code> | 🏢 STO: <b>{html.escape(t_sto)}</b> | 📂 <b>{html.escape(t_div)}</b>\n\n"
                "Akses Anda khusus untuk:\n"
                f"• <b>{assign_desc}</b> (terkunci ke profil &amp; STO Anda)\n"
                "• <b>Ukur / Restart ONT</b>",
                parse_mode="HTML",
                reply_markup=build_tech_menu_keyboard(tech_info, otp_linked=_tech_otp_linked(update, config)),
            )
            if getattr(context, "bot", None) and update.effective_chat and query.message:
                await replace_previous_wo_messages(
                    context.bot,
                    config.schedules_file.parent,
                    f"MAIN_MENU:{update.effective_chat.id}",
                    [{"chat_id": update.effective_chat.id, "message_id": query.message.message_id}],
                )
            return
        text = format_main_menu_text(update, config, len(scheduler.get_jobs()))
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=build_main_menu_keyboard())
            if getattr(context, "bot", None) and update.effective_chat and query.message:
                await replace_previous_wo_messages(
                    context.bot,
                    config.schedules_file.parent,
                    f"MAIN_MENU:{update.effective_chat.id}",
                    [{"chat_id": update.effective_chat.id, "message_id": query.message.message_id}],
                )
        except BadRequest:
            if update.effective_chat:
                sent_fb = await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=build_main_menu_keyboard(),
                )
                if getattr(sent_fb, "message_id", None):
                    await replace_previous_wo_messages(
                        context.bot,
                        config.schedules_file.parent,
                        f"MAIN_MENU:{update.effective_chat.id}",
                        [{"chat_id": update.effective_chat.id, "message_id": sent_fb.message_id}],
                    )
        return

    if data == "tech:otpunlink":
        user = update.effective_user
        if user:
            fwd: AutoOtpForwarder | None = context.bot_data.get("otp_forwarder")
            if fwd is not None:
                fwd.stop_tech_listener(str(user.id))
            else:
                sess_all = load_tech_otp_sessions(config.schedules_file.parent)
                sess_all.pop(str(user.id), None)
                from otp_forwarder import save_tech_otp_sessions
                save_tech_otp_sessions(config.schedules_file.parent, sess_all)
            tech_info = get_tech_user(update, config) or {}
            await query.edit_message_text(
                "🔌 <b>Sesi Auto-OTP Anda sudah diputuskan.</b>\n"
                "Bot tidak lagi memantau OTP dari akun Telegram Anda.",
                parse_mode="HTML",
                reply_markup=build_tech_menu_keyboard(tech_info, otp_linked=False),
            )
        return

    if data == "otp:menu" or data in ("otp:toggle", "otp:togglesrc", "otp:toggledm", "otp:togglebcast", "otp:toggleadm", "otp:cleargroups") or data.startswith("otp:grp:"):
        state_dir = config.schedules_file.parent
        cfg_otp = load_otp_config(state_dir)
        if data == "otp:toggle":
            cfg_otp["enabled"] = not bool(cfg_otp.get("enabled", True))
            save_otp_config(state_dir, cfg_otp)
        elif data == "otp:togglesrc":
            cfg_otp["source_mode"] = "all" if str(cfg_otp.get("source_mode") or "dns_only") == "dns_only" else "dns_only"
            save_otp_config(state_dir, cfg_otp)
        elif data == "otp:toggledm":
            cfg_otp["send_to_tech_dm"] = not bool(cfg_otp.get("send_to_tech_dm", True))
            save_otp_config(state_dir, cfg_otp)
        elif data == "otp:togglebcast":
            cfg_otp["broadcast_all_techs"] = not bool(cfg_otp.get("broadcast_all_techs", True))
            save_otp_config(state_dir, cfg_otp)
        elif data == "otp:toggleadm":
            cfg_otp["send_to_admins"] = not bool(cfg_otp.get("send_to_admins", True))
            save_otp_config(state_dir, cfg_otp)
        elif data == "otp:cleargroups":
            cfg_otp["target_chat_ids"] = []
            save_otp_config(state_dir, cfg_otp)
        elif data.startswith("otp:grp:"):
            cid_t = data.split(":", 2)[2].strip()
            cur_list = [str(c) for c in (cfg_otp.get("target_chat_ids") or [])]
            if cid_t in cur_list:
                cur_list.remove(cid_t)
            else:
                cur_list.append(cid_t)
            cfg_otp["target_chat_ids"] = cur_list
            save_otp_config(state_dir, cfg_otp)
        txt, markup = format_otp_menu(state_dir, context.bot_data.get("known_groups", {}))
        try:
            await query.edit_message_text(txt, parse_mode="HTML", reply_markup=markup)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
        return

    if data == "tech:menu":
        txt, markup = format_techs_menu(config.schedules_file.parent)
        await query.edit_message_text(txt, parse_mode="HTML", reply_markup=markup)
        return

    if data.startswith("tech:approve:"):
        uid_app = data.split(":", 2)[2].strip()
        state_dir = config.schedules_file.parent
        pending = load_tech_pending(state_dir)
        pinfo = pending.pop(uid_app, None)
        if not pinfo:
            txt, markup = format_techs_menu(state_dir)
            await query.edit_message_text(f"ℹ️ Pengajuan <code>{html.escape(uid_app)}</code> sudah diproses.\n\n{txt}", parse_mode="HTML", reply_markup=markup)
            return
        save_tech_pending(state_dir, pending)
        techs = load_tech_users(state_dir)
        techs[uid_app] = {
            "name": pinfo.get("name") or "",
            "nik": pinfo.get("nik") or "",
            "sto": pinfo.get("sto") or "",
            "division": pinfo.get("division") or "",
            "username": pinfo.get("username") or "",
            "approved_at": datetime.now(config.tzinfo).isoformat(timespec="seconds"),
        }
        save_tech_users(state_dir, techs)
        try:
            await context.bot.set_my_commands(
                get_tech_commands(techs[uid_app].get("division") or ""),
                scope=BotCommandScopeChat(chat_id=int(uid_app)),
            )
        except Exception:
            pass
        try:
            await context.bot.send_message(
                chat_id=int(uid_app),
                text=(
                    "✅ <b>Verifikasi Teknisi Disetujui!</b>\n\n"
                    f"• Nama: <b>{html.escape(techs[uid_app]['name'])}</b>\n"
                    f"• NIK: <code>{html.escape(techs[uid_app]['nik'])}</code>\n"
                    f"• STO: <b>{html.escape(techs[uid_app]['sto'])}</b>\n"
                    f"• Divisi: <b>{html.escape(techs[uid_app]['division'])}</b>\n\n"
                    "Silakan gunakan menu teknisi di bawah ini:"
                ),
                parse_mode="HTML",
                reply_markup=build_tech_menu_keyboard(techs[uid_app]),
            )
        except Exception as exc:
            logger.warning("Gagal kirim notifikasi approval ke teknisi %s: %s", uid_app, exc)
        txt, markup = format_techs_menu(state_dir)
        await query.edit_message_text(
            f"✅ Teknisi <b>{html.escape(techs[uid_app]['name'])}</b> ({html.escape(techs[uid_app]['sto'])} / {html.escape(techs[uid_app]['division'])}) disetujui.\n\n{txt}",
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    if data.startswith("tech:reject:"):
        uid_rej = data.split(":", 2)[2].strip()
        state_dir = config.schedules_file.parent
        pending = load_tech_pending(state_dir)
        pinfo = pending.pop(uid_rej, None)
        save_tech_pending(state_dir, pending)
        if pinfo:
            try:
                await context.bot.send_message(
                    chat_id=int(uid_rej),
                    text=(
                        "❌ <b>Pengajuan Verifikasi Teknisi Ditolak.</b>\n"
                        "Pastikan Nama, NIK, STO, dan Divisi benar lalu daftar ulang lewat /menu."
                    ),
                    parse_mode="HTML",
                )
            except Exception as exc:
                logger.warning("Gagal kirim notifikasi reject ke teknisi %s: %s", uid_rej, exc)
        txt, markup = format_techs_menu(state_dir)
        await query.edit_message_text(
            f"❌ Pengajuan <code>{html.escape(uid_rej)}</code> ditolak.\n\n{txt}",
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    if data.startswith("tech:del:"):
        uid_del = data.split(":", 2)[2].strip()
        techs = load_tech_users(config.schedules_file.parent)
        if uid_del in techs:
            techs.pop(uid_del, None)
            save_tech_users(config.schedules_file.parent, techs)
        txt, markup = format_techs_menu(config.schedules_file.parent)
        await query.edit_message_text(txt, parse_mode="HTML", reply_markup=markup)
        return

    if data in ("menu:setting", "menu:autosender"):
        if context.user_data is not None:
            context.user_data["active_division"] = None
        await query.edit_message_text(
            "<b>⚙️ Setting — Telegram AutoSender</b>\n\n"
            f"📅 Total jadwal aktif: <b>{len(scheduler.get_jobs())}</b>\n"
            "Kelola semua jadwal, target grup, preset tim, admin, dan backup di bawah ini:",
            parse_mode="HTML",
            reply_markup=build_autosender_menu_keyboard(),
        )
        return

    if data == "menu:provisioning":
        if context.user_data is not None:
            context.user_data["active_division"] = "provisioning"
        chat_id = update.effective_chat.id if update.effective_chat else "N/A"
        div_count = sum(1 for j in context.bot_data.get("jobs", []) if (j.division or "") == "provisioning")
        prov_txt = (
            "<b>📦 Menu Provisioning</b>\n\n"
            "Terintegrasi dengan aplikasi <b>ADING Mobile → WFM FLOW</b>.\n"
            f"📅 Jadwal tersimpan (Provisioning): <b>{div_count}</b>\n"
            f"🆔 Chat ID aktif: <code>{chat_id}</code>\n\n"
            "Pilih menu Provisioning di bawah ini:"
        )
        try:
            await query.edit_message_text(prov_txt, parse_mode="HTML", reply_markup=build_provisioning_menu_keyboard())
        except BadRequest:
            if update.effective_chat:
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=prov_txt,
                    parse_mode="HTML",
                    reply_markup=build_provisioning_menu_keyboard(),
                )
        return

    if data in ("sto:menu", "sto:frompicker"):
        selected = load_sto_filter(config.schedules_file.parent)
        txt, markup = render_sto_filter_menu(selected, from_picker=(data == "sto:frompicker"))
        try:
            await query.edit_message_text(txt, parse_mode="HTML", reply_markup=markup)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
        return

    if data.startswith("sto:tog:") or data.startswith("sto:all:"):
        parts = data.split(":")
        ctx_mode = parts[-1] if parts else "menu"
        if data.startswith("sto:all:"):
            selected = list(AVAILABLE_STOS)
        else:
            target_sto = parts[2].upper() if len(parts) > 2 else ""
            selected = load_sto_filter(config.schedules_file.parent)
            if target_sto in selected:
                if len(selected) > 1:
                    selected = [s for s in selected if s != target_sto]
            elif target_sto in AVAILABLE_STOS:
                selected.append(target_sto)
        save_sto_filter(config.schedules_file.parent, selected)
        txt, markup = render_sto_filter_menu(selected, from_picker=(ctx_mode == "picker"))
        try:
            await query.edit_message_text(txt, parse_mode="HTML", reply_markup=markup)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
        return

    if data == "ops:statusref":
        chat = update.effective_chat
        if chat:
            last = (context.bot_data.get("ops_status_last") or {}).get(chat.id)
            if not last or not last.get("query"):
                await query.edit_message_text(
                    "Sesi cek status sudah berakhir. Gunakan /cek lagi.",
                    reply_markup=build_back_menu_keyboard(),
                )
                return
            await query.edit_message_text(
                f"⏳ <b>Memperbarui status</b> <code>{html.escape(last['query'])}</code>...",
                parse_mode="HTML",
            )
            _spawn_ops_status_task(
                context,
                chat.id,
                query.message,
                last["query"],
                origin=last.get("origin") or "prov",
                is_tech_only=bool(last.get("is_tech_only")),
            )
        return

    if data == "ops:backpicker" or data.startswith("ops:page:") or data == "ops:resetfilter":
        chat = update.effective_chat
        if chat:
            sess = context.bot_data.get("ops_pending", {}).get(chat.id)
            if not sess:
                await query.edit_message_text(
                    "Sesi Assign Lensa Ops sudah berakhir. Mulai lagi dengan /assign.",
                    reply_markup=build_back_menu_keyboard(),
                )
                return
            if data == "ops:backpicker":
                if not sess.get("tech_locked"):
                    active_stos = load_sto_filter(config.schedules_file.parent)
                    raw_techs = sess.get("all_technicians") or sess.get("technicians") or []
                    sess["technicians"] = filter_technicians_by_sto(raw_techs, active_stos)
                    sess["sto_filter"] = active_stos
                page = 0
            elif data == "ops:resetfilter":
                if not sess.get("tech_locked"):
                    sess["filter"] = ""
                page = 0
            else:
                try:
                    page = max(0, int(data.split(":", 2)[2]))
                except ValueError:
                    page = 0
            sess["page"] = page
            text, markup = _render_ops_picker_view(sess)
            try:
                await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
            except BadRequest as exc:
                if "Message is not modified" not in str(exc):
                    raise
        return

    if data == "ops:addwo:pick":
        chat = update.effective_chat
        if chat:
            sess = context.bot_data.get("ops_pending", {}).get(chat.id)
            if not sess:
                await query.edit_message_text(
                    "Sesi Add WO sudah berakhir. Mulai lagi dari menu Assurance.",
                    reply_markup=build_back_menu_keyboard(),
                )
                return
            text, markup = _render_ops_picker_view(sess)
            try:
                await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
            except BadRequest as exc:
                if "Message is not modified" not in str(exc):
                    raise
        return

    if data.startswith("ops:pick:"):
        chat = update.effective_chat
        if chat:
            sess = context.bot_data.get("ops_pending", {}).get(chat.id)
            if not sess:
                await query.edit_message_text(
                    "Sesi Assign Lensa Ops sudah berakhir. Mulai lagi dengan /assign.",
                    reply_markup=build_back_menu_keyboard(),
                )
                return
            try:
                idx = int(data.split(":", 2)[2])
            except ValueError:
                return
            techs: list[dict[str, str]] = sess.get("technicians") or []
            if not (0 <= idx < len(techs)):
                return
            chosen = techs[idx]
            sess["chosen"] = chosen
            page_now = max(0, int(sess.get("page") or 0))
            await query.edit_message_text(
                "📝 <b>Konfirmasi Assign Lensa Ops</b>\n\n"
                f"📋 Order: <code>{html.escape(str(sess.get('query') or ''))}</code>\n"
                f"🏢 STO: <code>{html.escape(str(sess.get('sto') or '-'))}</code>\n"
                f"👷 Teknisi: <b>{html.escape(chosen['label'])}</b>\n\n"
                "Pilih cepat <b>Alasan Reassign</b> atau ketik alasan sendiri:",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "✅ Assign / Reassign (WO tidak bisa di pickup)",
                                callback_data="ops:confirm:Lain-lain: WO tidak bisa di pickup",
                            ),
                        ],
                        [
                            InlineKeyboardButton("✍️ Ketik Alasan Lain", callback_data="ops:reason"),
                            InlineKeyboardButton("⬅️ Pilih Teknisi Lain", callback_data=f"ops:page:{page_now}"),
                        ],
                    ]
                ),
            )
        return

    if data.startswith("ops:history:"):
        parts = data.split(":")
        origin = parts[2] if len(parts) >= 3 and parts[2] in ("prov", "assur") else "prov"
        f_mode = parts[3] if len(parts) >= 4 and parts[3] in ("all", "ok", "fail") else "all"
        try:
            page_i = max(0, int(parts[4])) if len(parts) >= 5 else 0
        except ValueError:
            page_i = 0
        hist_html, hist_kb = format_ops_assign_history_view(
            config.schedules_file.parent,
            filter_mode=f_mode,
            origin=origin,
            page=page_i,
        )
        try:
            await query.edit_message_text(hist_html, parse_mode="HTML", reply_markup=hist_kb)
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise
        return

    if data.startswith("ops:confirm:"):
        chat = update.effective_chat
        if chat:
            sess = context.bot_data.get("ops_pending", {}).get(chat.id)
            chosen = sess.get("chosen") if sess else None
            if not sess or not chosen:
                await query.edit_message_text(
                    "Sesi Assign Lensa Ops sudah berakhir. Mulai lagi dengan /assign.",
                    reply_markup=build_back_menu_keyboard(),
                )
                return
            reason_text = data.split(":", 2)[2].strip() or "Lain-lain: WO tidak bisa di pickup"
            await query.edit_message_text(
                f"⏳ <b>Menugaskan</b> <code>{html.escape(str(sess.get('query') or ''))}</code> "
                f"ke <b>{html.escape(chosen['label'])}</b>\n"
                f"📝 Alasan Reassign : <code>{html.escape(reason_text)}</code>...",
                parse_mode="HTML",
            )
            _spawn_ops_assign_task(
                context,
                chat.id,
                query.message,
                sess["order"],
                str(sess.get("query") or ""),
                str(sess.get("sto") or ""),
                chosen["value"],
                chosen["label"],
                origin=str(sess.get("origin") or "prov"),
                reason=reason_text,
            )
        return

    if data.startswith("prov:ont:doreboot:"):
        no_inet = data.split(":", 3)[3].strip()
        chat = update.effective_chat
        if chat and no_inet:
            status_msg = await context.bot.send_message(
                chat_id=chat.id,
                text=f"⏳ <b>Me-restart ONT</b> <code>{html.escape(no_inet)}</code> via I-Booster...",
                parse_mode="HTML",
            )
            _spawn_ont_task(context, chat.id, status_msg, no_inet, do_reboot=True, allow_fast_reboot=True)
        return

    if data == "prov:psblist":
        psb_text = format_psb_daily_list(config.schedules_file.parent, config.tzinfo)
        try:
            await query.edit_message_text(
                f"<pre>{html.escape(psb_text)}</pre>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("🔄 Refresh", callback_data="prov:psblist"),
                            InlineKeyboardButton("📥 Sync Channel", callback_data="prov:psblist:sync"),
                        ],
                        [
                            InlineKeyboardButton("📤 Kirim ke Chat", callback_data="prov:psblist:send"),
                            InlineKeyboardButton("🗑️ Reset Hari Ini", callback_data="prov:psblist:reset"),
                        ],
                        [
                            InlineKeyboardButton("⬅️ Kembali ke Provisioning", callback_data="menu:provisioning"),
                            InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                        ],
                    ]
                ),
            )
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
        return

    if data == "prov:rekap_xlsx":
        await query.edit_message_text(
            "<b>📊 Rekap Lengkap Provisioning (Excel &amp; Google Sheets)</b>\n\n"
            "• <b>Export Excel (.xlsx):</b> Ambil data dari <b>TEAM PT 1 NUNUKAN</b> &amp; <b>SONIC PT.1 NUNUKAN</b> sesuai format tab <b>PSB PROVI</b>.\n"
            "• <b>Google Sheets:</b> Sync update ADING (NNK &amp; SNY) ke tab masing-masing teknisi atau buka langsung ke-2 Google Sheet Rekap.\n\n"
            "Pilih aksi di bawah ini:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("📅 Excel Hari Ini", callback_data="prov:rekap_xlsx:today"),
                        InlineKeyboardButton("⏮️ Excel Kemarin", callback_data="prov:rekap_xlsx:yesterday"),
                    ],
                    [
                        InlineKeyboardButton("🗓️ Excel 7 Hari", callback_data="prov:rekap_xlsx:7d"),
                        InlineKeyboardButton("📆 Excel Bulan Ini", callback_data="prov:rekap_xlsx:month"),
                    ],
                    [
                        InlineKeyboardButton("📆 Excel Bulan Lalu", callback_data="prov:rekap_xlsx:prev_month"),
                        InlineKeyboardButton("📅 Filter Tanggal (Custom)", callback_data="prov:rekap_xlsx:custom"),
                    ],
                    [
                        InlineKeyboardButton("🔄 Sync GSheet Teknisi (3 Hari)", callback_data="prov:gsheet_sync:tech"),
                        InlineKeyboardButton("📅 GSheet Teknisi (Custom)", callback_data="prov:gsheet_sync:custom"),
                    ],
                    [
                        InlineKeyboardButton("📗 GSheet 1 (PSB PROVI)", url=PSB_GSHEET_MAIN_URL),
                        InlineKeyboardButton("📗 GSheet 2 (Per Teknisi)", url=PSB_GSHEET_URL),
                    ],
                    [
                        InlineKeyboardButton("⬅️ Kembali ke Provisioning", callback_data="menu:provisioning"),
                        InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                    ],
                ]
            ),
        )
        return

    if data == "prov:gsheet_sync:tech":
        await query.edit_message_text(
            "⏳ <b>Menyinkronkan update ADING (NNK &amp; SNY) 3 hari terakhir ke Google Sheet Per Teknisi...</b>",
            parse_mode="HTML",
        )
        try:
            sres = await sync_recent_ading_group_to_gsheet(
                config.schedules_file.parent,
                config.tzinfo,
                ADING_AUTO_ASSIGN_GROUP_ID,
                days=3,
                tech_users=load_tech_users(config.schedules_file.parent),
            )
            await query.edit_message_text(
                "✅ <b>Sinkronisasi ADING → Google Sheet Teknisi Selesai!</b>\n\n"
                f"📋 Order terdeteksi (3 hari): <b>{sres['total_found']}</b>\n"
                f"🆕 Baru masuk ke GSheet: <b>{sres['sent']}</b>\n"
                f"⏭️ Sudah ada (skip): <b>{sres['skipped']}</b>\n"
                f"❌ Gagal: <b>{sres['failed']}</b>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("📗 GSheet 1 (PSB PROVI)", url=PSB_GSHEET_MAIN_URL),
                            InlineKeyboardButton("📗 GSheet 2 (Per Teknisi)", url=PSB_GSHEET_URL),
                        ],
                        [
                            InlineKeyboardButton("⬅️ Kembali ke Rekap PSB", callback_data="prov:rekap_xlsx"),
                            InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                        ],
                    ]
                ),
            )
        except Exception as exc:
            await query.edit_message_text(
                f"❌ <b>Gagal sinkronisasi ke Google Sheet:</b>\n<code>{html.escape(str(exc)[:220])}</code>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Kembali ke Rekap PSB", callback_data="prov:rekap_xlsx")]]
                ),
            )
        return

    if data.startswith("prov:rekap_xlsx:") and data != "prov:rekap_xlsx:custom":
        range_mode = data.split(":", 2)[2].strip() or "today"
        chat = update.effective_chat
        if chat:
            await query.edit_message_text(
                "⏳ <b>Mengambil data dari grup TEAM PT 1 NUNUKAN &amp; SONIC PT.1 NUNUKAN...</b>\n"
                "Mohon tunggu sebentar, file Excel sedang dibuat.",
                parse_mode="HTML",
            )
            _spawn_provi_rekap_task(context, chat.id, query.message, range_mode)
        return

    if data.startswith("chk:list:") or data.startswith("chk:refresh:"):
        parts = data.split(":")
        is_refresh = data.startswith("chk:refresh:")
        division = parts[2] if len(parts) > 2 else "provisioning"
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        status_filter = parts[4] if len(parts) > 4 else "all"
        if _normalize_checklist_division(division) == "assurance":
            today_key = datetime.now(config.tzinfo).strftime("%Y-%m-%d")
            need_sync = is_refresh or _load_assurance_closing_cache(config.schedules_file.parent, today_key) is None
            if need_sync:
                try:
                    await query.edit_message_text(
                        "⏳ <b>Menyinkronkan tiket masuk &amp; closing dari 3 grup Assurance...</b>",
                        parse_mode="HTML",
                    )
                except TelegramError:
                    pass
                await fetch_assurance_closing_report(
                    config.tzinfo,
                    detail=False,
                    state_dir=config.schedules_file.parent,
                    force_refresh=True,
                )
        text, markup = render_checklist_list_view(
            config.schedules_file.parent,
            config.tzinfo,
            division,
            page=page,
            status_filter=status_filter,
        )
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
        return

    if data.startswith("chk:open:"):
        parts = data.split(":")
        division = parts[2] if len(parts) > 2 else "provisioning"
        idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        text, markup = render_checklist_detail_view(config.schedules_file.parent, config.tzinfo, division, idx)
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
        return

    if data.startswith("chk:ltog:"):
        parts = data.split(":")
        division = parts[2] if len(parts) > 2 else "provisioning"
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        idx = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
        field = parts[5] if len(parts) > 5 else "done_progress"
        status_filter = parts[6] if len(parts) > 6 else "all"
        toggle_checklist_option(config.schedules_file.parent, config.tzinfo, division, idx, field)
        text, markup = render_checklist_list_view(
            config.schedules_file.parent,
            config.tzinfo,
            division,
            page=page,
            status_filter=status_filter,
        )
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
        return

    if data.startswith("chk:tog:"):
        parts = data.split(":")
        division = parts[2] if len(parts) > 2 else "provisioning"
        idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        field = parts[4] if len(parts) > 4 else "done_progress"
        toggle_checklist_option(config.schedules_file.parent, config.tzinfo, division, idx, field)
        text, markup = render_checklist_detail_view(config.schedules_file.parent, config.tzinfo, division, idx)
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
        return

    if data.startswith("chk:recap:"):
        parts = data.split(":")
        division = parts[2] if len(parts) > 2 else "provisioning"
        recap_txt = format_checklist_recap_text(config.schedules_file.parent, config.tzinfo, division)
        if len(parts) > 3 and parts[3] == "send":
            chat = update.effective_chat
            if chat:
                sent_chk = await context.bot.send_message(chat_id=chat.id, text=recap_txt)
                await replace_previous_wo_messages(
                    context.bot,
                    config.schedules_file.parent,
                    f"CHK_RECAP:{division}:{chat.id}",
                    [{"chat_id": chat.id, "message_id": sent_chk.message_id}],
                )
            return
        try:
            await query.edit_message_text(
                f"<pre>{html.escape(recap_txt[:3950])}</pre>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton("📤 Kirim ke Chat Ini", callback_data=f"chk:recap:{division}:send")],
                        [
                            InlineKeyboardButton("⬅️ Daftar Order", callback_data=f"chk:list:{division}:0"),
                            InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                        ],
                    ]
                ),
            )
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
        return

    if data == "prov:psblist:sync":
        await query.edit_message_text("⏳ <b>Menyinkronkan order hari ini dari 7 channel teknisi...</b>", parse_mode="HTML")
        synced_cnt, psb_text = await sync_psb_list_from_channels(config.schedules_file.parent, config.tzinfo)
        await query.edit_message_text(
            f"✅ <i>Sinkronisasi selesai ({synced_cnt} order hari ini terbaca dari channel).</i>\n\n"
            f"<pre>{html.escape(psb_text)}</pre>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("🔄 Refresh", callback_data="prov:psblist"),
                        InlineKeyboardButton("📥 Sync Channel", callback_data="prov:psblist:sync"),
                    ],
                    [
                        InlineKeyboardButton("📤 Kirim ke Chat", callback_data="prov:psblist:send"),
                        InlineKeyboardButton("🗑️ Reset Hari Ini", callback_data="prov:psblist:reset"),
                    ],
                    [
                        InlineKeyboardButton("⬅️ Kembali ke Provisioning", callback_data="menu:provisioning"),
                        InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                    ],
                ]
            ),
        )
        return

    if data == "prov:psblist:send":
        chat = update.effective_chat
        if chat:
            psb_text = format_psb_daily_list(config.schedules_file.parent, config.tzinfo)
            sent_psb = await context.bot.send_message(chat_id=chat.id, text=psb_text)
            await replace_previous_wo_messages(
                context.bot,
                config.schedules_file.parent,
                f"PSB_LIST:{chat.id}",
                [{"chat_id": chat.id, "message_id": sent_psb.message_id}],
            )
        return

    if data == "prov:psblist:reset":
        reset_psb_daily_list(config.schedules_file.parent, config.tzinfo)
        psb_text = format_psb_daily_list(config.schedules_file.parent, config.tzinfo)
        await query.edit_message_text(
            f"✅ <i>List PSB hari ini direset.</i>\n\n<pre>{html.escape(psb_text)}</pre>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("🔄 Refresh", callback_data="prov:psblist"),
                        InlineKeyboardButton("📥 Sync Channel", callback_data="prov:psblist:sync"),
                    ],
                    [InlineKeyboardButton("📤 Kirim ke Chat", callback_data="prov:psblist:send")],
                    [
                        InlineKeyboardButton("⬅️ Kembali ke Provisioning", callback_data="menu:provisioning"),
                        InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                    ],
                ]
            ),
        )
        return

    if data == "cred:menu":
        from cred_store import load_service_credential

        sdir = config.schedules_file.parent
        ops_u = load_service_credential(sdir, "ops")[0] or os.getenv("OPS_USER", "").strip() or "-"
        flow_u = load_service_credential(sdir, "flow")[0] or os.getenv("FLOW_USER", "16830482").strip() or "-"
        oss_u = load_service_credential(sdir, "oss")[0] or os.getenv("OSS_USER", "").strip() or "-"
        lensa_w: LensaOntWorker = context.bot_data.setdefault("lensa_worker", LensaOntWorker(state_dir=sdir))
        lensa_u = os.getenv("LENSA_USER", "").strip()
        lensa_cf = lensa_w._cred_file()
        if lensa_cf is not None and lensa_cf.exists():
            try:
                lensa_saved = json.loads(lensa_cf.read_text(encoding="utf-8"))
                if isinstance(lensa_saved, dict) and str(lensa_saved.get("user") or "").strip():
                    lensa_u = str(lensa_saved["user"]).strip()
            except Exception:
                pass
        lensa_u = lensa_u or "-"
        await query.edit_message_text(
            "<b>🔑 Kelola Password Login Web &amp; Aplikasi</b>\n\n"
            f"• <b>Lensa Ops / TACC:</b> <code>{html.escape(ops_u)}</code>\n"
            f"• <b>I-Booster / Lensa-Chat:</b> <code>{html.escape(lensa_u)}</code>\n"
            f"• <b>WFM FLOW:</b> <code>{html.escape(flow_u)}</code>\n"
            f"• <b>OSS / NOSSA Incident:</b> <code>{html.escape(oss_u)}</code>\n\n"
            "Pilih layanan yang ingin diperbarui passwordnya:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔑 Ganti Password TACC / Lensa Ops", callback_data="cred:set:ops")],
                    [InlineKeyboardButton("🔑 Ganti Password I-Booster / Lensa-Chat", callback_data="cred:set:lensa")],
                    [InlineKeyboardButton("🔑 Ganti Password WFM FLOW", callback_data="cred:set:flow")],
                    [InlineKeyboardButton("🔑 Ganti Password OSS / NOSSA", callback_data="cred:set:oss")],
                    [
                        InlineKeyboardButton("⬅️ Kembali ke Setting", callback_data="menu:setting"),
                        InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                    ],
                ]
            ),
        )
        return

    if data == "prov:wfmstatus":
        worker: WfmFlowWorker | None = context.bot_data.get("wfm_worker")
        st = worker.get_status() if worker else {"session_active": False, "waiting_for_otp": False, "last_keepalive_at": "-", "dispatches_today": 0}
        if st.get("waiting_for_otp"):
            ses_lbl = "🟡 Menunggu /otp"
        elif st.get("session_active"):
            ses_lbl = "🟢 Aktif (Terkunci 24/7)"
        else:
            ses_lbl = "🔴 Belum Login / Butuh /otp"

        known_groups = context.bot_data.get("known_groups", {})
        ch_lines: list[str] = []
        for cid_str, info in known_groups.items():
            ctype = str(info.get("type") or "").lower()
            if ctype in ("channel", "group", "supergroup") or str(cid_str).startswith("-"):
                title = html.escape(str(info.get("title") or cid_str))
                ch_lines.append(f"• {title} (<code>{cid_str}</code>)")
        ch_preview = "\n".join(ch_lines[:20]) if ch_lines else "<i>Belum ada channel terdeteksi.</i>"
        if len(ch_lines) > 20:
            ch_preview += f"\n<i>...dan {len(ch_lines) - 20} channel lainnya.</i>"

        try:
            await query.edit_message_text(
                "<b>🖥️ Status WFM FLOW Standalone</b>\n\n"
                f"• Sesi FLOW: <b>{ses_lbl}</b>\n"
                f"• Keep-Alive Terakhir: <code>{html.escape(str(st.get('last_keepalive_at', '-')))}</code>\n"
                f"• Dispatch Hari Ini: <b>{st.get('dispatches_today', 0)}</b> WO\n"
                f"• Channel/Grup Terdeteksi: <b>{len(ch_lines)}</b>\n\n"
                f"<b>Daftar Channel Teknisi:</b>\n{ch_preview}",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("🔄 Refresh Status", callback_data="prov:wfmstatus"),
                            InlineKeyboardButton("🔑 Ganti Password FLOW", callback_data="cred:set:flow"),
                        ],
                        [
                            InlineKeyboardButton("⬅️ Kembali ke Provisioning", callback_data="menu:provisioning"),
                            InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                        ],
                    ]
                ),
            )
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
        return

    if data in ("menu:ading", "ading:autoassign:toggle"):
        aa_state = load_ading_auto_assign_state(config.schedules_file.parent)
        if data == "ading:autoassign:toggle":
            aa_state["enabled"] = not bool(aa_state.get("enabled", True))
            save_ading_auto_assign_state(config.schedules_file.parent, aa_state)
        aa_on = bool(aa_state.get("enabled", True))
        chat_id = update.effective_chat.id if update.effective_chat else "N/A"
        thread_id = getattr(query.message, "message_thread_id", None) if query.message else None
        thread_line = f"\n🧵 Topic/Thread ID: <code>{thread_id}</code>" if thread_id is not None else ""
        aa_status_txt = "<b>AKTIF ✅</b>" if aa_on else "<b>NONAKTIF ❌</b>"
        await query.edit_message_text(
            "<b>📱 ADING Mobile — Auto-Dispatch WFM FLOW</b>\n\n"
            "<b>Alur Otomatis:</b>\n"
            "1. Klik <b>Dispatch / Redispatch</b> di aplikasi ADING Mobile\n"
            "2. Aplikasi otomatis klik <b>Salin</b> &amp; ambil <b>WONUM</b>\n"
            "3. Aplikasi buka <b>FLOW Telkom Akses</b> (sesi OTP tersimpan di background)\n"
            "4. Crop kartu <b>Workorder</b> &amp; kirim otomatis <b>SS + Data Salin</b> ke Telegram ini\n\n"
            f"<b>🤖 Auto-Assign Grup ADING - NUNUKAN:</b> {aa_status_txt}\n"
            f"📌 Grup: <code>{ADING_AUTO_ASSIGN_GROUP_ID}</code> (pemicu: <code>SN ONT</code> terisi)\n\n"
            "<b>Konfigurasi Tujuan Chat Ini:</b>\n"
            f"🆔 Chat ID: <code>{chat_id}</code>{thread_line}\n"
            "🤖 Bot: <code>@biarndalupa_bot</code>\n\n"
            "Gunakan tombol di bawah untuk download APK terbaru atau test koneksi:",
            parse_mode="HTML",
            reply_markup=build_ading_menu_keyboard(auto_assign_enabled=aa_on),
        )
        return

    if data == "prov:testchannels":
        await query.edit_message_text(
            "⏳ <b>Mengirim pesan tes ke 7 channel teknisi...</b>",
            parse_mode="HTML",
        )
        ok_count = 0
        result_lines = ["<b>📡 Hasil Tes Kirim 7 Channel Teknisi:</b>\n"]
        for tech_name, ch_id in ADING_TECH_CHANNELS.items():
            mention = ADING_TECH_MENTIONS.get(tech_name, "")
            mention_line = f"\n👷 {mention}" if mention else ""
            msg_text = (
                "✅ <b>Tes Koneksi Bot Auto-Dispatch ADING Mobile</b>\n"
                f"Channel Teknisi: <b>{html.escape(tech_name)}</b>\n"
                f"Status: Terhubung &amp; siap menerima order WFM FLOW.{mention_line}"
            )
            try:
                sent_msg = await context.bot.send_message(
                    chat_id=int(ch_id),
                    text=msg_text,
                    parse_mode="HTML",
                )
                await replace_previous_wo_messages(
                    context.bot,
                    config.schedules_file.parent,
                    f"TEST_CONN:{ch_id}",
                    [{"chat_id": int(ch_id), "message_id": sent_msg.message_id}],
                )
                ok_count += 1
                ch_title = sent_msg.chat.title or tech_name
                result_lines.append(
                    f"✅ <b>{html.escape(tech_name)}</b> (<code>{ch_id}</code>)\n"
                    f"   └ {html.escape(ch_title)} • msg #{sent_msg.message_id}"
                )
            except TelegramError as exc:
                result_lines.append(
                    f"❌ <b>{html.escape(tech_name)}</b> (<code>{ch_id}</code>)\n"
                    f"   └ <i>{html.escape(str(exc))}</i>"
                )
        result_lines.append(f"\n<b>Total Berhasil: {ok_count}/{len(ADING_TECH_CHANNELS)}</b>")
        await query.edit_message_text(
            "\n".join(result_lines),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔄 Tes Ulang 7 Channel", callback_data="prov:testchannels")],
                    [
                        InlineKeyboardButton("⬅️ Kembali ke Provisioning", callback_data="menu:provisioning"),
                        InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                    ],
                ]
            ),
        )
        return

    if data == "ading:techmap":
        known_groups: dict[str, dict[str, str]] = context.bot_data.get("known_groups", {})
        known_members: dict[str, dict[str, dict[str, str]]] = context.bot_data.get("known_members", {})
        personal_candidates: list[tuple[str, str]] = []
        for cid_str, info in known_groups.items():
            if info.get("type") in ("user", "private") or (cid_str.isdigit()):
                personal_candidates.append((str(info.get("title") or "").upper(), cid_str))
        for _scope, mems in known_members.items():
            for mkey, minfo in mems.items():
                lbl = str(minfo.get("label") or "").upper()
                tok = str(minfo.get("token") or "")
                m_uid = re.search(r"tg://user\?id=(\d+)", tok)
                uid_val = m_uid.group(1) if m_uid else (mkey if str(mkey).isdigit() else "")
                if uid_val:
                    personal_candidates.append((lbl, uid_val))

        mapping_lines: list[str] = []
        for tech_name, ch_id in ADING_TECH_CHANNELS.items():
            found_uid = ""
            t_tokens = [w for w in tech_name.upper().split() if len(w) >= 3]
            for cand_label, cand_uid in personal_candidates:
                if tech_name.upper() in cand_label or (t_tokens and all(tok in cand_label for tok in t_tokens[:2])):
                    found_uid = cand_uid
                    break
            if found_uid:
                mapping_lines.append(f"{tech_name}={ch_id},{found_uid}")
            else:
                mapping_lines.append(f"{tech_name}={ch_id}")

        block = "\n".join(mapping_lines)
        try:
            await query.edit_message_text(
                "<b>👷 Mapping Channel &amp; ID Pribadi Teknisi (ADING)</b>\n\n"
                "Salin blok di bawah ke menu <b>Pengaturan WFM → Mapping Teknisi</b> di ADING Mobile "
                "(format: <code>NAMA=CHANNEL_ID,ID_PRIBADI</code>):\n\n"
                f"<pre>{html.escape(block)}</pre>\n\n"
                "<i>Tips: pastikan <code>@biarndalupa_bot</code> sudah jadi Admin di semua channel teknisi "
                "dan masing-masing teknisi sudah klik /start di bot agar pesan pribadi bisa terkirim.</i>",
                parse_mode="HTML",
                reply_markup=build_ading_menu_keyboard(),
            )
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
        return

    if data == "ading:test":
        chat = update.effective_chat
        if chat:
            thread_id = getattr(query.message, "message_thread_id", None) if query.message else None
            send_kwargs: dict[str, Any] = {
                "chat_id": chat.id,
                "text": (
                    "✅ <b>Test Integrasi ADING Mobile → Provisioning Berhasil!</b>\n\n"
                    f"🆔 Chat ID: <code>{chat.id}</code>\n"
                    "Bot siap menerima kirim otomatis <b>SS Workorder FLOW + Data Salin</b> dari ADING Mobile."
                ),
                "parse_mode": "HTML",
            }
            if thread_id is not None:
                send_kwargs["message_thread_id"] = thread_id
            sent_test = await context.bot.send_message(**send_kwargs)
            await replace_previous_wo_messages(
                context.bot,
                config.schedules_file.parent,
                f"ADING_TEST:{chat.id}",
                [{"chat_id": chat.id, "message_id": sent_test.message_id}],
            )
        return

    if data in ("assur:closing", "assur:closing:detail", "assur:closing:refresh", "assur:closing:detail:refresh", "assur:closing:send", "assur:closing:detail:send"):
        is_detail = "detail" in data
        force_live = "refresh" in data
        if data in ("assur:closing:send", "assur:closing:detail:send"):
            chat = update.effective_chat
            if chat:
                rep = await fetch_assurance_closing_report(
                    config.tzinfo,
                    detail=is_detail,
                    state_dir=config.schedules_file.parent,
                    force_refresh=True,
                )
                msg_txt = rep["text"]
                if len(msg_txt) > 4000:
                    msg_txt = rep["summary_text"]
                sent_cl = await context.bot.send_message(chat_id=chat.id, text=msg_txt)
                await replace_previous_wo_messages(
                    context.bot,
                    config.schedules_file.parent,
                    f"ASSUR_CLOSING:{chat.id}",
                    [{"chat_id": chat.id, "message_id": sent_cl.message_id}],
                )
            return

        if force_live:
            try:
                await query.edit_message_text(
                    "⏳ <b>Menyinkronkan List Closing Tiket dari 3 grup Assurance (Area 1, 2, 3)...</b>",
                    parse_mode="HTML",
                )
            except BadRequest as exc:
                if "Message is not modified" not in str(exc):
                    raise
        rep = await fetch_assurance_closing_report(
            config.tzinfo,
            detail=is_detail,
            state_dir=config.schedules_file.parent,
            force_refresh=force_live,
        )
        disp = rep["text"]
        if len(disp) > 3950:
            disp = disp[:3900] + "\n... (terpotong, gunakan tampilan Ringkasan)"
        refresh_cb = "assur:closing:detail:refresh" if is_detail else "assur:closing:refresh"
        toggle_btn = (
            InlineKeyboardButton("📊 Ringkasan", callback_data="assur:closing")
            if is_detail
            else InlineKeyboardButton("📄 Rincian INC", callback_data="assur:closing:detail")
        )
        try:
            await query.edit_message_text(
                f"<pre>{html.escape(disp)}</pre>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("🔄 Refresh", callback_data=refresh_cb),
                            toggle_btn,
                        ],
                        [InlineKeyboardButton("📤 Kirim ke Chat Ini", callback_data="assur:closing:detail:send" if is_detail else "assur:closing:send")],
                        [
                            InlineKeyboardButton("⬅️ Kembali ke Assurance", callback_data="menu:assurance"),
                            InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                        ],
                    ]
                ),
            )
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
        return

    if data in ("oss:bridge:menu", "oss:bridge:start", "oss:bridge:stop"):
        if not _is_oss_owner(update):
            await deny_access(update)
            return
        ow: OssIncidentWorker = context.bot_data.setdefault(
            "oss_worker", OssIncidentWorker(config.schedules_file.parent)
        )
        if data == "oss:bridge:start":
            ow.set_bridge_enabled(True)
        elif data == "oss:bridge:stop":
            ow.set_bridge_enabled(False)
        st_lbl = "🟢 AKTIF" if ow.bridge_enabled else "🔴 NONAKTIF"
        pc_lbl = "✅ Terhubung (IP Indonesia)" if ow.is_bridge_connected() else "❌ Offline (PC belum menjalankan start_oss_bridge.bat)"
        txt = (
            "🖥️ <b>Kontrol OSS Bridge (Khusus Owner)</b>\n\n"
            f"• Status Bridge: <b>{st_lbl}</b>\n"
            f"• Koneksi PC Lokal: <b>{pc_lbl}</b>\n\n"
            "<i>Klik Start/Stop di bawah untuk mengaktifkan atau menjeda fallback OSS Incident pada menu Add WO.</i>"
        )
        toggle_btn = (
            InlineKeyboardButton("🔴 Stop OSS Bridge", callback_data="oss:bridge:stop")
            if ow.bridge_enabled
            else InlineKeyboardButton("🟢 Start OSS Bridge", callback_data="oss:bridge:start")
        )
        kb = InlineKeyboardMarkup(
            [
                [toggle_btn, InlineKeyboardButton("🔄 Refresh", callback_data="oss:bridge:menu")],
                [InlineKeyboardButton("🔑 Ganti Password OSS / NOSSA", callback_data="cred:set:oss")],
                [InlineKeyboardButton("⬅️ Kembali ke Assurance", callback_data="menu:assurance")],
            ]
        )
        try:
            await query.edit_message_text(txt, parse_mode="HTML", reply_markup=kb)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
        return

    if data == "menu:assurance":
        if context.user_data is not None:
            context.user_data["active_division"] = "assurance"
        div_count = sum(1 for j in context.bot_data.get("jobs", []) if (j.division or "") == "assurance")
        await query.edit_message_text(
            "<b>🛠️ Menu Assurance</b>\n\n"
            "Kelola jadwal pengingat, target grup, dan laporan operasional divisi <b>Assurance</b>.\n"
            f"📅 Jadwal tersimpan (Assurance): <b>{div_count}</b>\n\n"
            "Pilih menu di bawah ini:",
            parse_mode="HTML",
            reply_markup=build_assurance_menu_keyboard(show_oss_ctrl=_is_oss_owner(update)),
        )
        return

    if data == "menu:maintenance":
        if context.user_data is not None:
            context.user_data["active_division"] = "maintenance"
        div_count = sum(1 for j in context.bot_data.get("jobs", []) if (j.division or "") == "maintenance")
        await query.edit_message_text(
            "<b>🔧 Menu Maintenance</b>\n\n"
            "Kelola jadwal pengingat rutin, preset tim, dan target grup divisi <b>Maintenance</b>.\n"
            f"📅 Jadwal tersimpan (Maintenance): <b>{div_count}</b>\n\n"
            "Pilih menu di bawah ini:",
            parse_mode="HTML",
            reply_markup=build_maintenance_menu_keyboard(),
        )
        return

    if data == "menu:targets":
        known_groups: dict[str, dict[str, str]] = context.bot_data.get("known_groups", {})
        text, markup = format_targets_menu(known_groups)
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return

    if data == "tgtrefresh":
        known_groups = dict(context.bot_data.get("known_groups", {}))
        updated_count = 0
        for cid_str, info in list(known_groups.items()):
            parsed_id = parse_single_target_id(cid_str)
            final_id, title, rtype, fetched_ok, fetched_uname = await resolve_chat_target_details(
                context.bot,
                parsed_id,
                info.get("type", "other"),
                known_groups=known_groups,
            )
            if fetched_ok:
                if str(final_id) != cid_str:
                    forget_group(context.bot_data, cid_str)
                # Pertahankan custom title untuk user jika sudah diberi nama sendiri
                final_title = info.get("title") if (rtype in ("user", "private") and info.get("title") and info.get("title") != cid_str) else title
                remember_group(context.bot_data, final_id, final_title, rtype, username=fetched_uname)
                updated_count += 1
        refreshed = context.bot_data.get("known_groups", {})
        text, markup = format_targets_menu(refreshed)
        try:
            await query.edit_message_text(
                f"🔄 Refresh selesai! <b>{updated_count}</b> target &amp; username berhasil diperbarui dari Telegram.\n\n{text}",
                parse_mode="HTML",
                reply_markup=markup,
            )
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
        return

    if data.startswith("tgtdel:"):
        cid_str = data.split(":", 1)[1]
        forget_group(context.bot_data, cid_str)
        known_groups = context.bot_data.get("known_groups", {})
        text, markup = format_targets_menu(known_groups)
        await query.edit_message_text(
            f"🗑️ Target <code>{html.escape(cid_str)}</code> dihapus.\n\n{text}",
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    if data == "menu:admins":
        extra_admins: set[int] = context.bot_data.get("extra_admins", set())
        text, markup = format_admins_menu(config, extra_admins)
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return

    if data.startswith("admin:del:"):
        uid = int(data.split(":", 2)[2])
        if uid in config.admin_ids:
            await query.answer("Owner dari ADMIN_IDS tidak bisa dihapus.", show_alert=True)
            return
        extra_admins = set(context.bot_data.get("extra_admins", set()))
        extra_admins.discard(uid)
        save_extra_admins(config.resolved_admins_file, extra_admins)
        context.bot_data["extra_admins"] = extra_admins
        text, markup = format_admins_menu(config, extra_admins)
        await query.edit_message_text(
            f"🗑️ Admin <code>{uid}</code> dihapus.\n\n{text}",
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    if data == "menu:custom":
        await query.edit_message_text(
            "<b>✨ Custom Pesan &amp; Atur Waktu</b>\n\n"
            "Pilih aksi yang ingin kamu lakukan:\n"
            "• <b>➕ Buat Pesan Custom Baru</b> — input target, waktu bebas, dan isi pesan.\n"
            "• <b>✏️ Edit Pesan &amp; Waktu Jadwal</b> — ubah pesan atau waktu dari jadwal yang sudah ada.",
            parse_mode="HTML",
            reply_markup=build_custom_menu_keyboard(),
        )
        return

    if data == "menu:chatid":
        chat = update.effective_chat
        user = update.effective_user
        thread_id = getattr(query.message, "message_thread_id", None) if query.message else None
        thread_line = f"\n🧵 Topic ID: <code>{thread_id}</code>" if thread_id is not None else ""
        await query.edit_message_text(
            f"🆔 Chat ID: <code>{chat.id if chat else 'N/A'}</code>\n"
            f"📌 Tipe: <code>{chat.type if chat else 'N/A'}</code>\n"
            f"👤 User ID: <code>{user.id if user else 'N/A'}</code>{thread_line}",
            parse_mode="HTML",
            reply_markup=build_back_menu_keyboard(),
        )
        return

    if data == "menu:presets":
        presets: dict[str, list[str]] = context.bot_data.get("tag_presets", {})
        text, markup = format_presets_menu(presets)
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return

    if data.startswith("presetdel:"):
        idx = int(data.split(":", 1)[1])
        presets = dict(context.bot_data.get("tag_presets", {}))
        names = sorted(presets.keys(), key=str.lower)
        if 0 <= idx < len(names):
            removed = names[idx]
            presets.pop(removed, None)
            save_tag_presets(config.resolved_presets_file, presets)
            context.bot_data["tag_presets"] = presets
            jobs_list: list[ScheduleJob] = context.bot_data.get("jobs", [])
            register_jobs(scheduler, context.bot, jobs_list, config, context.bot_data.get("known_groups"), presets)
            text, markup = format_presets_menu(presets)
            await query.edit_message_text(
                f"🗑️ Preset tim <b>{html.escape(removed)}</b> dihapus.\n\n{text}",
                parse_mode="HTML",
                reply_markup=markup,
            )
        return

    if data == "menu:history":
        history = load_delivery_history(config.resolved_history_file)
        text, markup = format_history_menu(history)
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
        return

    if data == "menu:backup":
        chat = update.effective_chat
        if chat:
            count = await send_backup_files(chat.id, context.bot, config)
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("♻️ Restore Backup (Upload JSON)", callback_data="backup:restore")],
                    [InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data="menu:home")],
                ]
            )
            await query.edit_message_text(
                f"💾 <b>Backup selesai!</b> {count} file konfigurasi telah dikirim ke chat ini.",
                parse_mode="HTML",
                reply_markup=markup,
            )
        return

    if data == "menu:list" or data.startswith("menu:list:"):
        div_filter = data.split(":", 2)[2] if data.startswith("menu:list:") else None
        text, markup = format_jobs_list_and_keyboard(
            scheduler,
            context.bot_data.get("jobs", []),
            division=div_filter,
        )
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return

    if data == "menu:reload":
        try:
            jobs = load_schedules(config.schedules_file)
            count = register_jobs(
                scheduler,
                context.bot,
                jobs,
                config,
                context.bot_data.get("known_groups"),
                context.bot_data.get("tag_presets"),
            )
            context.bot_data["jobs"] = jobs
            await query.edit_message_text(
                f"🔄 Berhasil memuat ulang <code>{config.schedules_file}</code>.\n"
                f"Total jadwal aktif: <b>{count}</b>.",
                parse_mode="HTML",
                reply_markup=build_back_menu_keyboard(),
            )
        except Exception as exc:
            await query.edit_message_text(
                f"Gagal memuat ulang jadwal: {exc}",
                reply_markup=build_back_menu_keyboard(),
            )
        return

    if data.startswith("job:testself:"):
        target_id = data.split(":", 2)[2]
        jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
        matched = next((j for j in jobs if j.id == target_id), None)
        if not matched:
            await query.edit_message_text(
                f"Job ID <code>{html.escape(target_id)}</code> tidak ditemukan.",
                parse_mode="HTML",
                reply_markup=build_back_menu_keyboard(),
            )
            return
        user = update.effective_user
        chat = update.effective_chat
        self_chat_id = user.id if user else (chat.id if chat else 0)
        if not self_chat_id:
            return
        ok, err_msg, warnings = await send_self_preview_message(
            context.bot,
            self_chat_id=self_chat_id,
            message=matched.message,
            mentions=matched.mentions,
            photo=matched.photo,
            document=matched.document,
            require_ack=matched.require_ack,
            parse_mode=matched.parse_mode,
            target_chat_ids=matched.chat_ids,
            saved_targets=context.bot_data.get("known_groups"),
            tag_presets=context.bot_data.get("tag_presets"),
            config=config,
        )
        if not ok:
            await context.bot.send_message(
                chat_id=self_chat_id,
                text=f"❌ Gagal mengirim preview <code>{html.escape(matched.id)}</code>:\n<code>{html.escape(err_msg or 'Unknown error')}</code>",
                parse_mode="HTML",
            )
        elif warnings:
            warn_lines = "\n".join(f"• {html.escape(w)}" for w in warnings[:5])
            await context.bot.send_message(
                chat_id=self_chat_id,
                text=f"⚠️ <b>Catatan Preview Mention ({html.escape(matched.id)}):</b>\n{warn_lines}",
                parse_mode="HTML",
            )
        return

    if data.startswith("job:test:"):
        target_id = data.split(":", 2)[2]
        jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
        matched = next((j for j in jobs if j.id == target_id), None)
        if not matched:
            await query.edit_message_text(
                f"Job ID <code>{html.escape(target_id)}</code> tidak ditemukan.",
                parse_mode="HTML",
                reply_markup=build_back_menu_keyboard(),
            )
            return
        diag: list[str] = []
        success, failed = await send_scheduled_message(
            context.bot,
            matched,
            context.bot_data.get("known_groups"),
            context.bot_data.get("tag_presets"),
            config,
            ignore_window=True,
            diagnostics=diag,
        )
        diag_text = ""
        if diag:
            diag_lines = "\n".join(f"• {html.escape(d)}" for d in diag[:5])
            diag_text = f"\n\n⚠️ <b>Catatan Mention:</b>\n{diag_lines}"
        await query.edit_message_text(
            f"🚀 Tes kirim <code>{matched.id}</code> selesai:\n"
            f"✅ Terkirim: <b>{success}</b> | ❌ Gagal: <b>{failed}</b>{diag_text}",
            parse_mode="HTML",
            reply_markup=build_back_menu_keyboard(),
        )
        return

    if data == "job:cleanup":
        jobs = context.bot_data.get("jobs", [])
        kept, removed = purge_expired_date_jobs(jobs, config.tzinfo)
        save_schedules(config.schedules_file, kept)
        register_jobs(
            scheduler,
            context.bot,
            kept,
            config,
            context.bot_data.get("known_groups"),
            context.bot_data.get("tag_presets"),
        )
        context.bot_data["jobs"] = kept
        text, markup = format_jobs_list_and_keyboard(scheduler, kept)
        await query.edit_message_text(
            f"🧹 <b>{len(removed)}</b> jadwal kadaluarsa berhasil dibersihkan.\n\n{text}",
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    if data.startswith("job:del:"):
        target_id = data.split(":", 2)[2]
        jobs = context.bot_data.get("jobs", [])
        remaining = [j for j in jobs if j.id != target_id]
        save_schedules(config.schedules_file, remaining)
        register_jobs(
            scheduler,
            context.bot,
            remaining,
            config,
            context.bot_data.get("known_groups"),
            context.bot_data.get("tag_presets"),
        )
        context.bot_data["jobs"] = remaining

        text, markup = format_jobs_list_and_keyboard(scheduler, remaining)
        await query.edit_message_text(
            f"🗑️ Jadwal <code>{html.escape(target_id)}</code> dihapus.\n\n{text}",
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    if data.startswith("editdiv:"):
        parts = data.split(":", 2)
        target_div = parts[1].strip().lower() if len(parts) >= 2 else ""
        target_job_id = parts[2].strip() if len(parts) >= 3 else ""
        if target_div in DIVISION_LABELS and target_job_id:
            jobs = context.bot_data.get("jobs", [])
            matched = next((j for j in jobs if j.id == target_job_id), None)
            if not matched:
                await query.edit_message_text("Jadwal tidak ditemukan.", reply_markup=build_main_menu_keyboard())
                return
            matched.division = target_div
            save_schedules(config.schedules_file, jobs)
            context.bot_data["jobs"] = jobs
            await query.edit_message_text(
                f"✅ Jadwal <b>{html.escape(matched.name)}</b> (<code>{matched.id}</code>) "
                f"berhasil dipindahkan ke divisi <b>{DIVISION_LABELS[target_div]}</b>!",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton(f"📋 Lihat Jadwal {DIVISION_LABELS[target_div]}", callback_data=f"menu:list:{target_div}")],
                        [InlineKeyboardButton("⬅️ Kembali ke Menu Awal", callback_data="menu:home")],
                    ]
                ),
            )


async def edit_set_division(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()
    target_div = query.data.split(":", 1)[1].strip().lower()
    if target_div not in DIVISION_LABELS:
        return EDIT_ACTION
    job_id = context.user_data.get("edit_job_id") if context.user_data else None
    config: BotConfig = context.bot_data["config"]
    jobs: list[ScheduleJob] = context.bot_data.get("jobs", [])
    matched = next((j for j in jobs if j.id == job_id), None)
    if not matched:
        await query.edit_message_text("Jadwal tidak ditemukan.", reply_markup=build_main_menu_keyboard())
        return ConversationHandler.END
    matched.division = target_div
    save_schedules(config.schedules_file, jobs)
    context.bot_data["jobs"] = jobs
    await query.edit_message_text(
        f"✅ Jadwal <b>{html.escape(matched.name)}</b> (<code>{matched.id}</code>) "
        f"berhasil dipindahkan ke divisi <b>{DIVISION_LABELS[target_div]}</b>!",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(f"📋 Lihat Jadwal {DIVISION_LABELS[target_div]}", callback_data=f"menu:list:{target_div}")],
                [InlineKeyboardButton("⬅️ Kembali ke Menu Awal", callback_data="menu:home")],
            ]
        ),
    )
    return ConversationHandler.END


def find_matching_technician_channels(
    known_groups: dict[str, dict[str, str]],
    leader_name: str = "",
    leader_nik: str = "",
    nama_tim: str = "",
) -> list[tuple[str, str]]:
    """Cari otomatis channel/grup teknisi dari known_groups berdasarkan NIK atau Nama Teknisi."""
    nik_candidates: list[str] = []
    clean_nik = re.sub(r"\D+", "", leader_nik or "")
    if len(clean_nik) >= 5:
        nik_candidates.append(clean_nik)
    for m in re.findall(r"\b\d{5,12}\b", nama_tim or ""):
        if m not in nik_candidates:
            nik_candidates.append(m)

    raw_name = (leader_name or "").strip()
    if not raw_name and nama_tim:
        raw_name = nama_tim.split("(")[0].strip()
    name_upper = re.sub(r"[^A-Z0-9\s]", " ", raw_name.upper())
    stop_words = {"MUHAMMAD", "MUH", "MOH", "AHMAD", "ANDI", "BIN", "TIM", "TEAM", "SNY", "NNK", "TRK", "KLT"}
    all_tokens = [w for w in name_upper.split() if len(w) >= 3]
    distinct_tokens = [w for w in all_tokens if w not in stop_words] or all_tokens

    # Gabungkan known_groups + seed channel yang sudah dikenal
    candidates: dict[str, str] = {}
    for cid_str, info in (known_groups or {}).items():
        ctype = str(info.get("type") or "").lower()
        if ctype in ("channel", "group", "supergroup") or str(cid_str).startswith("-"):
            candidates[str(cid_str)] = str(info.get("title") or "")
    for tname, cid_str in ADING_TECH_CHANNELS.items():
        if cid_str not in candidates:
            candidates[cid_str] = tname

    # Prioritas 1: Cocokkan NIK persis (batas digit) di judul channel agar aman lintas Witel
    if nik_candidates:
        nik_matches: list[tuple[str, str]] = []
        for cid_str, title in candidates.items():
            for nik in nik_candidates:
                if re.search(rf"(?<!\d){re.escape(nik)}(?!\d)", title):
                    nik_matches.append((cid_str, title))
                    break
        if nik_matches:
            return nik_matches

    # Prioritas 2: Cocokkan nama teknisi di judul channel
    if all_tokens:
        scored: list[tuple[int, str, str]] = []
        for cid_str, title in candidates.items():
            t_clean = re.sub(r"[^A-Z0-9\s]", " ", title.upper())
            t_words = set(t_clean.split())
            if name_upper.strip() and name_upper.strip() in t_clean:
                scored.append((100, cid_str, title))
                continue
            distinct_hits = sum(1 for w in distinct_tokens if w in t_words or w in t_clean)
            if distinct_hits >= 2 or (len(distinct_tokens) == 1 and distinct_hits == 1):
                scored.append((50 + distinct_hits * 10, cid_str, title))
            elif distinct_hits == 1 and any(len(w) >= 5 and w in t_words for w in distinct_tokens):
                scored.append((30, cid_str, title))
        if scored:
            scored.sort(key=lambda x: x[0], reverse=True)
            top_score = scored[0][0]
            return [(cid, title) for sc, cid, title in scored if sc == top_score]

    return []


def start_ading_http_bridge(application: Application, loop: asyncio.AbstractEventLoop) -> None:
    """Jalankan HTTP bridge ringan di $PORT untuk menerima dispatch SS dari ADING Mobile & Chrome Extension."""
    port = int(os.getenv("PORT", "8080"))
    expected_api_key = os.getenv("ADING_API_KEY", "ading-wfm-2026-telkom").strip()

    class AdingBridgeHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            logger.info("HTTP %s", format % args)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Ading-Key, ngrok-skip-browser-warning")
            self.end_headers()

        def do_GET(self) -> None:
            if self.path.startswith("/api/oss/next"):
                if expected_api_key:
                    req_key = (self.headers.get("X-Ading-Key") or "").strip()
                    if req_key != expected_api_key:
                        self._send_json(401, {"ok": False, "error": "Unauthorized"})
                        return
                cfg = application.bot_data["config"]
                ow: OssIncidentWorker = application.bot_data.setdefault(
                    "oss_worker", OssIncidentWorker(cfg.schedules_file.parent)
                )
                job = ow.poll_next_bridge_job()
                self._send_json(200, {"ok": True, "job": job})
                return
            if self.path.startswith("/health") or self.path == "/":
                kg = application.bot_data.get("known_groups", {})
                worker = application.bot_data.get("wfm_worker")
                wfm_st = worker.get_status() if worker else {}
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": "ading-telegram-bridge",
                        "known_chats": len(kg),
                        "wfm_session_active": bool(wfm_st.get("session_active")),
                        "dispatches_today": int(wfm_st.get("dispatches_today", 0)),
                    },
                )
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:
            is_psb_sync = self.path.startswith("/api/psb/sync")
            is_assur_closing = self.path.startswith("/api/assurance/closing")
            is_oss_result = self.path.startswith("/api/oss/result")
            if not (
                self.path.startswith("/api/ading/dispatch")
                or self.path.startswith("/api/wfm/dispatch")
                or is_psb_sync
                or is_assur_closing
                or is_oss_result
            ):
                self._send_json(404, {"ok": False, "error": "Not found"})
                return
            if expected_api_key:
                req_key = (self.headers.get("X-Ading-Key") or "").strip()
                if req_key != expected_api_key:
                    self._send_json(401, {"ok": False, "error": "Unauthorized: X-Ading-Key tidak valid"})
                    return
            if is_oss_result:
                try:
                    content_len = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(content_len) if content_len > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    job_id = str(body.get("job_id") or "").strip()
                    cfg = application.bot_data["config"]
                    ow: OssIncidentWorker = application.bot_data.setdefault(
                        "oss_worker", OssIncidentWorker(cfg.schedules_file.parent)
                    )
                    matched = ow.submit_bridge_result(job_id, body)
                    self._send_json(200, {"ok": True, "matched": matched})
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return
            if is_assur_closing:
                try:
                    content_len = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(content_len) if content_len > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    detail_mode = bool(body.get("detail", True))
                    send_cid = str(body.get("send_to_chat_id") or "").strip()
                    cfg = application.bot_data["config"]

                    async def _run_assur() -> dict[str, Any]:
                        rep = await fetch_assurance_closing_report(
                            cfg.tzinfo,
                            detail=detail_mode,
                            state_dir=cfg.schedules_file.parent,
                        )
                        if send_cid:
                            out_txt = rep["text"] if len(rep["text"]) <= 4000 else rep["summary_text"]
                            sent = await application.bot.send_message(chat_id=int(send_cid), text=out_txt)
                            await replace_previous_wo_messages(
                                application.bot,
                                cfg.schedules_file.parent,
                                f"ASSUR_CLOSING:{send_cid}",
                                [{"chat_id": int(send_cid), "message_id": sent.message_id}],
                            )
                            rep["sent_message_id"] = sent.message_id
                        return rep

                    fut = asyncio.run_coroutine_threadsafe(_run_assur(), loop)
                    res = fut.result(timeout=90)
                    self._send_json(200, {"ok": True, **res})
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return
            if is_psb_sync:
                try:
                    cfg = application.bot_data["config"]
                    fut = asyncio.run_coroutine_threadsafe(
                        sync_psb_list_from_channels(cfg.schedules_file.parent, cfg.tzinfo),
                        loop,
                    )
                    cnt, psb_text = fut.result(timeout=60)
                    self._send_json(200, {"ok": True, "synced_count": cnt, "list_text": psb_text})
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return
            try:
                content_len = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(content_len)
                data = json.loads(raw.decode("utf-8"))

                leader_name = str(data.get("leader_name") or "").strip()
                leader_nik = str(data.get("leader_nik") or "").strip()
                nama_tim = str(data.get("nama_tim") or "").strip()
                caption = str(data.get("caption") or "").strip()
                photo_b64 = str(data.get("photo_base64") or "").strip()
                raw_wo = str(data.get("wonum") or "").strip()
                wonum = raw_wo.upper() if re.fullmatch(r"WO\d{5,}", raw_wo, re.IGNORECASE) else raw_wo
                fallback_cid = str(data.get("fallback_chat_id") or "217411824").strip()
                is_standalone_wfm = self.path.startswith("/api/wfm/dispatch") or (not photo_b64 and bool(wonum))

                if not is_standalone_wfm and not photo_b64:
                    self._send_json(400, {"ok": False, "error": "photo_base64 atau wonum wajib diisi"})
                    return

                async def _dispatch_async() -> dict[str, Any]:
                    nonlocal caption
                    if is_standalone_wfm:
                        worker: WfmFlowWorker = application.bot_data["wfm_worker"]

                        async def _notify_admin_otp(msg_html: str) -> None:
                            for adm in (application.bot_data["config"].admin_ids or {int(fallback_cid)}):
                                try:
                                    await application.bot.send_message(chat_id=adm, text=msg_html, parse_mode="HTML")
                                except TelegramError:
                                    pass

                        card = await worker.capture_workorder(wonum, _notify_admin_otp)
                        png_bytes_local = card["png_bytes"]
                        caption = (
                            unmask_caption_with_flow_data(caption, card)
                            if caption
                            else build_flow_summary_caption(wonum, card)
                        )
                    else:
                        png_bytes_local = base64.b64decode(photo_b64)

                    known_groups = application.bot_data.get("known_groups", {})
                    matched = find_matching_technician_channels(known_groups, leader_name, leader_nik, nama_tim)

                    hay_upper = f"{leader_name} {nama_tim}".upper()
                    mentions = [m for k, m in ADING_TECH_MENTIONS.items() if k in hay_upper]
                    final_caption = f"{caption}\n\n👷 {' '.join(mentions)}" if mentions else caption
                    if len(final_caption) > 1020:
                        final_caption = final_caption[:1020]

                    sent_to: list[str] = []
                    matched_titles: list[str] = []
                    sent_records: list[dict[str, Any]] = []
                    html_caption, reply_markup = format_dispatch_caption_and_markup(final_caption)
                    for cid_str, title in matched:
                        try:
                            target_cid = _normalize_chat_id(cid_str)
                            bio = io.BytesIO(png_bytes_local)
                            bio.name = "workorder.png"
                            sent_msg = await application.bot.send_photo(
                                chat_id=target_cid,
                                photo=bio,
                                caption=html_caption,
                                parse_mode="HTML",
                                reply_markup=reply_markup,
                            )
                            sent_to.append(cid_str)
                            matched_titles.append(title)
                            actual_cid = getattr(getattr(sent_msg, "chat", None), "id", None) or target_cid
                            sent_records.append({"chat_id": actual_cid, "message_id": sent_msg.message_id})
                        except TelegramError as exc:
                            logger.warning("Gagal kirim ke channel %s (%s): %s", title, cid_str, exc)

                    used_fallback = False
                    if not sent_to and fallback_cid:
                        tech_label = leader_name or nama_tim or leader_nik or "Teknisi"
                        fb_cap = (
                            f"⚠️ Channel teknisi ({tech_label}) belum ditemukan / bot belum Admin.\n"
                            f"Masukkan @biarndalupa_bot sebagai Admin di channel teknisi (judul memuat Nama/NIK).\n\n"
                            f"{final_caption}"
                        )[:950]
                        fb_html, fb_markup = format_dispatch_caption_and_markup(fb_cap)
                        try:
                            fb_target = _normalize_chat_id(fallback_cid)
                            bio = io.BytesIO(png_bytes_local)
                            bio.name = "workorder.png"
                            sent_msg = await application.bot.send_photo(
                                chat_id=fb_target,
                                photo=bio,
                                caption=fb_html,
                                parse_mode="HTML",
                                reply_markup=fb_markup,
                            )
                            sent_to.append(fallback_cid)
                            matched_titles.append("Fallback Chat")
                            actual_fb = getattr(getattr(sent_msg, "chat", None), "id", None) or fb_target
                            sent_records.append({"chat_id": actual_fb, "message_id": sent_msg.message_id})
                            used_fallback = True
                        except TelegramError as exc:
                            logger.error("Fallback send gagal: %s", exc)

                    deleted_prev = 0
                    wo_keys = extract_wo_keys(
                        wonum,
                        final_caption,
                        card if is_standalone_wfm else None,
                    )
                    wo_key = wo_keys[0] if wo_keys else ""
                    if sent_records and wo_key:
                        deleted_prev = await replace_previous_wo_messages(
                            application.bot,
                            application.bot_data["config"].schedules_file.parent,
                            wo_key,
                            sent_records,
                            extra_keys=wo_keys[1:],
                        )
                    if sent_to and not used_fallback:
                        tech_lbl = resolve_psb_tech_label(matched_titles, leader_name, nama_tim, sent_to)
                        cust_nm = extract_customer_name_from_caption(final_caption)
                        sto_nm = extract_sto_from_caption(final_caption, card if is_standalone_wfm else None)
                        record_psb_daily_dispatch(
                            application.bot_data["config"].schedules_file.parent,
                            application.bot_data["config"].tzinfo,
                            tech_lbl,
                            wo_key or wonum,
                            cust_nm,
                            sto=sto_nm,
                        )

                    return {
                        "ok": len(sent_to) > 0,
                        "sent_to": sent_to,
                        "matched_titles": matched_titles,
                        "fallback": used_fallback,
                        "deleted_previous": deleted_prev,
                    }

                fut = asyncio.run_coroutine_threadsafe(_dispatch_async(), loop)
                res = fut.result(timeout=210 if is_standalone_wfm else 30)
                self._send_json(200 if res.get("ok") else 502, res)
            except Exception as exc:
                logger.exception("Error di /api/ading/dispatch")
                self._send_json(500, {"ok": False, "error": str(exc)})

    def _serve() -> None:
        try:
            server = ThreadingHTTPServer(("0.0.0.0", port), AdingBridgeHandler)
            logger.info("ADING Auto-Discovery HTTP Bridge aktif di port %s", port)
            server.serve_forever()
        except Exception as exc:
            logger.warning("Gagal menjalankan ADING HTTP Bridge di port %s: %s", port, exc)

    threading.Thread(target=_serve, daemon=True).start()


# ==================== WO ANTI-SPAM (AUTO-DELETE DUPLICATE) ====================


def extract_wo_key(wonum: str, caption: str = "") -> str:
    """Ambil kunci WONUM unik (contoh: WO069272106) agar anti-spam konsisten baik lewat WO, AO, maupun SC."""
    clean = (wonum or "").strip().upper()
    if re.fullmatch(r"WO\d{5,}", clean):
        return clean
    combined = f"{clean} {(caption or '').upper()}"
    m = re.search(r"\bWO\d{5,}\b", combined)
    if m:
        return m.group(0)
    ao_m = re.search(r"(?<![A-Z0-9])(AO[A-Z0-9]{6,})", combined)
    return ao_m.group(1) if ao_m else clean


def extract_wo_keys(
    wonum: str,
    caption: str = "",
    card_info: dict[str, Any] | None = None,
) -> list[str]:
    """Kumpulkan semua kunci unik order (WO, AO, SC) agar anti-spam selalu cocok meski format kirim berbeda."""
    parts = [wonum or "", caption or ""]
    if isinstance(card_info, dict):
        parts.extend([str(card_info.get("wo") or ""), str(card_info.get("sc") or "")])
    combined = " ".join(parts).upper()
    keys: list[str] = []
    primary = extract_wo_key(wonum, caption)
    if primary:
        keys.append(primary)
    for pat in (
        r"\bWO\d{5,}\b",
        r"(?<![A-Z0-9])(AO[A-Z0-9]{6,})",
        r"(?<![A-Z0-9])(MYDB-[A-Z0-9-]+)",
        r"\bSC\d{6,}\b",
    ):
        for m in re.findall(pat, combined):
            k = m.strip().upper()
            if k and k not in keys:
                keys.append(k)
    for line in (caption or "").splitlines():
        if ":" not in line:
            continue
        lbl, val = line.split(":", 1)
        if lbl.strip().upper() in ("NO SC", "SC", "SC ORDER NO", "WONUM", "NO WO"):
            clean_val = val.strip().upper()
            if clean_val and clean_val != "-" and len(clean_val) >= 5 and clean_val not in keys:
                keys.append(clean_val)
    clean_raw = (wonum or "").strip().upper()
    if clean_raw and clean_raw not in keys:
        keys.append(clean_raw)
    return keys


def format_dispatch_caption_and_markup(plain_caption: str) -> tuple[str, InlineKeyboardMarkup | None]:
    """Format caption dispatch WO agar 1-tap copy (<code>), No HP link Telpon+WA, dan Koordinat link Maps."""
    if not plain_caption:
        return "", None

    copy_labels = {"NO SC", "WONUM", "NO INTERNET", "CUSTOMER NAME", "ALAMAT", "ODP"}
    wa_digits = ""
    maps_coord = ""
    summary_parts: list[str] = []
    html_lines: list[str] = []

    for raw_line in plain_caption.splitlines():
        if ":" not in raw_line:
            html_lines.append(html.escape(raw_line))
            continue

        label, val_raw = raw_line.split(":", 1)
        label_clean = label.strip()
        label_upper = label_clean.upper()
        val = val_raw.strip()

        if not val or val == "-":
            html_lines.append(f"{html.escape(label_clean)}: {html.escape(val)}")
            continue

        if label_upper == "CONTACT NUMBER":
            digits = re.sub(r"\D+", "", val)
            if digits.startswith("0"):
                digits = "62" + digits[1:]
            elif digits.startswith("8"):
                digits = "62" + digits
            if len(digits) >= 9:
                wa_digits = digits
                summary_parts.append(f"HP: +{digits}")
                html_lines.append(
                    f'{html.escape(label_clean)}: +{digits} (<a href="https://wa.me/{digits}">💬 WA</a>)'
                )
            else:
                html_lines.append(f"{html.escape(label_clean)}: <code>{html.escape(val)}</code>")
            continue

        if label_upper in ("KORDINAT", "KOORDINAT"):
            coord_match = re.search(r"(-?\d{1,3}\.\d+)\s*,\s*(-?\d{1,3}\.\d+)", val)
            if coord_match:
                lat, lng = coord_match.group(1), coord_match.group(2)
                maps_coord = f"{lat},{lng}"
                summary_parts.append(f"LOC: {lat},{lng}")
                html_lines.append(
                    f'{html.escape(label_clean)}: <code>{html.escape(val)}</code> '
                    f'(<a href="https://maps.google.com/?q={lat},{lng}">📍 Maps</a>)'
                )
            else:
                html_lines.append(f"{html.escape(label_clean)}: <code>{html.escape(val)}</code>")
            continue

        if label_upper in copy_labels:
            if label_upper == "NO SC":
                ao_m = re.search(r"(?<![A-Za-z0-9])(AO[A-Za-z0-9]{6,})", val)
                if ao_m:
                    val = ao_m.group(1)
            if label_upper in ("WONUM", "NO SC", "NO INTERNET", "CUSTOMER NAME", "ODP"):
                short_val = val[:40]
                summary_parts.append(f"{label_upper}: {short_val}")
            html_lines.append(f"{html.escape(label_clean)}: <code>{html.escape(val)}</code>")
            continue

        html_lines.append(f"{html.escape(label_clean)}: {html.escape(val)}")

    html_caption = "\n".join(html_lines)
    rows: list[list[InlineKeyboardButton]] = []
    action_row: list[InlineKeyboardButton] = []
    if wa_digits:
        action_row.append(InlineKeyboardButton("💬 Chat WA", url=f"https://wa.me/{wa_digits}"))
    if maps_coord:
        action_row.append(InlineKeyboardButton("📍 Buka Maps", url=f"https://maps.google.com/?q={maps_coord}"))
    if action_row:
        rows.append(action_row)

    copy_text = "\n".join(summary_parts).strip()
    if copy_text:
        rows.append([InlineKeyboardButton("📋 Copy Ringkas", copy_text=CopyTextButton(text=copy_text[:250]))])

    markup = InlineKeyboardMarkup(rows) if rows else None
    return html_caption, markup


async def _sweep_private_chat_before_menu(
    bot: Any,
    chat_id: int | str,
    keep_message_ids: set[int],
    *,
    skip_message_ids: set[int] | None = None,
    window: int = 100,
) -> int:
    """Hapus batch kiriman sebelumnya di chat pribadi saat Menu Utama muncul agar tampilan tetap bersih."""
    norm_cid = _normalize_chat_id(chat_id)
    if not isinstance(norm_cid, int) or norm_cid <= 0 or not keep_message_ids:
        return 0
    delete_batch = getattr(bot, "delete_messages", None)
    if not callable(delete_batch):
        return 0
    anchor_id = min(keep_message_ids)
    start_id = max(1, anchor_id - max(1, window))
    excluded = keep_message_ids | (skip_message_ids or set())
    ids_to_delete = [mid for mid in range(start_id, anchor_id) if mid not in excluded]
    if not ids_to_delete:
        return 0
    deleted = 0
    for i in range(0, len(ids_to_delete), 100):
        chunk = ids_to_delete[i : i + 100]
        try:
            await delete_batch(chat_id=norm_cid, message_ids=chunk)
            deleted += len(chunk)
        except TelegramError as exc:
            logger.debug("Sweep private chat %s gagal (%s..%s): %s", norm_cid, chunk[0], chunk[-1], exc)
    return deleted


async def replace_previous_wo_messages(
    bot: Any,
    state_dir: Path,
    wo_key: str,
    new_sent: list[dict[str, Any]],
    *,
    extra_keys: list[str] | None = None,
    preserve_message_ids: list[int] | None = None,
) -> int:
    """Hapus otomatis kiriman Telegram sebelumnya untuk kunci yang sama (pribadi/grup/channel/@username), lalu simpan message_id terbaru."""
    if not wo_key or not new_sent:
        return 0
    all_keys = list(dict.fromkeys([k for k in [wo_key, *(extra_keys or [])] if k]))
    store_path = state_dir / "wo_dispatch_messages.json"
    async with _get_loop_lock(_WO_STORE_LOCKS):
        data: dict[str, list[dict[str, Any]]] = {}
        if store_path.exists():
            try:
                loaded = json.loads(store_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}

        normalized_new: list[dict[str, Any]] = []
        for r in new_sent:
            try:
                normalized_new.append({"chat_id": _normalize_chat_id(r["chat_id"]), "message_id": int(r["message_id"])})
            except Exception:
                continue
        if not normalized_new:
            return 0

        new_pairs = {(str(r["chat_id"]), int(r["message_id"])) for r in normalized_new}
        prev_items: list[dict[str, Any]] = []
        for k in all_keys:
            raw_prev = data.pop(k, [])
            if isinstance(raw_prev, list):
                prev_items.extend(raw_prev)

        deleted = 0
        seen_prev: set[tuple[str, int]] = set()
        deleted_prev_ids: set[int] = set()
        for item in prev_items:
            try:
                cid = _normalize_chat_id(item["chat_id"])
                mid = int(item["message_id"])
            except Exception:
                continue
            pair = (str(cid), mid)
            if pair in new_pairs or pair in seen_prev:
                continue
            seen_prev.add(pair)
            if await _safe_delete_message(bot, cid, mid):
                deleted += 1
                deleted_prev_ids.add(mid)

        if wo_key.startswith("MAIN_MENU:"):
            target_cid = normalized_new[0]["chat_id"]
            keep_ids = {int(r["message_id"]) for r in normalized_new if r["chat_id"] == target_cid}
            for pm in preserve_message_ids or []:
                try:
                    keep_ids.add(int(pm))
                except Exception:
                    continue
            await _sweep_private_chat_before_menu(
                bot,
                target_cid,
                keep_ids,
                skip_message_ids=deleted_prev_ids,
            )

        for k in all_keys:
            data[k] = normalized_new
        if seen_prev or deleted:
            logger.info("[ANTI-SPAM] keys=%s prev=%d deleted=%d", all_keys, len(seen_prev), deleted)
        # Batasi maksimal 5000 entri terakhir agar anti-spam tetap aktif lintas hari dan jam
        if len(data) > 5000:
            keys_to_drop = list(data.keys())[:-5000]
            for k in keys_to_drop:
                data.pop(k, None)
        try:
            store_path.parent.mkdir(parents=True, exist_ok=True)
            store_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            logger.warning("Gagal menyimpan wo_dispatch_messages.json: %s", exc)
        return deleted


def load_ops_assign_history(state_dir: Path) -> list[dict[str, Any]]:
    """Muat daftar riwayat assign Lensa Ops (berhasil, skip, maupun gagal)."""
    path = state_dir / "ops_assign_history.json"
    if not path.exists():
        return []
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, list):
            return [x for x in loaded if isinstance(x, dict)]
    except Exception:
        pass
    return []


def record_ops_assign_history(
    state_dir: Path,
    tz: Any,
    *,
    order: str,
    tech: str = "",
    nik: str = "",
    sto: str = "",
    status: str = "ok",
    source: str = "Manual",
    detail: str = "",
    customer: str = "",
) -> None:
    """Catat setiap percobaan assign ke teknisi (ok / skip / fail) ke ops_assign_history.json."""
    items = load_ops_assign_history(state_dir)
    items.insert(
        0,
        {
            "time": datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S"),
            "order": str(order or "-").strip(),
            "sto": str(sto or "").strip().upper(),
            "tech": str(tech or "-").strip(),
            "nik": str(nik or "").strip(),
            "customer": str(customer or "").strip()[:60],
            "status": status if status in ("ok", "skip", "fail") else "ok",
            "source": str(source or "Manual").strip(),
            "detail": str(detail or "").strip()[:180],
        },
    )
    path = state_dir / "ops_assign_history.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(items[:150], ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("Gagal menyimpan ops_assign_history.json: %s", exc)


def format_ops_assign_history_view(
    state_dir: Path,
    *,
    filter_mode: str = "all",
    origin: str = "prov",
    page: int = 0,
    page_size: int = 12,
) -> tuple[str, InlineKeyboardMarkup]:
    """Susun tampilan daftar riwayat assign teknisi (berhasil, skip, gagal) dengan filter & pagination."""
    all_items = load_ops_assign_history(state_dir)
    ok_cnt = sum(1 for x in all_items if x.get("status") == "ok")
    skip_cnt = sum(1 for x in all_items if x.get("status") == "skip")
    fail_cnt = sum(1 for x in all_items if x.get("status") == "fail")

    if filter_mode == "ok":
        filtered = [x for x in all_items if x.get("status") in ("ok", "skip")]
        mode_lbl = "✅ Berhasil / Sudah Assign"
    elif filter_mode == "fail":
        filtered = [x for x in all_items if x.get("status") == "fail"]
        mode_lbl = "❌ Gagal"
    else:
        filtered = all_items
        mode_lbl = "📋 Semua"

    total_pages = max(1, (len(filtered) + page_size - 1) // page_size)
    cur_page = max(0, min(page, total_pages - 1))
    chunk = filtered[cur_page * page_size : (cur_page + 1) * page_size]

    lines = [
        "<b>📜 Riwayat Assign Teknisi (Lensa Ops)</b>",
        f"Filter: <b>{mode_lbl}</b> (Hal {cur_page + 1}/{total_pages})",
        f"Total: <b>{len(all_items)}</b> | ✅ <b>{ok_cnt}</b> | ⏭️ <b>{skip_cnt}</b> | ❌ <b>{fail_cnt}</b>\n",
    ]
    if not chunk:
        lines.append("<i>Belum ada riwayat assign pada filter ini.</i>")
    else:
        start_no = cur_page * page_size + 1
        for idx, it in enumerate(chunk, start=start_no):
            st = str(it.get("status") or "ok")
            icon = "✅" if st == "ok" else ("⏭️" if st == "skip" else "❌")
            tm = str(it.get("time") or "")[5:16]  # MM-DD HH:MM
            order_no = html.escape(str(it.get("order") or "-"))
            tech_nm = html.escape(str(it.get("tech") or "-").split(" [")[0][:32])
            src = html.escape(str(it.get("source") or "Manual"))
            lines.append(f"{idx}. {icon} <code>{tm}</code> | <code>{order_no}</code> → <b>{tech_nm}</b> <i>({src})</i>")
            det = str(it.get("detail") or "").strip()
            if st == "fail" and det:
                lines.append(f"   └ <i>{html.escape(det[:100])}</i>")

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("📋 Semua" + (" •" if filter_mode == "all" else ""), callback_data=f"ops:history:{origin}:all:0"),
            InlineKeyboardButton("✅ Berhasil" + (" •" if filter_mode == "ok" else ""), callback_data=f"ops:history:{origin}:ok:0"),
            InlineKeyboardButton("❌ Gagal" + (" •" if filter_mode == "fail" else ""), callback_data=f"ops:history:{origin}:fail:0"),
        ]
    ]
    nav: list[InlineKeyboardButton] = []
    if cur_page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"ops:history:{origin}:{filter_mode}:{cur_page - 1}"))
    nav.append(InlineKeyboardButton("🔄 Refresh", callback_data=f"ops:history:{origin}:{filter_mode}:{cur_page}"))
    if cur_page + 1 < total_pages:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"ops:history:{origin}:{filter_mode}:{cur_page + 1}"))
    rows.append(nav)
    back_cb = "menu:assurance" if origin == "assur" else "menu:provisioning"
    back_lbl = "⬅️ Kembali ke Assurance" if origin == "assur" else "⬅️ Kembali ke Provisioning"
    rows.append(
        [
            InlineKeyboardButton(back_lbl, callback_data=back_cb),
            InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
        ]
    )
    return "\n".join(lines), InlineKeyboardMarkup(rows)


# ==================== AUTO-ASSIGN GRUP ADING - NUNUKAN ====================


def load_ading_auto_assign_state(state_dir: Path) -> dict[str, Any]:
    """Muat status toggle, deduplikasi order, & riwayat Auto-Assign grup ADING."""
    path = state_dir / "ading_auto_assign.json"
    default: dict[str, Any] = {"enabled": True, "assigned": {}, "recent": []}
    if not path.exists():
        return default
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            return {
                "enabled": bool(loaded.get("enabled", True)),
                "assigned": loaded.get("assigned") if isinstance(loaded.get("assigned"), dict) else {},
                "recent": loaded.get("recent") if isinstance(loaded.get("recent"), list) else [],
            }
    except Exception:
        pass
    return default


def save_ading_auto_assign_state(state_dir: Path, data: dict[str, Any]) -> None:
    path = state_dir / "ading_auto_assign.json"
    try:
        assigned = data.get("assigned") if isinstance(data.get("assigned"), dict) else {}
        if len(assigned) > 500:
            for old_k in list(assigned.keys())[:-500]:
                assigned.pop(old_k, None)
        payload = {
            "enabled": bool(data.get("enabled", True)),
            "assigned": assigned,
            "recent": list(data.get("recent") or [])[:15],
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("Gagal menyimpan ading_auto_assign.json: %s", exc)


def parse_ading_group_update(text: str, *, entity_user_ids: list[int] | None = None) -> dict[str, Any] | None:
    """Parse pesan update grup ADING - NUNUKAN; hanya valid jika SN ONT sudah terisi & ada NO WONUM / NO SC."""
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

    sn_ont = (fields.get("SN ONT") or fields.get("ONU SN") or "").strip()
    sn_clean = re.sub(r"[^A-Za-z0-9]", "", sn_ont)
    if not sn_ont or sn_ont.upper() in {"-", "--", "N/A", "NA", "NONE", "NULL", "BELUM", "KOSONG"} or len(sn_clean) < 6:
        return None

    no_wonum = (fields.get("NO WONUM") or fields.get("WONUM") or fields.get("NO WO") or "").strip()
    no_sc = (fields.get("NO SC") or fields.get("SC") or fields.get("NO AO") or fields.get("AO") or "").strip()
    for bad in ("-", "--", "N/A", "NA", "NONE"):
        if no_wonum.upper() == bad:
            no_wonum = ""
        if no_sc.upper() == bad:
            no_sc = ""

    queries = list(dict.fromkeys([q for q in (no_wonum, no_sc) if q]))
    if not queries:
        return None

    return {
        "queries": queries,
        "no_wonum": no_wonum,
        "no_sc": no_sc,
        "sto": (fields.get("STO") or "").strip().upper(),
        "sn_ont": sn_ont,
        "nama_tim": (fields.get("NAMA TIM") or fields.get("TEKNISI") or "").strip(),
        "customer": (fields.get("NAMA PELANGGAN") or fields.get("CUSTOMER NAME") or "").strip(),
        "status": (fields.get("STATUS") or "").strip().upper(),
        "entity_user_ids": list(dict.fromkeys(int(u) for u in (entity_user_ids or []))),
    }


def _match_ading_technician(
    nama_tim: str,
    entity_user_ids: list[int] | None,
    tech_users: dict[str, dict[str, str]],
    ops_technicians: list[dict[str, str]],
    *,
    sto: str = "",
) -> tuple[str, str]:
    """Cocokkan NAMA TIM / hyperlink user Telegram ke (nik, label) teknisi Lensa Ops."""
    ops_by_nik = {str(t.get("value") or "").strip(): str(t.get("label") or t.get("value") or "").strip() for t in ops_technicians if t.get("value")}

    # 1. Prioritas tertinggi: hyperlink Telegram user_id pada NAMA TIM -> tech_users.json
    for uid in entity_user_ids or []:
        info = tech_users.get(str(uid))
        if isinstance(info, dict):
            nik = str(info.get("nik") or "").strip()
            if nik:
                return nik, ops_by_nik.get(nik) or str(info.get("name") or nik)

    clean_tim = re.sub(r"\([^)]*\)", " ", nama_tim or "").strip().upper()
    clean_tim = re.sub(r"[^A-Z0-9\s]", " ", clean_tim)
    clean_tim = re.sub(r"\s+", " ", clean_tim).strip()
    _ading_tim_aliases = {
        "DANI": "AHMAD SYAHRIZAL RAMADHANI",
        "DHANI": "AHMAD SYAHRIZAL RAMADHANI",
        "RISQI": "MUHAMMAD RISQI",
        "RIZQI": "MUHAMMAD RISQI",
        "ANJELO": "ANJELO MARTIN WEO",
        "ANJELLO": "ANJELO MARTIN WEO",
        "RAJAB": "ANDI MUHAMMAD RAJAB",
        "NAZAR": "MUH NAZAR ALFATH",
        "ALIF": "ALIF JUNAIDI",
    }
    resolved_tim = _ading_tim_aliases.get(clean_tim, clean_tim)
    tokens = [tok for tok in resolved_tim.split() if len(tok) >= 2]
    if not tokens:
        return "", ""

    def _words_match(words: set[str]) -> bool:
        if all(tok in words for tok in tokens):
            return True
        if resolved_tim != clean_tim and len(tokens) >= 2 and len(set(tokens) & words) >= 2:
            return True
        return False

    # 2. Cocokkan nama bersih ke tech_users.json (whole-word ketat; prioritaskan STO & PROVISIONING)
    tu_matches: list[tuple[int, str, str]] = []
    for _uid, info in (tech_users or {}).items():
        if not isinstance(info, dict):
            continue
        nik = str(info.get("nik") or "").strip()
        t_name = re.sub(r"[^A-Z0-9\s]", " ", str(info.get("name") or "").upper())
        if not nik or not t_name.strip():
            continue
        t_words = set(t_name.split())
        if _words_match(t_words):
            score = 0
            if sto and str(info.get("sto") or "").strip().upper() == sto.upper():
                score += 10
            if str(info.get("division") or "").strip().upper() == "PROVISIONING":
                score += 5
            if all(tok in t_words for tok in tokens):
                score += 3
            tu_matches.append((score, nik, ops_by_nik.get(nik) or str(info.get("name") or nik)))
    if tu_matches:
        tu_matches.sort(key=lambda x: x[0], reverse=True)
        return tu_matches[0][1], tu_matches[0][2]

    # 3. Cocokkan langsung ke daftar teknisi Lensa Ops (whole-word ketat, tanpa substring parsial)
    ops_matches: list[tuple[int, str, str]] = []
    for t in ops_technicians:
        nik = str(t.get("value") or "").strip()
        lbl = str(t.get("label") or nik).strip()
        lbl_up = re.sub(r"[^A-Z0-9\s]", " ", lbl.upper())
        lbl_words = set(lbl_up.split())
        if not nik:
            continue
        if _words_match(lbl_words):
            score = 0
            if all(tok in lbl_words for tok in tokens):
                score += 10
            if "ASSURANCE" not in lbl.upper():
                score += 3
            if "PROVISIONING" in lbl.upper():
                score += 5
            ops_matches.append((score, nik, lbl))
    if ops_matches:
        ops_matches.sort(key=lambda x: x[0], reverse=True)
        return ops_matches[0][1], ops_matches[0][2]

    return "", ""


async def _handle_ading_auto_assign(
    application: Any,
    chat_id: int,
    text: str,
    entity_user_ids: list[int] | None = None,
) -> bool:
    """Jalankan Auto-Assign Lensa Ops otomatis saat pesan grup ADING - NUNUKAN sudah berisi SN ONT."""
    if int(chat_id) != ADING_AUTO_ASSIGN_GROUP_ID:
        return False
    config: BotConfig | None = application.bot_data.get("config")
    if config is None:
        return False
    state_dir = config.schedules_file.parent
    # Otomatis isi Google Sheet Rekap PSB jika pesan ADING berstatus DONE (khusus teknisi NNK & SNY)
    try:
        gs_res = await sync_ading_done_to_gsheet(
            state_dir,
            config.tzinfo,
            text,
            entity_user_ids=entity_user_ids,
            tech_users=load_tech_users(state_dir),
        )
        if gs_res and gs_res.get("synced"):
            rep = gs_res.get("report") or {}
            logger.info(
                "[ADING-GSHEET] Auto-rekap DONE %s -> sheet '%s'",
                rep.get("wonum") or rep.get("sc"),
                gs_res.get("sheet"),
            )
            for aid in sorted(get_all_admin_ids(config, application.bot_data)):
                try:
                    await application.bot.send_message(
                        chat_id=aid,
                        text=(
                            "📗 <b>Auto-Rekap PSB ke Google Sheet Berhasil!</b>\n\n"
                            f"📑 Sheet: <code>{html.escape(str(gs_res.get('sheet') or '-'))}</code>\n"
                            f"📋 WONUM: <code>{html.escape(str(rep.get('wonum') or '-'))}</code>\n"
                            f"🔖 SC: <code>{html.escape(str(rep.get('sc') or '-'))}</code>\n"
                            f"👤 Pelanggan: <b>{html.escape(str(rep.get('nama_customer') or '-'))}</b>\n"
                            f"📡 QR Pelanggan: <code>{html.escape(str(rep.get('qr_pelanggan') or '-'))}</code>"
                        ),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
    except Exception as exc:
        logger.warning("[ADING-GSHEET] Error auto-rekap DONE: %s", exc)

    aa_state = load_ading_auto_assign_state(state_dir)
    if not aa_state.get("enabled", True):
        return False

    parsed = parse_ading_group_update(text, entity_user_ids=entity_user_ids)
    if not parsed:
        logger.debug("[ADING-AUTOASSIGN] Pesan grup %s dilewati (SN ONT belum terisi / bukan format order).", chat_id)
        return False
    logger.info("[ADING-AUTOASSIGN] Terdeteksi order=%s sn_ont=%s tim=%s", parsed["queries"], parsed["sn_ont"], parsed["nama_tim"])

    dedup_key = parsed["queries"][0].upper()
    now_ts = datetime.now(config.tzinfo).timestamp()
    if now_ts - _ADING_AUTO_ASSIGN_DEDUP.get(dedup_key, 0.0) < 600.0:
        return False
    if dedup_key in (aa_state.get("assigned") or {}):
        return False
    _ADING_AUTO_ASSIGN_DEDUP[dedup_key] = now_ts

    worker: OpsAssignWorker = application.bot_data.setdefault("ops_worker", OpsAssignWorker(state_dir))
    admin_ids = sorted(get_all_admin_ids(config, application.bot_data))

    async def _notify_admins(msg_html: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
        for aid in admin_ids:
            try:
                await application.bot.send_message(
                    chat_id=aid, text=msg_html, parse_mode="HTML", reply_markup=reply_markup
                )
            except Exception as exc:
                logger.debug("[ADING-AUTOASSIGN] Gagal kirim notif ke admin %s: %s", aid, exc)

    search_res: dict[str, Any] | None = None
    used_query = dedup_key
    last_err = ""
    for q in parsed["queries"]:
        try:
            search_res = await worker.search_order(q, _notify_admins)
            used_query = q
            break
        except Exception as exc:
            last_err = str(exc)

    if search_res is None:
        _ADING_AUTO_ASSIGN_DEDUP.pop(dedup_key, None)
        record_ops_assign_history(
            state_dir,
            config.tzinfo,
            order=" / ".join(parsed["queries"]),
            tech=parsed["nama_tim"] or "-",
            sto=parsed.get("sto") or "",
            status="fail",
            source="Auto ADING",
            detail=f"Order tidak ditemukan: {last_err[:120]}",
            customer=parsed.get("customer") or "",
        )
        logger.warning("[ADING-AUTOASSIGN] Order %s tidak ditemukan di Lensa Ops: %s", parsed["queries"], last_err)
        err_low = last_err.lower()
        ops_auth_kb = (
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔑 Perbarui Password TACC / Lensa Ops", callback_data="cred:set:ops")]]
            )
            if any(k in err_low for k in ("login", "ops_pass", "password", "sso", "unauthorized", "401", "kredensial"))
            else None
        )
        await _notify_admins(
            "⚠️ <b>Auto-Assign ADING Gagal (Order Tidak Ditemukan)</b>\n\n"
            f"📋 Order: <code>{html.escape(' / '.join(parsed['queries']))}</code>\n"
            f"📶 SN ONT: <code>{html.escape(parsed['sn_ont'])}</code>\n"
            f"👷 Nama Tim: <b>{html.escape(parsed['nama_tim'] or '-')}</b>\n"
            f"❌ Detail: <code>{html.escape(last_err[:200])}</code>",
            reply_markup=ops_auth_kb,
        )
        return False

    order_data = search_res.get("order") or {}
    sto = str(search_res.get("sto") or parsed.get("sto") or "").strip().upper()
    ops_techs = search_res.get("technicians") or []
    tech_users = load_tech_users(state_dir)
    tech_nik, tech_label = _match_ading_technician(
        parsed["nama_tim"],
        parsed["entity_user_ids"],
        tech_users,
        ops_techs,
        sto=sto,
    )
    if not tech_nik:
        _ADING_AUTO_ASSIGN_DEDUP.pop(dedup_key, None)
        record_ops_assign_history(
            state_dir,
            config.tzinfo,
            order=used_query,
            tech=parsed["nama_tim"] or "-",
            sto=sto,
            status="fail",
            source="Auto ADING",
            detail=f"Teknisi '{parsed['nama_tim'] or '-'}' tidak cocok di Lensa Ops",
            customer=parsed.get("customer") or "",
        )
        logger.warning("[ADING-AUTOASSIGN] Teknisi '%s' tidak cocok untuk order %s (STO %s)", parsed["nama_tim"], used_query, sto)
        await _notify_admins(
            "⚠️ <b>Auto-Assign ADING Gagal (Teknisi Tidak Cocok)</b>\n\n"
            f"📋 Order: <code>{html.escape(used_query)}</code>\n"
            f"🏢 STO: <code>{html.escape(sto or '-')}</code>\n"
            f"📶 SN ONT: <code>{html.escape(parsed['sn_ont'])}</code>\n"
            f"👷 Nama Tim di Grup: <b>{html.escape(parsed['nama_tim'] or '-')}</b>\n"
            "💡 Pastikan nama/NIK teknisi terdaftar di <b>Kelola Teknisi</b> atau cocok dengan Lensa Ops."
        )
        return False

    # Skip jika order sudah ter-assign ke NIK yang sama
    current_chief = str(
        order_data.get("chief")
        or order_data.get("chief_nik")
        or order_data.get("labor")
        or order_data.get("Labor")
        or ""
    ).strip()
    if current_chief and current_chief == tech_nik:
        aa_state.setdefault("assigned", {})[dedup_key] = {
            "nik": tech_nik,
            "tech": tech_label,
            "sn_ont": parsed["sn_ont"],
            "time": datetime.now(config.tzinfo).strftime("%Y-%m-%d %H:%M:%S"),
            "skipped": True,
        }
        save_ading_auto_assign_state(state_dir, aa_state)
        record_ops_assign_history(
            state_dir,
            config.tzinfo,
            order=used_query,
            tech=tech_label,
            nik=tech_nik,
            sto=sto,
            status="skip",
            source="Auto ADING",
            detail="Sudah ter-assign ke teknisi yang sama",
            customer=parsed.get("customer") or "",
        )
        logger.info("[ADING-AUTOASSIGN] Order %s sudah ter-assign ke %s (%s), skip.", used_query, tech_label, tech_nik)
        return True

    try:
        res = await worker.assign_order(order_data, tech_nik, _notify_admins, reason="Lain-lain: WO tidak bisa di pickup")
    except Exception as exc:
        _ADING_AUTO_ASSIGN_DEDUP.pop(dedup_key, None)
        record_ops_assign_history(
            state_dir,
            config.tzinfo,
            order=used_query,
            tech=tech_label,
            nik=tech_nik,
            sto=sto,
            status="fail",
            source="Auto ADING",
            detail=str(exc)[:150],
            customer=parsed.get("customer") or "",
        )
        logger.warning("[ADING-AUTOASSIGN] Gagal assign %s ke %s (%s): %s", used_query, tech_label, tech_nik, exc)
        err_low2 = str(exc).lower()
        ops_auth_kb2 = (
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔑 Perbarui Password TACC / Lensa Ops", callback_data="cred:set:ops")]]
            )
            if any(k in err_low2 for k in ("login", "ops_pass", "password", "sso", "unauthorized", "401", "kredensial"))
            else None
        )
        await _notify_admins(
            "❌ <b>Auto-Assign ADING Gagal</b>\n\n"
            f"📋 Order: <code>{html.escape(used_query)}</code>\n"
            f"🏢 STO: <code>{html.escape(sto or '-')}</code>\n"
            f"📶 SN ONT: <code>{html.escape(parsed['sn_ont'])}</code>\n"
            f"👷 Teknisi: <b>{html.escape(tech_label)}</b> (<code>{html.escape(tech_nik)}</code>)\n"
            f"❌ Error: <code>{html.escape(str(exc)[:220])}</code>",
            reply_markup=ops_auth_kb2,
        )
        return False

    cust_val = parsed["customer"] or str(order_data.get("Customer Name") or order_data.get("customer_name") or "").strip()
    record_checklist_order(
        state_dir,
        config.tzinfo,
        "provisioning",
        used_query,
        customer=cust_val[:60],
        tech=tech_label,
        area=f"STO {sto}" if sto else "",
    )
    now_str = datetime.now(config.tzinfo).strftime("%Y-%m-%d %H:%M:%S")
    aa_state.setdefault("assigned", {})[dedup_key] = {
        "order": used_query,
        "nik": tech_nik,
        "tech": tech_label,
        "sn_ont": parsed["sn_ont"],
        "time": now_str,
    }
    recent = list(aa_state.get("recent") or [])
    recent.insert(0, {"order": used_query, "tech": tech_label, "nik": tech_nik, "sn_ont": parsed["sn_ont"], "time": now_str})
    aa_state["recent"] = recent[:15]
    save_ading_auto_assign_state(state_dir, aa_state)

    resp_preview = str(res.get("response") or "Berhasil di-assign").strip()[:200]
    record_ops_assign_history(
        state_dir,
        config.tzinfo,
        order=used_query,
        tech=tech_label,
        nik=tech_nik,
        sto=sto,
        status="ok",
        source="Auto ADING",
        detail=resp_preview,
        customer=cust_val,
    )
    await _notify_admins(
        "✅ <b>Auto-Assign ADING Berhasil!</b>\n\n"
        f"📋 Order: <code>{html.escape(used_query)}</code>\n"
        f"🏢 STO: <code>{html.escape(sto or '-')}</code>\n"
        f"👤 Pelanggan: <b>{html.escape(cust_val or '-')}</b>\n"
        f"📶 SN ONT: <code>{html.escape(parsed['sn_ont'])}</code>\n"
        f"👷 Teknisi: <b>{html.escape(tech_label)}</b> (<code>{html.escape(tech_nik)}</code>)\n"
        f"📌 Respon: <code>{html.escape(resp_preview)}</code>"
    )
    logger.info("[ADING-AUTOASSIGN] Sukses assign %s -> %s (%s) [SN=%s]", used_query, tech_label, tech_nik, parsed["sn_ont"])
    return True


# ==================== LIST PSB HARIAN OTOMATIS ====================

PSB_LIST_TECH_ORDER: list[str] = ["ARIFIN", "RISQI", "ANJELO", "DHANI", "RAJAB", "NAZAR", "ALIF"]

PSB_TECH_ALIAS_MAP: list[tuple[str, tuple[str, ...]]] = [
    ("ARIFIN", ("-1002202217652", "ARIFIN")),
    ("RISQI", ("-1005839757356", "RISQI")),
    ("ANJELO", ("-1002960116555", "ANJELLO", "ANJELO")),
    ("DHANI", ("-1002280689139", "RAMADHANI", "SYAHRIZAL", "DHANI")),
    ("RAJAB", ("-1003818907805", "RAJAB")),
    ("NAZAR", ("-1004329000380", "NAZAR", "ALFATH")),
    ("ALIF", ("-1002975699950", "ALIF", "JUNAIDI")),
]


def resolve_psb_tech_label(
    matched_titles: list[str],
    leader_name: str = "",
    nama_tim: str = "",
    sent_to: list[str] | None = None,
) -> str:
    """Petakan nama/channel teknisi ke label pendek LIST PSB (ARIFIN, RISQI, ANJELO, DHANI, RAJAB, NAZAR, ALIF)."""
    hay = " ".join([*(sent_to or []), *(matched_titles or []), leader_name or "", nama_tim or ""]).upper()
    for label, keywords in PSB_TECH_ALIAS_MAP:
        if any(k in hay for k in keywords):
            return label
    raw = (leader_name or (matched_titles[0] if matched_titles else "") or nama_tim or "LAINNYA").strip().upper()
    raw = re.sub(r"\s*[-–]\s*\d{5,}.*$", "", raw).strip()
    return raw or "LAINNYA"


def extract_customer_name_from_caption(caption: str) -> str:
    """Ambil nama pelanggan dari baris CUSTOMER NAME: pada caption dispatch."""
    for line in (caption or "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            if k.strip().upper() == "CUSTOMER NAME":
                val = v.strip()
                if val and val != "-":
                    return val.upper()
    return ""


def extract_sto_from_caption(caption: str, card_info: dict[str, Any] | None = None) -> str:
    """Ambil kode STO dari card WFM atau baris STO: pada caption dispatch."""
    if isinstance(card_info, dict):
        c_sto = str(card_info.get("sto") or "").strip().upper()
        if c_sto and c_sto != "-":
            return c_sto
    for line in (caption or "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            if k.strip().upper() in ("STO", "WORK ZONE", "WORKZONE"):
                val = v.strip().upper()
                if val and val != "-":
                    return val
    return ""


def _load_psb_daily_store(state_dir: Path) -> dict[str, dict[str, list[dict[str, str]]]]:
    path = state_dir / "psb_daily_list.json"
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _save_psb_daily_store(state_dir: Path, data: dict[str, dict[str, list[dict[str, str]]]]) -> None:
    path = state_dir / "psb_daily_list.json"
    if len(data) > 30:
        for old_k in sorted(data.keys())[:-30]:
            data.pop(old_k, None)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("Gagal menyimpan psb_daily_list.json: %s", exc)


def record_psb_daily_dispatch(
    state_dir: Path,
    tz: Any,
    tech_label: str,
    wonum: str,
    customer_name: str,
    sto: str = "",
    date_key: str | None = None,
) -> None:
    """Catat dispatch WO ke list PSB harian per teknisi (anti-duplikat & pindah otomatis jika re-dispatch)."""
    if not tech_label:
        return
    now_dt = datetime.now(tz)
    dkey = date_key or now_dt.strftime("%Y-%m-%d")
    wo_clean = (wonum or "").strip().upper()
    cust_clean = (customer_name or wo_clean or "-").strip().upper()
    sto_clean = (sto or "").strip().upper()

    store = _load_psb_daily_store(state_dir)
    day_bucket = store.setdefault(dkey, {})

    # Hapus entri lama dengan WONUM yang sama di teknisi mana pun (anti-duplikat / pindah teknisi saat re-dispatch)
    if wo_clean:
        for t_key, entries in list(day_bucket.items()):
            day_bucket[t_key] = [e for e in entries if str(e.get("wonum") or "").upper() != wo_clean]

    tech_entries = day_bucket.setdefault(tech_label, [])
    if not wo_clean and any(str(e.get("customer") or "").upper() == cust_clean for e in tech_entries):
        return
    tech_entries.append({"wonum": wo_clean, "customer": cust_clean, "sto": sto_clean})
    _save_psb_daily_store(state_dir, store)


def _psb_entry_matches_sto(tech_name: str, entry: dict[str, Any], active_stos: set[str]) -> bool:
    if not active_stos or active_stos >= set(AVAILABLE_STOS):
        return True
    e_sto = str(entry.get("sto") or "").strip().upper()
    if e_sto:
        return e_sto in active_stos
    if tech_name in PSB_LIST_TECH_ORDER:
        return bool({"NNK", "SNY"} & active_stos)
    return bool({"MLN", "TPE"} & active_stos)


def reset_psb_daily_list(state_dir: Path, tz: Any, date_key: str | None = None) -> None:
    """Kosongkan list PSB hari ini."""
    dkey = date_key or datetime.now(tz).strftime("%Y-%m-%d")
    store = _load_psb_daily_store(state_dir)
    store[dkey] = {}
    _save_psb_daily_store(state_dir, store)


def format_psb_daily_list(state_dir: Path, tz: Any, date_key: str | None = None) -> str:
    """Format teks LIST PSB sesuai Filter STO aktif (NNK, SNY, MLN, TPE)."""
    now_dt = datetime.now(tz)
    dkey = date_key or now_dt.strftime("%Y-%m-%d")
    try:
        dt_disp = datetime.strptime(dkey, "%Y-%m-%d").strftime("%d/%m/%Y")
    except ValueError:
        dt_disp = now_dt.strftime("%d/%m/%Y")

    active_list = load_sto_filter(state_dir)
    active_stos = set(active_list)
    store = _load_psb_daily_store(state_dir)
    day_bucket = store.get(dkey, {})

    ordered_techs: list[str] = []
    if {"NNK", "SNY"} & active_stos:
        ordered_techs.extend(PSB_LIST_TECH_ORDER)
    for extra in day_bucket.keys():
        if extra not in ordered_techs:
            entries_ex = [e for e in (day_bucket.get(extra) or []) if _psb_entry_matches_sto(extra, e, active_stos)]
            if entries_ex:
                ordered_techs.append(extra)

    sto_hdr = " ".join(active_list) if active_list else "NNK SNY"
    blocks: list[str] = [f"LIST PSB {sto_hdr} {dt_disp}"]
    for tech in ordered_techs:
        entries = [e for e in (day_bucket.get(tech) or []) if _psb_entry_matches_sto(tech, e, active_stos)]
        slots = max(2, len(entries))
        lines = [tech]
        for idx in range(slots):
            val = str(entries[idx].get("customer") or "").strip() if idx < len(entries) else ""
            lines.append(f"{idx + 1}. {val}" if val else f"{idx + 1}. ")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


# ==================== CHECKLIST HASIL PEKERJAAN ====================

CHECKLIST_OPTIONS: tuple[tuple[str, str], ...] = (
    ("done_progress", "Done Progress"),
    ("tech_closed", "Tech Closed"),
    ("scc", "SCC"),
)

CHECKLIST_PROVISIONING_OPTIONS: tuple[tuple[str, str], ...] = (
    ("done_progress", "Done Progress"),
    ("ading", "Ading"),
    ("valins", "Valins"),
)


def get_checklist_options(division: str) -> tuple[tuple[str, str], ...]:
    if _normalize_checklist_division(division) == "provisioning":
        return CHECKLIST_PROVISIONING_OPTIONS
    return CHECKLIST_OPTIONS


def _normalize_checklist_division(division: str) -> str:
    d = (division or "").strip().lower()
    return d if d in ("provisioning", "assurance", "maintenance") else "provisioning"


def _load_checklist_store(state_dir: Path) -> dict[str, dict[str, list[dict[str, Any]]]]:
    path = state_dir / "work_checklist.json"
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _save_checklist_store(state_dir: Path, data: dict[str, dict[str, list[dict[str, Any]]]]) -> None:
    path = state_dir / "work_checklist.json"
    if len(data) > 30:
        for old_k in sorted(data.keys())[:-30]:
            data.pop(old_k, None)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("Gagal menyimpan work_checklist.json: %s", exc)


def record_checklist_order(
    state_dir: Path,
    tz: Any,
    division: str,
    order_id: str,
    customer: str = "",
    tech: str = "",
    area: str = "",
    date_key: str | None = None,
    ticket_status: str = "",
    category: str = "",
) -> None:
    """Tambahkan order ke checklist harian tanpa menimpa status ceklist yang sudah ada."""
    div = _normalize_checklist_division(division)
    oid = (order_id or "").strip().upper()
    cust = (customer or "").strip()
    tname = (tech or "").strip()
    aname = (area or "").strip()
    tstatus = (ticket_status or "").strip().lower()
    cat = (category or "").strip()
    if not oid and not cust:
        return
    dkey = date_key or datetime.now(tz).strftime("%Y-%m-%d")
    store = _load_checklist_store(state_dir)
    items = store.setdefault(dkey, {}).setdefault(div, [])
    existing = None
    for it in items:
        if oid and str(it.get("order_id") or "").upper() == oid:
            existing = it
            break
        if not oid and cust and str(it.get("customer") or "").upper() == cust.upper():
            existing = it
            break
    if existing is not None:
        if cust and not existing.get("customer"):
            existing["customer"] = cust
        if tname and not existing.get("tech"):
            existing["tech"] = tname
        if aname and not existing.get("area"):
            existing["area"] = aname
        if cat:
            existing["category"] = cat
        if tstatus == "closed" or (tstatus and not existing.get("ticket_status")):
            existing["ticket_status"] = tstatus
    else:
        entry: dict[str, Any] = {
            "order_id": oid or cust,
            "customer": cust,
            "tech": tname,
            "area": aname,
            "done_progress": False,
            "tech_closed": False,
            "scc": False,
        }
        if tstatus:
            entry["ticket_status"] = tstatus
        if cat:
            entry["category"] = cat
        items.append(entry)
    _save_checklist_store(state_dir, store)


def sync_checklist_orders(
    state_dir: Path,
    tz: Any,
    division: str,
    date_key: str | None = None,
) -> list[dict[str, Any]]:
    """Sinkronkan order masuk hari ini dari PSB / Assurance closing ke daftar checklist."""
    div = _normalize_checklist_division(division)
    dkey = date_key or datetime.now(tz).strftime("%Y-%m-%d")
    active_stos = set(load_sto_filter(state_dir))
    if div == "provisioning":
        psb_store = _load_psb_daily_store(state_dir)
        for tech_name, entries in psb_store.get(dkey, {}).items():
            for ent in entries or []:
                if not _psb_entry_matches_sto(tech_name, ent, active_stos):
                    continue
                oid = str(ent.get("wonum") or "").strip()
                cust = str(ent.get("customer") or "").strip()
                if oid or cust:
                    record_checklist_order(
                        state_dir,
                        tz,
                        div,
                        oid or cust,
                        customer=cust,
                        tech=tech_name,
                        area=str(ent.get("sto") or ""),
                        date_key=dkey,
                    )
    elif div == "assurance":
        cache = _load_assurance_closing_cache(state_dir, dkey)
        if cache:
            closed_incs: set[str] = set()
            detail_txt = str(cache.get("detail_text") or "")
            current_area = ""
            current_cat = ""
            for raw_line in detail_txt.splitlines():
                stripped = raw_line.strip()
                area_m = re.match(r"^═══\s+(.+?)\s+\(\d+\)\s+═══$", stripped)
                if area_m:
                    current_area = area_m.group(1).strip()
                    current_cat = ""
                    continue
                if stripped.startswith("• "):
                    current_cat = stripped[2:].strip()
                    continue
                inc_m = re.search(r"\b(INC\d{5,})\b", stripped.upper())
                if inc_m:
                    inc_id = inc_m.group(1).upper()
                    closed_incs.add(inc_id)
                    parts = [p.strip() for p in stripped.split("|")]
                    inet = parts[1] if len(parts) > 1 else ""
                    record_checklist_order(
                        state_dir,
                        tz,
                        div,
                        inc_id,
                        customer=inet,
                        area=current_area,
                        date_key=dkey,
                        ticket_status="closed",
                        category=current_cat,
                    )
            for ot in cache.get("open_tickets") or []:
                if not isinstance(ot, dict):
                    continue
                inc_id = str(ot.get("inc") or "").strip().upper()
                if not inc_id or inc_id in closed_incs:
                    continue
                record_checklist_order(
                    state_dir,
                    tz,
                    div,
                    inc_id,
                    customer=str(ot.get("inet") or "").strip(),
                    area=str(ot.get("area") or "").strip(),
                    date_key=dkey,
                    ticket_status="open",
                    category=str(ot.get("category") or "").strip(),
                )
    store = _load_checklist_store(state_dir)
    raw_items = list(store.get(dkey, {}).get(div, []))
    if active_stos >= set(AVAILABLE_STOS):
        return [{**it, "_store_idx": raw_idx} for raw_idx, it in enumerate(raw_items)]
    filtered_items: list[dict[str, Any]] = []
    for raw_idx, it in enumerate(raw_items):
        oid_up = str(it.get("order_id") or "").strip().upper()
        tech_up = str(it.get("tech") or "").strip().upper()
        if div == "provisioning" and (oid_up.startswith("INC") or "[ASSURANCE]" in tech_up or "/ASSURANCE]" in tech_up):
            continue
        hay = f"{it.get('area') or ''} {it.get('tech') or ''}".upper()
        matched_stos = {s for s in AVAILABLE_STOS if s in hay}
        if matched_stos and not (matched_stos & active_stos):
            continue
        if div == "provisioning" and not matched_stos and str(it.get("tech") or "") not in PSB_LIST_TECH_ORDER and not ({"MLN", "TPE"} & active_stos):
            continue
        filtered_items.append({**it, "_store_idx": raw_idx})
    return filtered_items


def toggle_checklist_option(
    state_dir: Path,
    tz: Any,
    division: str,
    idx: int,
    field: str,
    date_key: str | None = None,
) -> dict[str, Any] | None:
    """Toggle status Done Progress / Tech Closed / SCC (multi-centang) atau centang semua."""
    div = _normalize_checklist_division(division)
    dkey = date_key or datetime.now(tz).strftime("%Y-%m-%d")
    store = _load_checklist_store(state_dir)
    items = store.get(dkey, {}).get(div, [])
    if not (0 <= idx < len(items)):
        return None
    item = items[idx]
    opts = get_checklist_options(div)
    if field == "all":
        all_done = all(bool(item.get(k)) for k, _ in opts)
        for k, _ in opts:
            item[k] = not all_done
    elif field in {k for k, _ in opts}:
        item[field] = not bool(item.get(field))
    _save_checklist_store(state_dir, store)
    return item


def render_checklist_list_view(
    state_dir: Path,
    tz: Any,
    division: str,
    *,
    page: int = 0,
    status_filter: str = "all",
) -> tuple[str, InlineKeyboardMarkup]:
    div = _normalize_checklist_division(division)
    now_dt = datetime.now(tz)
    all_items = sync_checklist_orders(state_dir, tz, div, date_key=now_dt.strftime("%Y-%m-%d"))
    sf = status_filter if (div == "assurance" and status_filter in ("all", "open", "closed")) else "all"
    if div == "assurance":
        open_items = [it for it in all_items if str(it.get("ticket_status") or "").lower() != "closed"]
        closed_items = [it for it in all_items if str(it.get("ticket_status") or "").lower() == "closed"]
        if sf == "open":
            items = open_items
        elif sf == "closed":
            items = closed_items
        else:
            items = open_items + closed_items
    else:
        open_items = []
        closed_items = []
        items = all_items

    per_page = 5
    total = len(items)
    max_page = max(0, (total - 1) // per_page) if total else 0
    page = max(0, min(page, max_page))
    chunk = list(enumerate(items))[page * per_page : (page + 1) * per_page]

    header_sub = (
        f"📅 {now_dt.strftime('%d/%m/%Y')} • Total: <b>{len(all_items)}</b> tiket "
        f"(📥 Masuk: <b>{len(open_items)}</b> | ✅ Close: <b>{len(closed_items)}</b>)"
        if div == "assurance"
        else f"📅 {now_dt.strftime('%d/%m/%Y')} • Total: <b>{total}</b> order"
    )
    lines = [
        f"✅ <b>Checklist Hasil Pekerjaan — {div.upper()}</b>",
        header_sub,
        "",
    ]
    buttons: list[list[InlineKeyboardButton]] = []
    if div == "assurance":
        buttons.append(
            [
                InlineKeyboardButton(
                    f"{'• ' if sf == 'all' else ''}📋 Semua ({len(all_items)})",
                    callback_data="chk:list:assurance:0:all",
                ),
                InlineKeyboardButton(
                    f"{'• ' if sf == 'open' else ''}📥 Masuk ({len(open_items)})",
                    callback_data="chk:list:assurance:0:open",
                ),
                InlineKeyboardButton(
                    f"{'• ' if sf == 'closed' else ''}✅ Close ({len(closed_items)})",
                    callback_data="chk:list:assurance:0:closed",
                ),
            ]
        )

    if not items:
        if div == "assurance" and all_items:
            empty_label = "tiket masuk (open)" if sf == "open" else "tiket sudah close"
            lines.append(f"<i>Tidak ada {empty_label} hari ini.</i>")
        else:
            lines.append("<i>Belum ada order masuk hari ini. Klik ➕ Tambah Order untuk menambahkan manual.</i>")
    else:
        grouped: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        for idx, it in chunk:
            if div == "assurance":
                st_lbl = "✅ SUDAH CLOSE" if str(it.get("ticket_status") or "").lower() == "closed" else "📥 TIKET MASUK (OPEN)"
                area_lbl = str(it.get("area") or "AREA LAINNYA").strip()
                grp = f"{st_lbl} — {area_lbl}"
            elif div == "provisioning":
                grp = str(it.get("tech") or "TEKNISI LAINNYA").strip()
            else:
                grp = str(it.get("area") or it.get("tech") or "MAINTENANCE").strip()
            grouped.setdefault(grp, []).append((idx, it))

        opts = get_checklist_options(div)
        short_labels = {
            "done_progress": "DP",
            "tech_closed": "TC",
            "scc": "SCC",
            "ading": "Adg",
            "valins": "Val",
        }
        sf_suffix = f":{sf}" if div == "assurance" else ""
        for grp_name, grp_items in grouped.items():
            lines.append(f"<b>═══ {html.escape(grp_name)} ({len(grp_items)}) ═══</b>")
            last_cat = None
            for idx, it in grp_items:
                if div == "assurance":
                    cat_lbl = str(it.get("category") or "LAINNYA").strip()
                    if cat_lbl != last_cat:
                        lines.append(f"• <b>{html.escape(cat_lbl)}</b>")
                        last_cat = cat_lbl
                oid = str(it.get("order_id") or "-")
                cust = str(it.get("customer") or "").strip()
                extra = f" | {cust}" if cust and cust.upper() != oid.upper() else ""
                dp_ok = bool(it.get("done_progress"))
                off_icon = "❌" if dp_ok else "⬜"
                flags_mini = "".join("✅" if it.get(k) else off_icon for k, _ in opts)
                lines.append(f"  <b>{idx + 1}. {html.escape(oid)}</b>{html.escape(extra)}  {flags_mini}")
                real_idx = int(it.get("_store_idx", idx))
                short_oid = oid[-5:] if (oid.upper().startswith("INC") and len(oid) > 6) else oid[:8]
                buttons.append(
                    [
                        InlineKeyboardButton(
                            f"{idx + 1}. {short_oid}",
                            callback_data=f"chk:ltog:{div}:{page}:{real_idx}:all{sf_suffix}",
                        ),
                        *[
                            InlineKeyboardButton(
                                f"{'✅' if it.get(k) else ('⬜' if k == 'done_progress' else off_icon)} {short_labels.get(k, lbl)}",
                                callback_data=f"chk:ltog:{div}:{page}:{real_idx}:{k}{sf_suffix}",
                            )
                            for k, lbl in opts
                        ],
                    ]
                )
        legend = ", ".join(f"{short_labels.get(k, lbl)}={lbl}" for k, lbl in opts)
        lines.append(f"\n<i>{html.escape(legend)} • Klik nomor untuk centang semua</i>")

    nav_row: list[InlineKeyboardButton] = []
    nav_suffix = f":{sf}" if div == "assurance" else ""
    if page > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"chk:list:{div}:{page - 1}{nav_suffix}"))
    if page < max_page:
        nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"chk:list:{div}:{page + 1}{nav_suffix}"))
    if nav_row:
        buttons.append(nav_row)

    buttons.append(
        [
            InlineKeyboardButton("➕ Tambah Order", callback_data=f"chk:add:{div}"),
            InlineKeyboardButton("📤 Kirim Rekap", callback_data=f"chk:recap:{div}"),
        ]
    )
    refresh_cb = f"chk:refresh:{div}:{page}:{sf}" if div == "assurance" else f"chk:list:{div}:{page}"
    buttons.append(
        [
            InlineKeyboardButton("🔄 Refresh", callback_data=refresh_cb),
            InlineKeyboardButton("⬅️ Kembali", callback_data=f"menu:{div}"),
            InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
        ]
    )
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def render_checklist_detail_view(
    state_dir: Path,
    tz: Any,
    division: str,
    idx: int,
) -> tuple[str, InlineKeyboardMarkup]:
    div = _normalize_checklist_division(division)
    dkey = datetime.now(tz).strftime("%Y-%m-%d")
    store = _load_checklist_store(state_dir)
    items = store.get(dkey, {}).get(div, [])
    if not (0 <= idx < len(items)):
        return render_checklist_list_view(state_dir, tz, div, page=0)

    it = items[idx]
    oid = str(it.get("order_id") or "-")
    cust = str(it.get("customer") or "-")
    tech = str(it.get("tech") or "-")
    area = str(it.get("area") or "-")
    opts = get_checklist_options(div)
    off_icon = "❌" if it.get("done_progress") else "⬜"
    status_lines = [f"• {'✅' if it.get(k) else off_icon} <b>{lbl}</b>" for k, lbl in opts]
    detail_rows = [
        f"• <b>No Order / WO:</b> <code>{html.escape(oid)}</code>",
        f"• <b>Pelanggan / Inet:</b> <code>{html.escape(cust)}</code>",
        f"• <b>Teknisi:</b> <code>{html.escape(tech)}</code>",
    ]
    if div == "assurance" or area != "-":
        detail_rows.append(f"• <b>Area:</b> <code>{html.escape(area)}</code>")
    text = (
        f"📋 <b>Checklist Order — {div.upper()}</b>\n\n"
        + "\n".join(detail_rows)
        + "\n\n<b>Status Checklist:</b>\n"
        + "\n".join(status_lines)
        + "\n\n<i>Klik tombol di bawah untuk centang / hapus centang:</i>"
    )
    all_done = all(bool(it.get(k)) for k, _ in opts)
    buttons = [
        [
            InlineKeyboardButton(
                f"{'✅' if it.get(opts[0][0]) else '⬜'} {opts[0][1]}",
                callback_data=f"chk:tog:{div}:{idx}:{opts[0][0]}",
            ),
            InlineKeyboardButton(
                f"{'✅' if it.get(opts[1][0]) else off_icon} {opts[1][1]}",
                callback_data=f"chk:tog:{div}:{idx}:{opts[1][0]}",
            ),
        ],
        [
            InlineKeyboardButton(
                f"{'✅' if it.get(opts[2][0]) else off_icon} {opts[2][1]}",
                callback_data=f"chk:tog:{div}:{idx}:{opts[2][0]}",
            ),
            InlineKeyboardButton(
                "🔄 Hapus Semua" if all_done else "🚀 Centang Semua",
                callback_data=f"chk:tog:{div}:{idx}:all",
            ),
        ],
        [
            InlineKeyboardButton("⬅️ Daftar Order", callback_data=f"chk:list:{div}:0"),
            InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
        ],
    ]
    return text, InlineKeyboardMarkup(buttons)


def format_checklist_recap_text(state_dir: Path, tz: Any, division: str) -> str:
    div = _normalize_checklist_division(division)
    opts = get_checklist_options(div)
    now_dt = datetime.now(tz)
    items = sync_checklist_orders(state_dir, tz, div, date_key=now_dt.strftime("%Y-%m-%d"))
    dp_done = sum(1 for it in items if bool(it.get("done_progress")))
    dp_not = len(items) - dp_done
    complete = sum(1 for it in items if all(bool(it.get(k)) for k, _ in opts))

    lines = [
        f"REKAP CHECKLIST PEKERJAAN — {div.upper()}",
        f"Waktu: {now_dt.strftime('%d/%m/%Y %H:%M %Z')}",
        f"Done Progress: {dp_done}/{len(items)} | Belum: {dp_not} | Lengkap (3/3): {complete}",
        "",
    ]
    if not items:
        lines.append("(Belum ada order)")
    elif div == "assurance":
        open_items = [it for it in items if str(it.get("ticket_status") or "").lower() != "closed"]
        closed_items = [it for it in items if str(it.get("ticket_status") or "").lower() == "closed"]
        for sec_title, sec_items in (
            (f"📥 TIKET MASUK / OPEN ({len(open_items)})", open_items),
            (f"✅ TIKET SUDAH CLOSE ({len(closed_items)})", closed_items),
        ):
            lines.append(f"━━ {sec_title} ━━")
            if not sec_items:
                lines.append("  (Tidak ada tiket)")
                lines.append("")
                continue
            sec_grouped: dict[str, list[tuple[int, dict[str, Any]]]] = {}
            for idx, it in enumerate(sec_items, start=1):
                grp = str(it.get("area") or "AREA LAINNYA").strip()
                sec_grouped.setdefault(grp, []).append((idx, it))
            for grp_name, grp_items in sec_grouped.items():
                lines.append(f"═══ {grp_name} ({len(grp_items)}) ═══")
                last_cat = None
                for idx, it in grp_items:
                    cat_lbl = str(it.get("category") or "LAINNYA").strip()
                    if cat_lbl != last_cat:
                        lines.append(f"• {cat_lbl}")
                        last_cat = cat_lbl
                    oid = str(it.get("order_id") or "-")
                    cust = str(it.get("customer") or "").strip()
                    info = f" | {cust}" if cust and cust.upper() != oid.upper() else ""
                    dp_ok = bool(it.get("done_progress"))
                    off_icon = "❌" if dp_ok else "⬜"
                    flags = " ".join(f"[{'✅' if it.get(k) else off_icon} {lbl}]" for k, lbl in opts)
                    lines.append(f"  {idx}. {oid}{info}\n     {flags}")
                lines.append("")
        return "\n".join(lines).rstrip()
    grouped: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for idx, it in enumerate(items, start=1):
        if div == "assurance":
            grp = str(it.get("area") or "AREA LAINNYA").strip()
        elif div == "provisioning":
            grp = str(it.get("tech") or "TEKNISI LAINNYA").strip()
        else:
            grp = str(it.get("area") or it.get("tech") or "MAINTENANCE").strip()
        grouped.setdefault(grp, []).append((idx, it))

    for grp_name, grp_items in grouped.items():
        lines.append(f"═══ {grp_name} ({len(grp_items)}) ═══")
        for idx, it in grp_items:
            oid = str(it.get("order_id") or "-")
            cust = str(it.get("customer") or "").strip()
            info = f" | {cust}" if cust and cust.upper() != oid.upper() else ""
            dp_ok = bool(it.get("done_progress"))
            off_icon = "❌" if dp_ok else "⬜"
            flags = " ".join(f"[{'✅' if it.get(k) else off_icon} {lbl}]" for k, lbl in opts)
            lines.append(f"  {idx}. {oid}{info}\n     {flags}")
        lines.append("")
    return "\n".join(lines).rstrip()


async def sync_psb_list_from_channels(
    state_dir: Path,
    tz: Any,
    date_key: str | None = None,
) -> tuple[int, str]:
    """Baca ulang pesan order hari ini di 7 channel teknisi via Telethon untuk melengkapi LIST PSB."""
    now_dt = datetime.now(tz)
    dkey = date_key or now_dt.strftime("%Y-%m-%d")
    api_id_raw = os.getenv("TG_API_ID", "").strip()
    api_hash = os.getenv("TG_API_HASH", "").strip()
    session_str = os.getenv("TG_STRING_SESSION", "").strip()
    if not (api_id_raw and api_hash and session_str):
        return 0, format_psb_daily_list(state_dir, tz, dkey)

    from datetime import timezone as dt_timezone
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    synced = 0
    client = TelegramClient(StringSession(session_str), int(api_id_raw), api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            return 0, format_psb_daily_list(state_dir, tz, dkey)
        for tech_name, ch_id_str in ADING_TECH_CHANNELS.items():
            tech_lbl = resolve_psb_tech_label([tech_name], tech_name, "", [ch_id_str])
            try:
                msgs = await client.get_messages(int(ch_id_str), limit=25)
            except Exception as exc:
                logger.warning("Sync PSB gagal baca channel %s (%s): %s", tech_name, ch_id_str, exc)
                continue
            for msg in reversed(list(msgs)):
                msg_dt = getattr(msg, "date", None)
                txt = getattr(msg, "message", "") or ""
                if not msg_dt or not txt:
                    continue
                if msg_dt.tzinfo is None:
                    msg_dt = msg_dt.replace(tzinfo=dt_timezone.utc)
                local_dkey = msg_dt.astimezone(tz).strftime("%Y-%m-%d")
                if local_dkey != dkey:
                    continue
                cust_nm = extract_customer_name_from_caption(txt)
                wo_key = extract_wo_key("", txt)
                if not cust_nm and not wo_key:
                    continue
                sto_nm = extract_sto_from_caption(txt)
                record_psb_daily_dispatch(state_dir, tz, tech_lbl, wo_key, cust_nm, sto=sto_nm, date_key=dkey)
                synced += 1
    except Exception as exc:
        logger.warning("Sync PSB Telethon error: %s", exc)
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
    return synced, format_psb_daily_list(state_dir, tz, dkey)


async def cmd_listpsb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tampilkan & kirim LIST PSB NNK SNY hari ini."""
    if not update.message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return
    psb_text = format_psb_daily_list(config.schedules_file.parent, config.tzinfo)
    await update.message.reply_html(
        f"<pre>{html.escape(psb_text)}</pre>",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 Refresh", callback_data="prov:psblist"),
                    InlineKeyboardButton("📥 Sync Channel", callback_data="prov:psblist:sync"),
                ],
                [
                    InlineKeyboardButton("📤 Kirim Teks Polos", callback_data="prov:psblist:send"),
                    InlineKeyboardButton("🗑️ Reset Hari Ini", callback_data="prov:psblist:reset"),
                ],
            ]
        ),
    )


def _spawn_provi_rekap_task(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    status_msg: Any,
    range_mode: str = "today",
) -> None:
    """Ambil data PT SATU & SONIC di background lalu kirim file .xlsx PSB PROVI."""
    config: BotConfig = context.bot_data["config"]

    async def _run() -> None:
        try:
            xlsx_bytes, filename, stats = await fetch_and_build_provi_rekap(
                config.schedules_file.parent,
                config.tzinfo,
                range_mode=range_mode,
            )
            caption = (
                f"📊 <b>Rekap Provisioning — {html.escape(str(stats.get('period') or ''))}</b>\n"
                f"• Total Order: <b>{stats.get('total', 0)}</b> ({stats.get('active_days', 0)} hari aktif)\n"
                f"• PT 1 (<code>{html.escape(str(stats.get('pt1_title') or '-'))}</code>): {stats.get('pt1_count', 0)} order (dari {stats.get('scanned_pt1', 0)} pesan)\n"
                f"• SONIC (<code>{html.escape(str(stats.get('sonic_title') or '-'))}</code>): {stats.get('sonic_count', 0)} valins (dari {stats.get('scanned_sonic', 0)} pesan)\n\n"
                "<i>Cek tab PSB PROVI, REKAP PSB, &amp; REKAP HARIAN di file Excel.</i>"
            )
            await context.bot.send_document(
                chat_id=chat_id,
                document=io.BytesIO(xlsx_bytes),
                filename=filename,
                caption=caption,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("⬅️ Kembali ke Provisioning", callback_data="menu:provisioning"),
                            InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                        ]
                    ]
                ),
            )
            try:
                await status_msg.delete()
            except TelegramError:
                pass
        except Exception as exc:
            err_html = f"❌ <b>Gagal membuat Rekap PSB (Excel):</b>\n<code>{html.escape(str(exc))}</code>"
            try:
                await status_msg.edit_text(
                    err_html,
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton("🔄 Coba Lagi", callback_data="prov:rekap_xlsx"),
                                InlineKeyboardButton("⬅️ Kembali ke Provisioning", callback_data="menu:provisioning"),
                            ]
                        ]
                    ),
                )
            except TelegramError:
                await context.bot.send_message(chat_id=chat_id, text=err_html, parse_mode="HTML")

    asyncio.create_task(_run())


async def provi_rekap_custom_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Mulai input rentang tanggal/bulan/tahun kustom untuk Rekap PSB Excel atau GSheet Per Teknisi."""
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    await query.answer()
    is_gsheet = (query.data or "") == "prov:gsheet_sync:custom"
    context.user_data["rekap_custom_target"] = "gsheet_tech" if is_gsheet else "excel"
    title = (
        "📅 Rekap GSheet Per Teknisi — Custom Tanggal"
        if is_gsheet
        else "📅 Filter Rentang Tanggal — Rekap PSB Provisioning"
    )
    extra = (
        "\n\n<i>ℹ️ Data di tab GSheet teknisi (NNK &amp; SNY) akan ditimpa sesuai rentang tanggal ini (urutan kronologis; jika SC dobel hanya data DONE yang dipakai).</i>"
        if is_gsheet
        else ""
    )
    await query.edit_message_text(
        f"<b>{title}</b>\n\n"
        "Ketik rentang tanggal (lengkap dengan <b>tanggal, bulan, dan tahun</b>):\n"
        "• Rentang tanggal: <code>11/11/2026 - 23/12/2026</code>\n"
        "• Satu tanggal: <code>05/12/2026</code>\n"
        f"• Satu bulan penuh: <code>12/2026</code> atau <code>2026-12</code>{extra}",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return PROVI_REKAP_ASK_RANGE


async def provi_rekap_custom_receive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text or not update.effective_chat:
        return PROVI_REKAP_ASK_RANGE
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    try:
        range_mode = parse_custom_rekap_range(update.message.text)
    except ValueError as exc:
        await update.message.reply_html(
            f"⚠️ {html.escape(str(exc))}\n\n"
            "Contoh yang valid:\n"
            "• <code>11/11/2026 - 23/12/2026</code>\n"
            "• <code>05/12/2026</code>\n"
            "• <code>12/2026</code>",
            reply_markup=build_cancel_keyboard(),
        )
        return PROVI_REKAP_ASK_RANGE

    target = str(context.user_data.pop("rekap_custom_target", "excel"))
    if target == "gsheet_tech":
        status_msg = await update.message.reply_html(
            f"⏳ <b>Merekap ADING (NNK &amp; SNY) periode <code>{html.escape(range_mode)}</code> ke Google Sheet Per Teknisi...</b>\n"
            "Mohon tunggu, sedang mengambil data &amp; menyusun urutan kronologis (prioritas DONE jika SC dobel)."
        )

        async def _run_gsheet_range() -> None:
            try:
                res = await sync_ading_group_to_gsheet_range(
                    config.schedules_file.parent,
                    config.tzinfo,
                    ADING_AUTO_ASSIGN_GROUP_ID,
                    range_mode=range_mode,
                    tech_users=load_tech_users(config.schedules_file.parent),
                )
                lines = []
                for item in res["per_tech"]:
                    icon = "✅" if item["ok"] else "❌"
                    lines.append(
                        f"{icon} <b>{html.escape(item['nama'])}</b> ({item['nik']}): "
                        f"<b>{item['count']}</b> order (DONE: {item['done']}, Non-DONE: {item['non_done']})"
                    )
                await status_msg.edit_text(
                    f"✅ <b>Rekap GSheet Per Teknisi Selesai!</b>\n"
                    f"📅 Periode: <b>{html.escape(res['period_label'])}</b>\n"
                    f"📨 Pesan ADING dipindai: <b>{res['scanned']}</b>\n"
                    f"📋 Total baris masuk: <b>{res['total_written']}</b> "
                    f"(DONE: <b>{res['total_done']}</b>, Non-DONE: <b>{res['total_non_done']}</b>)\n\n"
                    + "\n".join(lines),
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton("📗 GSheet 1 (PSB PROVI)", url=PSB_GSHEET_MAIN_URL),
                                InlineKeyboardButton("📗 GSheet 2 (Per Teknisi)", url=PSB_GSHEET_URL),
                            ],
                            [
                                InlineKeyboardButton("📅 Custom Tanggal Lagi", callback_data="prov:gsheet_sync:custom"),
                                InlineKeyboardButton("⬅️ Kembali ke Rekap PSB", callback_data="prov:rekap_xlsx"),
                            ],
                        ]
                    ),
                )
            except Exception as exc:
                await status_msg.edit_text(
                    f"❌ <b>Gagal rekap GSheet Per Teknisi:</b>\n<code>{html.escape(str(exc)[:240])}</code>",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton("⬅️ Kembali ke Rekap PSB", callback_data="prov:rekap_xlsx")]]
                    ),
                )

        asyncio.create_task(_run_gsheet_range())
        return ConversationHandler.END

    status_msg = await update.message.reply_html(
        f"⏳ <b>Mengambil data periode <code>{html.escape(range_mode)}</code> dari grup TEAM PT 1 NUNUKAN &amp; SONIC PT.1 NUNUKAN...</b>\n"
        "Mohon tunggu sebentar, file Excel sedang dibuat."
    )
    _spawn_provi_rekap_task(context, update.effective_chat.id, status_msg, range_mode)
    return ConversationHandler.END


async def cmd_rekappsb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Buat & kirim rekap Provisioning (.xlsx) dari grup PT SATU & SONIC: /rekappsb [today|yesterday|7d|month|01/11/2026-15/11/2026]."""
    if not update.message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return
    raw_arg = " ".join(context.args or []).strip()
    arg = raw_arg.lower() if raw_arg else "today"
    if arg not in ("today", "yesterday", "7d", "month", "prev_month") and not re.fullmatch(r"\d{4}-\d{2}", arg):
        try:
            arg = parse_custom_rekap_range(raw_arg)
        except ValueError:
            arg = "today"
    status_msg = await update.message.reply_html(
        "⏳ <b>Mengambil data dari grup TEAM PT 1 NUNUKAN &amp; SONIC PT.1 NUNUKAN...</b>\n"
        "Mohon tunggu sebentar, file Excel sedang dibuat."
    )
    _spawn_provi_rekap_task(context, update.effective_chat.id, status_msg, arg)


# ==================== LIST CLOSING TIKET ASSURANCE ====================

ASSURANCE_AREA_GROUPS: list[tuple[str, tuple[str, ...]]] = [
    ("NNK01 & NNK05 AREA 1", ("NNK01", "AREA 1")),
    ("NNK02 & NNK04 AREA 2", ("NNK02", "AREA 2")),
    ("NNK04 & NNK06 AREA 3", ("NNK06", "AREA 3")),
]


def parse_assurance_closed_message(text: str) -> dict[str, Any]:
    """Parse HANYA bagian 'CLOSED HARI INI' dari pesan grup Assurance (abaikan saldo/open di atasnya)."""
    all_lines = (text or "").splitlines()
    header = all_lines[0].strip() if all_lines else ""

    # Jika pesan berisi bagian OPEN di atas & bagian CLOSED HARI INI di bawah, potong mulai header CLOSED HARI INI
    closed_start_idx = 0
    for idx, ln in enumerate(all_lines):
        up = ln.strip().upper()
        if "CLOSED HARI INI" in up and "TOTAL" not in up:
            closed_start_idx = idx + 1
    lines = all_lines[closed_start_idx:]

    categories: dict[str, list[dict[str, str]]] = {}
    top_cat = ""
    sub_cat = ""
    last_ticket: dict[str, str] | None = None
    reported_total: int | None = None

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            continue

        tot_m = re.search(r"TOTAL\s+CLOSED\s+HARI\s+INI\s*[:=]\s*(\d+)", stripped, re.IGNORECASE)
        if tot_m:
            reported_total = int(tot_m.group(1))
            break

        if stripped.startswith(("•", "▪", "- ")) and not re.match(r"^\d+\.", stripped):
            lbl = stripped.lstrip("•▪- ").strip()
            indent = len(raw_line) - len(raw_line.lstrip(" "))
            if indent >= 2 and top_cat:
                sub_cat = lbl
            else:
                top_cat = lbl
                sub_cat = ""
            last_ticket = None
            continue

        inc_m = re.search(r"\b(INC\d+)\b", stripped, re.IGNORECASE)
        if inc_m:
            inc = inc_m.group(1).upper()
            parts = [p.strip() for p in stripped.split("|")]
            inet = parts[1] if len(parts) > 1 else ""
            open_t = parts[2] if len(parts) > 2 else ""
            close_t = parts[3] if len(parts) > 3 else ""
            sla = "in" if "👍" in stripped else ("out" if "👎" in stripped else "")
            cat_key = f"{top_cat} — {sub_cat}" if (top_cat and sub_cat) else (top_cat or "LAINNYA")
            item = {
                "inc": inc,
                "inet": inet,
                "open": open_t,
                "close": close_t,
                "sla": sla,
                "odp": "",
                "category": cat_key,
            }
            categories.setdefault(cat_key, []).append(item)
            last_ticket = item
            continue

        if last_ticket is not None:
            if "👍" in stripped and not last_ticket["sla"]:
                last_ticket["sla"] = "in"
            elif "👎" in stripped and not last_ticket["sla"]:
                last_ticket["sla"] = "out"
            elif stripped.upper().startswith("ODP-") or "ODP" in stripped.upper():
                last_ticket["odp"] = stripped

    tickets = [t for lst in categories.values() for t in lst]
    return {
        "header": header,
        "categories": categories,
        "tickets": tickets,
        "reported_total": reported_total if reported_total is not None else len(tickets),
    }


def parse_assurance_open_tickets(text: str) -> list[dict[str, str]]:
    """Ambil semua tiket INC yang masuk / masih OPEN beserta jenis/kategorinya dari pesan grup Assurance."""
    all_lines = (text or "").splitlines()
    upper_full = (text or "").upper()
    closed_header_idx: int | None = None
    for idx, ln in enumerate(all_lines):
        up = ln.strip().upper()
        if "CLOSED HARI INI" in up and "TOTAL" not in up:
            closed_header_idx = idx
            break
    if closed_header_idx is not None:
        scan_lines = all_lines[:closed_header_idx]
    elif "TOTAL CLOSED HARI INI" in upper_full:
        return []
    else:
        scan_lines = all_lines

    results: list[dict[str, str]] = []
    seen: set[str] = set()
    top_cat = ""
    sub_cat = ""
    in_kendala = False
    for raw_line in scan_lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        up = stripped.upper()
        if "TIKET KENDALA" in up:
            in_kendala = True
            top_cat = ""
            sub_cat = ""
            continue
        if stripped.startswith(("•", "▪", "- ")) and not re.match(r"^\d+\.", stripped):
            lbl = stripped.lstrip("•▪- ").strip()
            indent = len(raw_line) - len(raw_line.lstrip(" "))
            if indent >= 2 and top_cat:
                sub_cat = lbl
            else:
                top_cat = lbl
                sub_cat = ""
            continue
        inc_m = re.search(r"\b(INC\d{5,})\b", stripped, re.IGNORECASE)
        if not inc_m:
            continue
        inc = inc_m.group(1).upper()
        if inc in seen:
            continue
        seen.add(inc)
        parts = [p.strip() for p in stripped.split("|")]
        inet = parts[1] if len(parts) > 1 else ""
        if not inet:
            inet_m = re.search(r"\b(1\d{10,12})\b", stripped)
            if inet_m:
                inet = inet_m.group(1)
        base_cat = f"{top_cat} — {sub_cat}" if (top_cat and sub_cat) else (top_cat or "LAINNYA")
        cat_key = f"⚠️ TIKET KENDALA — {base_cat}" if in_kendala else base_cat
        results.append({"inc": inc, "inet": inet, "category": cat_key})
    return results


def _match_assurance_area(title: str) -> str:
    upper = (title or "").upper()
    for area_label, keys in ASSURANCE_AREA_GROUPS:
        if all(k in upper for k in keys):
            return area_label
    return ""


def _load_assurance_closing_cache(state_dir: Path | None, dkey: str) -> dict[str, Any] | None:
    if state_dir is None:
        return None
    path = state_dir / "assurance_closing_cache.json"
    if not path.exists():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and loaded.get("date_key") == dkey:
            return loaded
    except Exception:
        pass
    return None


def _save_assurance_closing_cache(state_dir: Path | None, dkey: str, rep: dict[str, Any]) -> None:
    if state_dir is None:
        return
    path = state_dir / "assurance_closing_cache.json"
    payload = {
        "date_key": dkey,
        "summary_text": rep.get("summary_text", ""),
        "detail_text": rep.get("detail_text", ""),
        "total_closed": int(rep.get("total_closed", 0)),
        "areas_found": list(rep.get("areas_found", [])),
        "open_tickets": list(rep.get("open_tickets", [])),
        "fingerprint": rep.get("fingerprint", ""),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("Gagal menyimpan assurance_closing_cache.json: %s", exc)


def _overlay_checklist_on_closing_report(state_dir: Path | None, dkey: str, rep: dict[str, Any]) -> dict[str, Any]:
    """Tempelkan status Checklist Hasil Pekerjaan (Done Progress, Tech Closed, SCC) ke Laporan Closing Assurance."""
    if state_dir is None:
        return rep
    store = _load_checklist_store(state_dir)
    chk_items = store.get(dkey, {}).get("assurance", [])
    by_inc: dict[str, dict[str, Any]] = {
        str(it.get("order_id") or "").strip().upper(): it
        for it in chk_items
        if isinstance(it, dict) and it.get("order_id")
    }

    def _fmt_flags(inc_id: str) -> str:
        it = by_inc.get(inc_id, {})
        dp_ok = bool(it.get("done_progress"))
        off_icon = "❌" if dp_ok else "⬜"
        return " ".join(f"[{'✅' if it.get(k) else off_icon} {lbl}]" for k, lbl in CHECKLIST_OPTIONS)

    detail_src = str(rep.get("detail_text") or "")
    detail_out: list[str] = []
    inc_ids: list[str] = []
    for line in detail_src.splitlines():
        detail_out.append(line)
        m = re.search(r"\b(INC\d{5,})\b", line.upper())
        if m:
            inc_id = m.group(1).upper()
            inc_ids.append(inc_id)
            detail_out.append(f"     {_fmt_flags(inc_id)}")

    unique_incs = list(dict.fromkeys(inc_ids))
    total_chk = len(unique_incs) if unique_incs else int(rep.get("total_closed") or 0)
    dp_done = sum(1 for inc_id in unique_incs if bool(by_inc.get(inc_id, {}).get("done_progress")))
    full_done = sum(
        1
        for inc_id in unique_incs
        if all(bool(by_inc.get(inc_id, {}).get(k)) for k, _ in CHECKLIST_OPTIONS)
    )
    chk_summary_line = f"Checklist: Done Progress {dp_done}/{total_chk} | Lengkap (3/3): {full_done}"

    summary_src = str(rep.get("summary_text") or "")
    summary_out: list[str] = []
    for line in summary_src.splitlines():
        summary_out.append(line)
        if line.startswith("TOTAL CLOSED HARI INI"):
            summary_out.append(chk_summary_line)

    detail_final_lines: list[str] = []
    for line in detail_out:
        detail_final_lines.append(line)
        if line.startswith("TOTAL CLOSED HARI INI"):
            detail_final_lines.append(chk_summary_line)

    new_summary = "\n".join(summary_out) if summary_out else summary_src
    new_detail = "\n".join(detail_final_lines) if detail_final_lines else detail_src
    is_detail = str(rep.get("text") or "") == detail_src
    return {
        **rep,
        "summary_text": new_summary,
        "detail_text": new_detail,
        "text": new_detail if is_detail else new_summary,
    }


async def fetch_assurance_closing_report(
    tz: Any,
    detail: bool = False,
    state_dir: Path | None = None,
    force_refresh: bool = True,
) -> dict[str, Any]:
    """Ambil pesan CLOSED HARI INI dari 3 grup Assurance (Area 1, 2, 3) via Telethon & susun ringkasannya."""
    now_dt = datetime.now(tz)
    dkey = now_dt.strftime("%Y-%m-%d")
    dt_disp = now_dt.strftime("%d/%m/%Y")
    time_disp = now_dt.strftime("%H:%M WITA")

    if not force_refresh:
        cached = _load_assurance_closing_cache(state_dir, dkey)
        if cached:
            rep_cached = {
                "text": cached["detail_text"] if detail else cached["summary_text"],
                "summary_text": cached["summary_text"],
                "detail_text": cached["detail_text"],
                "total_closed": cached["total_closed"],
                "areas_found": cached["areas_found"],
                "open_tickets": list(cached.get("open_tickets") or []),
                "fingerprint": cached.get("fingerprint", ""),
            }
            return _overlay_checklist_on_closing_report(state_dir, dkey, rep_cached)

    api_id_raw = os.getenv("TG_API_ID", "").strip()
    api_hash = os.getenv("TG_API_HASH", "").strip()
    session_str = os.getenv("TG_STRING_SESSION", "").strip()
    if not (api_id_raw and api_hash and session_str):
        msg = f"LIST CLOSING TIKET ASSURANCE {dt_disp}\n\n⚠️ Telethon (TG_API_ID/TG_API_HASH/TG_STRING_SESSION) belum aktif."
        return {"text": msg, "summary_text": msg, "total_closed": 0, "areas_found": []}

    from datetime import timezone as dt_timezone
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    area_data: dict[str, dict[str, list[dict[str, str]]]] = {lbl: {} for lbl, _ in ASSURANCE_AREA_GROUPS}
    area_found: list[str] = []
    seen_global_inc: set[str] = set()
    open_by_inc: dict[str, dict[str, str]] = {}

    client = TelegramClient(StringSession(session_str), int(api_id_raw), api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            msg = f"LIST CLOSING TIKET ASSURANCE {dt_disp}\n\n⚠️ TG_STRING_SESSION tidak valid."
            return {"text": msg, "summary_text": msg, "total_closed": 0, "areas_found": []}

        target_dialogs: dict[str, Any] = {}
        async for dlg in client.iter_dialogs(limit=200):
            area_lbl = _match_assurance_area(getattr(dlg, "name", "") or "")
            if area_lbl and area_lbl not in target_dialogs:
                target_dialogs[area_lbl] = dlg

        for area_lbl, _ in ASSURANCE_AREA_GROUPS:
            dlg = target_dialogs.get(area_lbl)
            if not dlg:
                continue
            area_found.append(area_lbl)
            msgs = await client.get_messages(dlg.entity, limit=120)
            latest_by_unit: dict[str, tuple[str, str]] = {}
            latest_open_by_unit: dict[str, str] = {}
            for msg in msgs:
                msg_dt = getattr(msg, "date", None)
                txt = getattr(msg, "message", "") or ""
                if not msg_dt or not txt:
                    continue
                if msg_dt.tzinfo is None:
                    msg_dt = msg_dt.replace(tzinfo=dt_timezone.utc)
                local_dt = msg_dt.astimezone(tz)
                if local_dt.strftime("%Y-%m-%d") != dkey:
                    continue
                upper_txt = txt.upper()
                first_line = txt.splitlines()[0].strip().upper()
                unit_m = re.search(r"\b(A\d[A-Z]{2,5}\d{0,2})\b", first_line)
                unit_key = unit_m.group(1) if unit_m else re.sub(r"\d{1,2}[:/.]\d{2}.*", "", first_line).strip()
                if "LIST WO" in upper_txt and unit_key not in latest_open_by_unit:
                    if parse_assurance_open_tickets(txt):
                        latest_open_by_unit[unit_key] = txt
                if "TOTAL CLOSED HARI INI" not in upper_txt and not ("LIST WO" in upper_txt and "CLOSED" in upper_txt):
                    continue
                # Pesan diiterasi dari terbaru ke terlama -> ambil 1 snapshot TERBARU saja per unit!
                if unit_key not in latest_by_unit:
                    latest_by_unit[unit_key] = (local_dt.strftime("%H:%M"), txt)

            for raw_open_txt in latest_open_by_unit.values():
                for ot in parse_assurance_open_tickets(raw_open_txt):
                    oinc = ot["inc"]
                    if oinc not in open_by_inc:
                        open_by_inc[oinc] = {
                            "inc": oinc,
                            "inet": ot.get("inet", ""),
                            "area": area_lbl,
                            "category": ot.get("category", ""),
                        }
                    else:
                        if ot.get("inet") and not open_by_inc[oinc].get("inet"):
                            open_by_inc[oinc]["inet"] = ot["inet"]
                        if ot.get("category") and not open_by_inc[oinc].get("category"):
                            open_by_inc[oinc]["category"] = ot["category"]

            logger.info("[ASSUR] %s -> units=%s", area_lbl, {k: v[0] for k, v in latest_by_unit.items()})
            area_seen_inc: set[str] = set()
            for unit_key, (_ts, raw_txt) in latest_by_unit.items():
                parsed = parse_assurance_closed_message(raw_txt)
                logger.info(
                    "[ASSUR] %s/%s reported=%s parsed=%d cats=%s",
                    area_lbl,
                    unit_key,
                    parsed["reported_total"],
                    len(parsed["tickets"]),
                    {ck: len(cv) for ck, cv in parsed["categories"].items()},
                )
                for cat_key, items in parsed["categories"].items():
                    for item in items:
                        if item["inc"] in area_seen_inc:
                            continue
                        area_seen_inc.add(item["inc"])
                        area_data[area_lbl].setdefault(cat_key, []).append(item)
    except Exception as exc:
        logger.warning("Gagal mengambil List Closing Assurance: %s", exc)
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

    # Susun format Ringkasan (selalu padat & rapi) dan format Rincian (seperti SS kedua)
    grand_cats: dict[str, list[dict[str, str]]] = {}
    summary_blocks: list[str] = [f"📊 LIST CLOSING TIKET ASSURANCE\nTanggal: {dt_disp} (Update {time_disp})"]
    detail_blocks: list[str] = [f"📋 RINCIAN CLOSING TIKET ASSURANCE\nTanggal: {dt_disp} (Update {time_disp})"]

    for area_lbl, _ in ASSURANCE_AREA_GROUPS:
        cats = area_data.get(area_lbl, {})
        area_tickets = [t for lst in cats.values() for t in lst]
        s_lines = [f"▸ {area_lbl} ({len(area_tickets)} Closed)"]
        d_lines = [f"═══ {area_lbl} ({len(area_tickets)}) ═══"]
        if not cats:
            status_note = "  (Belum ada closing hari ini)" if area_lbl in area_found else "  (Grup belum ditemukan di akun Telegram)"
            s_lines.append(status_note)
            d_lines.append(status_note)
        else:
            for cat_key, items in cats.items():
                in_cnt = sum(1 for x in items if x["sla"] == "in")
                out_cnt = sum(1 for x in items if x["sla"] == "out")
                sla_str = f" (👍{in_cnt} 👎{out_cnt})" if (in_cnt or out_cnt) else ""
                s_lines.append(f"  • {cat_key}: {len(items)}{sla_str}")

                d_lines.append(f"• {cat_key}")
                for idx, it in enumerate(items, start=1):
                    sla_icon = " | 👍" if it["sla"] == "in" else (" | 👎" if it["sla"] == "out" else "")
                    row = f"  {idx}. {it['inc']} | {it['inet']} | {it['open']} | {it['close']}{sla_icon}"
                    d_lines.append(row)
                    if it["odp"]:
                        d_lines.append(f"     {it['odp']}")

                for it in items:
                    if it["inc"] not in seen_global_inc:
                        seen_global_inc.add(it["inc"])
                        grand_cats.setdefault(cat_key, []).append(it)

        summary_blocks.append("\n".join(s_lines))
        detail_blocks.append("\n".join(d_lines))

    # Grand total gabungan (unik per INC agar NNK04 tidak terhitung ganda jika masuk 2 grup)
    grand_total = len(seen_global_inc)
    total_in = sum(1 for lst in grand_cats.values() for x in lst if x["sla"] == "in")
    total_out = sum(1 for lst in grand_cats.values() for x in lst if x["sla"] == "out")
    gt_lines = ["━━━━━━━━━━━━━━━━━━━━", "📌 REKAP GABUNGAN HARI INI"]
    for cat_key, items in grand_cats.items():
        ic = sum(1 for x in items if x["sla"] == "in")
        oc = sum(1 for x in items if x["sla"] == "out")
        ss = f" (👍{ic} 👎{oc})" if (ic or oc) else ""
        gt_lines.append(f"• {cat_key}: {len(items)}{ss}")
    gt_sla = f" (👍 {total_in} | 👎 {total_out})" if (total_in or total_out) else ""
    gt_lines.append(f"TOTAL CLOSED HARI INI : {grand_total}{gt_sla}")
    gt_block = "\n".join(gt_lines)

    summary_blocks.append(gt_block)
    detail_blocks.append(gt_block)
    summary_text = "\n\n".join(summary_blocks)
    detail_text = "\n\n".join(detail_blocks)
    open_tickets = [v for k, v in open_by_inc.items() if k not in seen_global_inc]
    fp = "|".join(sorted(seen_global_inc)) + f":{total_in}:{total_out}:open={len(open_tickets)}"
    result = {
        "text": detail_text if detail else summary_text,
        "summary_text": summary_text,
        "detail_text": detail_text,
        "total_closed": grand_total,
        "areas_found": area_found,
        "open_tickets": open_tickets,
        "fingerprint": fp,
    }
    _save_assurance_closing_cache(state_dir, dkey, result)
    return _overlay_checklist_on_closing_report(state_dir, dkey, result)


async def cmd_listclosing(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ambil & tampilkan List Closing Tiket Assurance hari ini dari 3 grup Area."""
    if not update.message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return
    rep = await fetch_assurance_closing_report(
        config.tzinfo,
        detail=False,
        state_dir=config.schedules_file.parent,
        force_refresh=False,
    )
    await update.message.reply_html(
        f"<pre>{html.escape(rep['summary_text'])}</pre>",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 Refresh", callback_data="assur:closing:refresh"),
                    InlineKeyboardButton("📄 Rincian INC", callback_data="assur:closing:detail"),
                ],
                [InlineKeyboardButton("📤 Kirim ke Chat Ini", callback_data="assur:closing:send")],
            ]
        ),
    )


# ==================== LIFECYCLE & CLI ====================


async def cmd_otp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Masukkan 6 digit kode OTP untuk WFM FLOW Standalone Worker."""
    if not update.message:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return
    worker: WfmFlowWorker | None = context.bot_data.get("wfm_worker")
    code = " ".join(context.args or []).strip()
    if not code:
        await update.message.reply_html("Gunakan format: <code>/otp 123456</code>")
        return
    if worker and worker.submit_otp(code):
        await update.message.reply_html("✅ Kode OTP diterima! Melanjutkan proses WFM FLOW...")
    else:
        await update.message.reply_html("ℹ️ Saat ini tidak ada sesi WFM FLOW yang sedang menunggu OTP.")


async def cmd_wo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Standalone ambil SS HD Workorder langsung dari WFM FLOW: /wo <WONUM/No AO/No SC> [opsional: nama/NIK teknisi]."""
    if not update.message or not update.effective_chat:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    args = context.args or []
    if not args:
        await update.message.reply_html(
            "<b>🖥️ WFM FLOW Standalone</b>\n\n"
            "Silakan langsung masukkan <b>No AO</b>, <b>No SC</b>, atau <b>No WO</b> "
            "(contoh: <code>WO069272106</code> atau <code>AOi4261128103031812876ff0</code>):",
            reply_markup=build_cancel_keyboard(),
        )
        return WO_ASK_QUERY
    raw_query = args[0].strip()
    wonum = raw_query.upper() if re.fullmatch(r"WO\d{5,}", raw_query, re.IGNORECASE) else raw_query
    tech_query = " ".join(args[1:]).strip()
    worker: WfmFlowWorker = context.bot_data["wfm_worker"]
    chat_id = update.effective_chat.id

    status_msg = await update.message.reply_html(f"⏳ Mengambil SS HD <b>{html.escape(wonum)}</b> dari WFM FLOW...")

    async def _notify_otp(msg_html: str) -> None:
        await context.bot.send_message(chat_id=chat_id, text=msg_html, parse_mode="HTML")

    async def _run_wo_task() -> None:
        try:
            card = await worker.capture_workorder(wonum, _notify_otp)
            caption = build_flow_summary_caption(str(card.get("wo") or wonum), card)
            wo_keys = extract_wo_keys(wonum, caption, card)
            resolved_wo = wo_keys[0] if wo_keys else extract_wo_key(str(card.get("wo") or wonum), caption)
            html_caption, reply_markup = format_dispatch_caption_and_markup(caption)
            bio = io.BytesIO(card["png_bytes"])
            bio.name = f"{resolved_wo}.png"

            if tech_query:
                known_groups = context.bot_data.get("known_groups", {})
                matched = find_matching_technician_channels(known_groups, tech_query, tech_query, tech_query)
                if matched:
                    sent_titles: list[str] = []
                    sent_records: list[dict[str, Any]] = []
                    for cid_str, title in matched:
                        target_cid = _normalize_chat_id(cid_str)
                        b2 = io.BytesIO(card["png_bytes"])
                        b2.name = f"{resolved_wo}.png"
                        sent_msg = await context.bot.send_photo(
                            chat_id=target_cid,
                            photo=b2,
                            caption=html_caption,
                            parse_mode="HTML",
                            reply_markup=reply_markup,
                        )
                        sent_titles.append(title)
                        actual_cid = getattr(getattr(sent_msg, "chat", None), "id", None) or target_cid
                        sent_records.append({"chat_id": actual_cid, "message_id": sent_msg.message_id})
                    await replace_previous_wo_messages(
                        context.bot,
                        config.schedules_file.parent,
                        resolved_wo,
                        sent_records,
                        extra_keys=wo_keys[1:],
                    )
                    tech_lbl = resolve_psb_tech_label(sent_titles, tech_query, tech_query, [c for c, _ in matched])
                    cust_nm = extract_customer_name_from_caption(caption)
                    sto_nm = extract_sto_from_caption(caption, card)
                    record_psb_daily_dispatch(
                        config.schedules_file.parent,
                        config.tzinfo,
                        tech_lbl,
                        resolved_wo,
                        cust_nm,
                        sto=sto_nm,
                    )
                    await status_msg.edit_text(
                        f"✅ SS HD <b>{html.escape(resolved_wo)}</b> berhasil dikirim ke channel: <b>{html.escape(', '.join(sent_titles))}</b>!",
                        parse_mode="HTML",
                    )
                    return

            sent_msg = await context.bot.send_photo(
                chat_id=chat_id,
                photo=bio,
                caption=html_caption,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
            await replace_previous_wo_messages(
                context.bot,
                config.schedules_file.parent,
                resolved_wo,
                [{"chat_id": chat_id, "message_id": sent_msg.message_id}],
                extra_keys=wo_keys[1:],
            )
            await status_msg.delete()
        except Exception as exc:
            err_html = f"❌ Gagal mengambil <b>{html.escape(wonum)}</b>:\n<code>{html.escape(str(exc))}</code>"
            try:
                await status_msg.delete()
            except TelegramError:
                pass
            await context.bot.send_message(chat_id=chat_id, text=err_html, parse_mode="HTML")

    asyncio.create_task(_run_wo_task())
    return ConversationHandler.END


async def wo_receive_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text or not update.effective_chat:
        return WO_ASK_QUERY
    parts = update.message.text.strip().split()
    if not parts:
        await update.message.reply_text("Masukkan No AO, No SC, atau No WO:")
        return WO_ASK_QUERY
    context.args = parts
    return await cmd_wo(update, context)


def _spawn_ont_task(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    status_msg: Any,
    no_internet: str,
    *,
    do_reboot: bool,
    allow_fast_reboot: bool = False,
) -> None:
    """Jalankan Ukur / Restart ONT (IboosterDiagnosticBot) di background agar bot tetap responsif."""
    config: BotConfig | None = context.bot_data.get("config")
    lensa_dir = config.schedules_file.parent if config is not None else None
    worker: LensaOntWorker = context.bot_data.setdefault("lensa_worker", LensaOntWorker(state_dir=lensa_dir))

    async def _run_ont() -> None:
        try:
            result = await (
                worker.reboot_ont(no_internet, allow_fast_reboot=allow_fast_reboot)
                if do_reboot
                else worker.ukur_ont(no_internet)
            )
            report_html = format_ont_report_html(result, include_reboot=do_reboot)
            rows: list[list[InlineKeyboardButton]] = []
            if not do_reboot and result.get("found"):
                rows.append(
                    [InlineKeyboardButton("🔄 Reboot ONT Ini", callback_data=f"prov:ont:doreboot:{result['no_internet']}")]
                )
            rows.append(
                [InlineKeyboardButton("📶 Ukur / Restart ONT Lain", callback_data="prov:ont:ukur")]
            )
            is_tech_chat = bool(config and _is_tech_chat(chat_id, config, context.bot_data))
            rows.append(
                [InlineKeyboardButton("⬅️ Menu Teknisi", callback_data="menu:home")]
                if is_tech_chat
                else [
                    InlineKeyboardButton("⬅️ Kembali ke Provisioning", callback_data="menu:provisioning"),
                    InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                ]
            )
            await status_msg.edit_text(
                report_html,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(rows),
            )
        except Exception as exc:
            err_html = (
                f"❌ <b>Gagal {'Restart' if do_reboot else 'Ukur'} ONT</b> "
                f"(<code>{html.escape(no_internet)}</code>):\n<code>{html.escape(str(exc))}</code>"
            )
            is_tech_chat = bool(config and _is_tech_chat(chat_id, config, context.bot_data))
            err_low = str(exc).lower()
            is_auth_err = any(
                kw in err_low
                for kw in ("login lensa-chat", "kredensial lensa-chat", "terkunci", "password", "unauthorized", "401")
            )
            err_rows: list[list[InlineKeyboardButton]] = []
            if not is_tech_chat and is_auth_err:
                err_rows.append(
                    [InlineKeyboardButton("🔑 Ganti Password I-Booster", callback_data=f"prov:ont:setpass:{no_internet}")]
                )
            err_rows.append(
                [InlineKeyboardButton("⬅️ Menu Teknisi", callback_data="menu:home")]
                if is_tech_chat
                else [
                    InlineKeyboardButton("⬅️ Kembali ke Provisioning", callback_data="menu:provisioning"),
                    InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                ]
            )
            try:
                await status_msg.edit_text(
                    err_html,
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(err_rows),
                )
            except TelegramError:
                await context.bot.send_message(chat_id=chat_id, text=err_html, parse_mode="HTML")

    asyncio.create_task(_run_ont())


async def ont_setpass_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Mulai alur perbarui password (atau NIK|password) untuk Lensa Ops/TACC, I-Booster, WFM FLOW, atau OSS."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await query.answer("Khusus Admin.", show_alert=True)
        return ConversationHandler.END
    await query.answer()

    qdata = query.data
    retry_no = ""
    if qdata.startswith("cred:set:"):
        target = qdata.split(":", 2)[2].strip().lower()
    else:
        target = "lensa"
        parts = qdata.split(":")
        retry_no = parts[3].strip() if len(parts) >= 4 and parts[3].strip().isdigit() else ""

    labels = {
        "ops": "Lensa Ops / TACC (ops.tacc.id)",
        "lensa": "I-Booster / Lensa-Chat",
        "flow": "WFM FLOW (flow.telkomakses.co.id)",
        "oss": "OSS / NOSSA Incident (insera-sso.telkom.co.id)",
    }
    label = labels.get(target, "I-Booster / Lensa-Chat")
    context.user_data["cred_target"] = target if target in labels else "lensa"
    context.user_data["ont_setpass_retry_no"] = retry_no
    await query.edit_message_text(
        f"<b>🔑 Perbarui Password — {html.escape(label)}</b>\n\n"
        f"Silakan ketik <b>Password Baru</b> untuk akun {html.escape(label)}.\n"
        "Jika sekaligus ganti NIK/Username, ketik format: <code>NIK|PASSWORD_BARU</code>\n\n"
        "<i>Pesan password Anda akan langsung dihapus otomatis demi keamanan.</i>",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return ONT_SET_PASS


async def ont_setpass_receive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Simpan password baru untuk layanan terpilih (Lensa Ops/TACC, I-Booster, WFM FLOW, OSS) & uji login bila didukung."""
    if not update.message or not update.message.text or not update.effective_chat:
        return ONT_SET_PASS
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END

    raw_input = update.message.text.strip()
    try:
        await update.message.delete()
    except Exception:
        pass

    new_user: str | None = None
    new_pass = raw_input
    if "|" in raw_input:
        u_part, p_part = raw_input.split("|", 1)
        new_user = u_part.strip() or None
        new_pass = p_part.strip()

    target = str(context.user_data.get("cred_target") or "lensa").strip().lower()
    state_dir = config.schedules_file.parent
    chat_id = update.effective_chat.id

    if target == "ops":
        ops_worker: OpsAssignWorker = context.bot_data.setdefault("ops_worker", OpsAssignWorker(state_dir))
        try:
            saved_user, _ = ops_worker.set_credentials(new_pass, new_user)
        except ValueError as exc:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"⚠️ {html.escape(str(exc))}\n\nSilakan ketik ulang password baru:",
                parse_mode="HTML",
                reply_markup=build_cancel_keyboard(),
            )
            return ONT_SET_PASS

        status_msg = await context.bot.send_message(
            chat_id=chat_id,
            text=f"⏳ <b>Menguji login Lensa Ops / TACC</b> untuk NIK <code>{html.escape(saved_user)}</code>...",
            parse_mode="HTML",
        )

        async def _notify_ops(msg_html: str) -> None:
            try:
                await context.bot.send_message(chat_id=chat_id, text=msg_html, parse_mode="HTML")
            except Exception:
                pass

        try:
            await ops_worker.ensure_logged_in(_notify_ops)
        except Exception as exc:
            await status_msg.edit_text(
                f"❌ <b>Login Lensa Ops / TACC masih gagal</b> untuk NIK <code>{html.escape(saved_user)}</code>:\n"
                f"<code>{html.escape(str(exc))}</code>\n\n"
                "Silakan ketik ulang <b>Password Baru</b> (atau <code>NIK|PASSWORD_BARU</code>), atau klik Batal:",
                parse_mode="HTML",
                reply_markup=build_cancel_keyboard(),
            )
            return ONT_SET_PASS

        context.user_data.pop("cred_target", None)
        await status_msg.edit_text(
            f"✅ <b>Password Lensa Ops / TACC berhasil diperbarui &amp; login sukses!</b>\n"
            f"🪪 NIK aktif: <code>{html.escape(saved_user)}</code>\n"
            "<i>Sesi Assign &amp; Auto-Assign ADING sudah aktif dengan password baru.</i>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔑 Kelola Password Login", callback_data="cred:menu")],
                    [InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home")],
                ]
            ),
        )
        return ConversationHandler.END

    if target in ("flow", "oss"):
        try:
            if target == "flow":
                fw: WfmFlowWorker = context.bot_data.setdefault("wfm_worker", WfmFlowWorker(state_dir))
                saved_user, _ = fw.set_credentials(new_pass, new_user)
                svc_name = "WFM FLOW"
            else:
                ow: OssIncidentWorker = context.bot_data.setdefault("oss_worker", OssIncidentWorker(state_dir))
                saved_user, _ = ow.set_credentials(new_pass, new_user)
                svc_name = "OSS / NOSSA Incident"
        except ValueError as exc:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"⚠️ {html.escape(str(exc))}\n\nSilakan ketik ulang password baru:",
                parse_mode="HTML",
                reply_markup=build_cancel_keyboard(),
            )
            return ONT_SET_PASS

        context.user_data.pop("cred_target", None)
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"✅ <b>Password {html.escape(svc_name)} berhasil diperbarui!</b>\n"
                f"🪪 NIK aktif: <code>{html.escape(saved_user)}</code>\n"
                "<i>Sesi lama sudah direset dan login berikutnya akan otomatis memakai password baru.</i>"
            ),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔑 Kelola Password Login", callback_data="cred:menu")],
                    [InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home")],
                ]
            ),
        )
        return ConversationHandler.END

    worker: LensaOntWorker = context.bot_data.setdefault(
        "lensa_worker", LensaOntWorker(state_dir=state_dir)
    )
    try:
        saved_user, _ = worker.set_credentials(new_pass, new_user)
    except ValueError as exc:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"⚠️ {html.escape(str(exc))}\n\nSilakan ketik ulang password baru:",
            parse_mode="HTML",
            reply_markup=build_cancel_keyboard(),
        )
        return ONT_SET_PASS

    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"⏳ <b>Menguji login Lensa-Chat</b> untuk NIK <code>{html.escape(saved_user)}</code>...",
        parse_mode="HTML",
    )
    try:
        verified_user = await worker.verify_login()
    except Exception as exc:
        await status_msg.edit_text(
            f"❌ <b>Login masih gagal</b> untuk NIK <code>{html.escape(saved_user)}</code>:\n"
            f"<code>{html.escape(str(exc))}</code>\n\n"
            "Silakan ketik ulang <b>Password Baru</b> (atau <code>NIK|PASSWORD_BARU</code>), atau klik Batal:",
            parse_mode="HTML",
            reply_markup=build_cancel_keyboard(),
        )
        return ONT_SET_PASS

    context.user_data.pop("cred_target", None)
    retry_no = str(context.user_data.pop("ont_setpass_retry_no", "") or "").strip()
    if retry_no:
        await status_msg.edit_text(
            f"✅ <b>Password I-Booster berhasil diperbarui!</b> (NIK: <code>{html.escape(verified_user)}</code>)\n"
            f"⏳ Melanjutkan ukur ONT <code>{html.escape(retry_no)}</code>...",
            parse_mode="HTML",
        )
        _spawn_ont_task(context, chat_id, status_msg, retry_no, do_reboot=False)
        return ConversationHandler.END

    await status_msg.edit_text(
        f"✅ <b>Password I-Booster berhasil diperbarui &amp; login sukses!</b>\n"
        f"🪪 NIK aktif: <code>{html.escape(verified_user)}</code>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("📶 Ukur / Restart ONT", callback_data="prov:ont:ukur")],
                [
                    InlineKeyboardButton("⬅️ Kembali ke Provisioning", callback_data="menu:provisioning"),
                    InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                ],
            ]
        ),
    )
    return ConversationHandler.END


async def ont_ask_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Mulai alur interaktif Restart / Ukur ONT dari menu Provisioning."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    await query.answer()

    mode = "restart" if query.data.endswith(":restart") else "ukur"
    context.user_data["ont_mode"] = mode
    title = "🔄 Restart ONT (I-Booster)" if mode == "restart" else "📶 Ukur ONT (I-Booster)"
    desc = (
        "Bot akan menjalankan <code>/ukur</code> → <b>No. Internet</b> → <code>/reboot</code> otomatis di <b>IboosterDiagnosticBot</b>."
        if mode == "restart"
        else "Bot akan menjalankan <code>/ukur</code> → <b>No. Internet</b> di <b>IboosterDiagnosticBot</b>."
    )
    await query.edit_message_text(
        f"<b>{title}</b>\n\n"
        f"{desc}\n\n"
        "Silakan ketik <b>Nomor Internet</b> (contoh: <code>162511006691</code>):",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return ONT_ASK_NUMBER


async def ont_receive_number(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text or not update.effective_chat:
        return ONT_ASK_NUMBER
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END

    try:
        clean_no = normalize_internet_number(update.message.text)
    except ValueError as exc:
        await update.message.reply_text(str(exc), reply_markup=build_cancel_keyboard())
        return ONT_ASK_NUMBER

    mode = str(context.user_data.pop("ont_mode", "restart"))
    do_reboot = mode == "restart"
    label = "Mengukur &amp; me-restart" if do_reboot else "Mengukur"
    status_msg = await update.message.reply_html(
        f"⏳ <b>{label} ONT</b> <code>{clean_no}</code> via IboosterDiagnosticBot..."
    )
    _spawn_ont_task(context, update.effective_chat.id, status_msg, clean_no, do_reboot=do_reboot)
    return ConversationHandler.END


async def cmd_restartont(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Perintah cepat: /restartont [No. Internet] (jika tanpa argumen, langsung minta input No. Internet)."""
    if not update.message or not update.effective_chat:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    args = context.args or []
    if not args:
        context.user_data["ont_mode"] = "restart"
        await update.message.reply_html(
            "<b>🔄 Restart ONT (I-Booster)</b>\n\n"
            "Silakan langsung ketik <b>Nomor Internet</b> (contoh: <code>162511006691</code>):",
            reply_markup=build_cancel_keyboard(),
        )
        return ONT_ASK_NUMBER
    try:
        clean_no = normalize_internet_number(args[0])
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return ConversationHandler.END
    status_msg = await update.message.reply_html(
        f"⏳ <b>Mengukur &amp; me-restart ONT</b> <code>{clean_no}</code> via IboosterDiagnosticBot..."
    )
    _spawn_ont_task(context, update.effective_chat.id, status_msg, clean_no, do_reboot=True)
    return ConversationHandler.END


async def cmd_ukuront(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Perintah cepat: /ukuront [No. Internet] (jika tanpa argumen, langsung minta input No. Internet)."""
    if not update.message or not update.effective_chat:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    args = context.args or []
    if not args:
        context.user_data["ont_mode"] = "ukur"
        await update.message.reply_html(
            "<b>📶 Ukur / Restart ONT (I-Booster)</b>\n\n"
            "Silakan langsung ketik <b>Nomor Internet</b> (contoh: <code>162511006691</code>):",
            reply_markup=build_cancel_keyboard(),
        )
        return ONT_ASK_NUMBER
    try:
        clean_no = normalize_internet_number(args[0])
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return ConversationHandler.END
    status_msg = await update.message.reply_html(
        f"⏳ <b>Mengukur ONT</b> <code>{clean_no}</code> via IboosterDiagnosticBot..."
    )
    _spawn_ont_task(context, update.effective_chat.id, status_msg, clean_no, do_reboot=False)
    return ConversationHandler.END


AVAILABLE_STOS: tuple[str, ...] = ("NNK", "SNY", "MLN", "TPE")


def load_sto_filter(state_dir: Path) -> list[str]:
    path = state_dir / "sto_filter.json"
    if not path.exists():
        return ["NNK", "SNY"]
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, list):
            cleaned = [s for s in AVAILABLE_STOS if s in {str(x).strip().upper() for x in loaded}]
            if cleaned:
                return cleaned
    except Exception:
        pass
    return ["NNK", "SNY"]


def save_sto_filter(state_dir: Path, stos: list[str]) -> list[str]:
    cleaned = [s for s in AVAILABLE_STOS if s in {str(x).strip().upper() for x in stos}]
    if not cleaned:
        cleaned = list(AVAILABLE_STOS)
    path = state_dir / "sto_filter.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("Gagal menyimpan sto_filter.json: %s", exc)
    return cleaned


def filter_technicians_by_sto(techs: list[dict[str, str]], selected_stos: list[str]) -> list[dict[str, str]]:
    active = {s.strip().upper() for s in selected_stos if s.strip()}
    if not active or active == set(AVAILABLE_STOS):
        return list(techs)
    out: list[dict[str, str]] = []
    for item in techs:
        lbl = str(item.get("label") or "").upper()
        # Cek tag [NNK/...] atau [SNY/...] di label teknisi
        m = re.search(r"\[([A-Z0-9,/]+)", lbl)
        if m:
            parts = {p.strip() for p in re.split(r"[,/]+", m.group(1)) if p.strip()}
            if parts & set(AVAILABLE_STOS):
                if parts & active:
                    out.append(item)
                continue
        out.append(item)
    return out


def render_sto_filter_menu(selected_stos: list[str], *, from_picker: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    ctx_mode = "picker" if from_picker else "menu"
    selected_set = {s.upper() for s in selected_stos}
    active_str = ", ".join(s for s in AVAILABLE_STOS if s in selected_set) or "-"
    text = (
        "🎛️ <b>Filter STO Teknisi &amp; Order</b>\n\n"
        f"STO aktif saat ini: <code>{html.escape(active_str)}</code>\n"
        "Klik STO di bawah untuk aktifkan / nonaktifkan (minimal 1 STO):"
    )
    rows = [
        [
            InlineKeyboardButton(
                f"{'✅' if s in selected_set else '⬜'} {s}",
                callback_data=f"sto:tog:{s}:{ctx_mode}",
            )
            for s in AVAILABLE_STOS[:2]
        ],
        [
            InlineKeyboardButton(
                f"{'✅' if s in selected_set else '⬜'} {s}",
                callback_data=f"sto:tog:{s}:{ctx_mode}",
            )
            for s in AVAILABLE_STOS[2:]
        ],
        [InlineKeyboardButton("🌐 Pilih Semua (4 STO)", callback_data=f"sto:all:{ctx_mode}")],
    ]
    if from_picker:
        rows.append([InlineKeyboardButton("⬅️ Kembali ke Pilih Teknisi", callback_data="ops:backpicker")])
    else:
        rows.append(
            [
                InlineKeyboardButton("⬅️ Kembali ke Setting", callback_data="menu:setting"),
                InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
            ]
        )
    return text, InlineKeyboardMarkup(rows)


def _render_ops_picker_view(session: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    """Bangun teks detail order Lensa Ops + tombol pilihan teknisi berpaginasi."""
    query_text = str(session.get("query") or "")
    order_data: dict[str, Any] = session.get("order") or {}
    sto = str(session.get("sto") or "")
    techs: list[dict[str, str]] = session.get("technicians") or []
    flt = str(session.get("filter") or "").strip()
    origin = str(session.get("origin") or "prov")
    page = max(0, int(session.get("page") or 0))
    per_page = 10

    indexed = list(enumerate(techs))
    if flt:
        flt_low = flt.lower()
        indexed = [
            (idx, item)
            for idx, item in indexed
            if flt_low in item["label"].lower() or flt_low in item["value"].lower()
        ]

    total = len(indexed)
    max_page = max(0, (total - 1) // per_page) if total else 0
    if page > max_page:
        page = max_page
    slice_items = indexed[page * per_page : (page + 1) * per_page]

    summary = format_ops_order_summary_html(query_text, order_data, sto)
    flt_note = f"\n🔍 Filter aktif: <code>{html.escape(flt)}</code> ({total} cocok)" if flt else ""
    if total > 0:
        prompt_line = f"\n\n👷 <b>Pilih Teknisi</b> (Hal {page + 1}/{max_page + 1} • {total} teknisi):{flt_note}"
    else:
        prompt_line = f"\n\n⚠️ <i>Tidak ada teknisi ditemukan untuk STO <code>{html.escape(sto or '-')}</code>.</i>{flt_note}"

    buttons: list[list[InlineKeyboardButton]] = []
    for orig_idx, item in slice_items:
        lbl = item["label"]
        if len(lbl) > 42:
            lbl = lbl[:39] + "..."
        buttons.append([InlineKeyboardButton(f"👷 {lbl}", callback_data=f"ops:pick:{orig_idx}")])

    nav_row: list[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"ops:page:{page - 1}"))
    if page < max_page:
        nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"ops:page:{page + 1}"))
    if nav_row:
        buttons.append(nav_row)

    tool_row: list[InlineKeyboardButton] = []
    if not session.get("tech_locked"):
        tool_row.extend(
            [
                InlineKeyboardButton("🔍 Cari Nama / NIK", callback_data="ops:filter"),
                InlineKeyboardButton(
                    f"🎛️ STO ({','.join(session.get('sto_filter') or AVAILABLE_STOS)})",
                    callback_data="sto:frompicker",
                ),
            ]
        )
        if flt:
            tool_row.append(InlineKeyboardButton("🔄 Reset Filter", callback_data="ops:resetfilter"))
    if tool_row:
        buttons.append(tool_row)

    back_cb = "menu:home" if session.get("is_tech_only") else ("menu:assurance" if origin == "assur" else "menu:provisioning")
    back_lbl = "⬅️ Menu Teknisi" if session.get("is_tech_only") else ("⬅️ Kembali ke Assurance" if origin == "assur" else "⬅️ Kembali ke Provisioning")
    buttons.append(
        [
            InlineKeyboardButton(back_lbl, callback_data=back_cb),
            InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
        ]
    )
    return summary + prompt_line, InlineKeyboardMarkup(buttons)


def _render_ops_addwo_view(session: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    """Bangun tampilan kartu hasil '+ Add WO' seperti modal Lensa Ops (status, chief, deskripsi, tombol Re-push / Pilih Teknisi)."""
    query_text = str(session.get("query") or "")
    meta: dict[str, Any] = session.get("add_wo_meta") or {}
    origin = str(session.get("origin") or "assur")
    is_asr = str(meta.get("kind") or ("assurance" if query_text.upper().startswith("INC") else "fulfillment")).lower() == "assurance"
    title_id = str(meta.get("inc") or meta.get("wonum") or query_text).strip()
    status_val = str(meta.get("status") or "—").strip() or "—"
    date_lbl = "Reported date" if is_asr else "Schedule"
    date_val = str((meta.get("reported_date") if is_asr else meta.get("booking_date")) or "—").strip() or "—"
    booking_id = str(meta.get("booking_id") or "—").strip() or "—"
    chief = str(meta.get("current_chief") or "—").strip() or "—"
    desc = str(meta.get("description") or "").strip()
    if len(desc) > 500:
        desc = desc[:497] + "..."

    lines = [
        f"<b>➕ Add WO — <code>{html.escape(title_id)}</code></b>",
        "",
    ]
    if is_asr:
        lines.append(f"• <b>INC:</b> <code>{html.escape(title_id)}</code>")
    else:
        lines.append(f"• <b>WO:</b> <code>{html.escape(title_id)}</code>")
    lines.extend(
        [
            f"• <b>Status:</b> <code>{html.escape(status_val)}</code>",
            f"• <b>{date_lbl}:</b> <code>{html.escape(date_val)}</code>",
            f"• <b>Booking ID:</b> <code>{html.escape(booking_id)}</code>",
            f"• <b>Current chief:</b> <code>{html.escape(chief)}</code>",
        ]
    )
    if desc:
        lines.extend(["", f"<code>{html.escape(desc)}</code>"])

    already = bool(meta.get("already_assigned")) or (chief != "—")
    if already and chief != "—":
        lines.extend(["", f"<i>Already assigned to <b>{html.escape(chief)}</b> — re-push or pick another.</i>"])
        pick_lbl = "👷 Re-push / Pilih Teknisi"
    else:
        lines.extend(["", "<i>No technician assigned — pick one to assign.</i>"])
        pick_lbl = "👷 Pilih Teknisi"

    back_cb = "menu:home" if session.get("is_tech_only") else ("menu:assurance" if origin == "assur" else "menu:provisioning")
    markup = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(pick_lbl, callback_data="ops:addwo:pick")],
            [
                InlineKeyboardButton("🔍 Search another", callback_data=f"ops:addwo:{origin}"),
                InlineKeyboardButton("⬅️ Kembali", callback_data=back_cb),
            ],
        ]
    )
    return "\n".join(lines), markup


def _spawn_ops_search_task(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    status_msg: Any,
    query_text: str,
    *,
    tech_filter: str = "",
    origin: str = "prov",
    auto_tech_info: dict[str, str] | None = None,
    is_tech_only: bool = False,
    add_wo_mode: bool = False,
) -> None:
    """Cari WO/INC + daftar teknisi di ops.tacc.id di background agar /otpops tidak terblokir."""
    config: BotConfig = context.bot_data["config"]
    worker: OpsAssignWorker = context.bot_data.setdefault("ops_worker", OpsAssignWorker(config.schedules_file.parent))

    async def _notify_otp(msg_html: str) -> None:
        await context.bot.send_message(chat_id=chat_id, text=msg_html, parse_mode="HTML")

    async def _run() -> None:
        try:
            active_stos = load_sto_filter(config.schedules_file.parent)
            try:
                if add_wo_mode:
                    res = await worker.add_wo_lookup(query_text, _notify_otp, allowed_stos=AVAILABLE_STOS)
                else:
                    res = await worker.search_order(query_text, _notify_otp, allowed_stos=AVAILABLE_STOS)
            except Exception as first_exc:
                if query_text.upper().startswith(("AO", "SC")):
                    wfm_worker: WfmFlowWorker | None = context.bot_data.get("wfm_worker")
                    if wfm_worker is None:
                        raise first_exc
                    try:
                        await status_msg.edit_text(
                            f"🔄 Mengonversi <code>{html.escape(query_text)}</code> ke nomor WO via WFM FLOW...",
                            parse_mode="HTML",
                        )
                    except TelegramError:
                        pass
                    resolved_wo = await wfm_worker.resolve_wonum(query_text, _notify_otp)
                    res = await worker.search_order(resolved_wo, _notify_otp, allowed_stos=AVAILABLE_STOS)
                elif add_wo_mode and query_text.upper().startswith("INC"):
                    oss_worker: OssIncidentWorker = context.bot_data.setdefault(
                        "oss_worker", OssIncidentWorker(config.schedules_file.parent)
                    )

                    async def _oss_status(msg_html: str) -> None:
                        try:
                            await status_msg.edit_text(msg_html, parse_mode="HTML")
                        except TelegramError:
                            pass

                    await _oss_status(
                        f"🔄 <code>{html.escape(query_text)}</code> belum ditemukan di Lensa Ops.\n"
                        "Membuka OSS Incident (Take Ownership + Atribut Workorder <b>+</b>)..."
                    )
                    oss_res = await oss_worker.create_wo_for_incident(
                        query_text,
                        notify_otp_cb=_notify_otp,
                        status_cb=_oss_status,
                    )
                    res = None
                    last_lu_exc: Exception | None = None
                    for attempt in range(2):
                        await _oss_status(
                            f"✅ WO dibuat di OSS Incident. Mengecek ulang di Lensa Ops ({attempt + 1}/2)..."
                        )
                        await asyncio.sleep(4)
                        try:
                            res = await worker.add_wo_lookup(query_text, _notify_otp, allowed_stos=AVAILABLE_STOS)
                            break
                        except Exception as lu_exc:
                            last_lu_exc = lu_exc
                    if res is None:
                        back_cb = "menu:home" if is_tech_only else "menu:assurance"
                        await status_msg.edit_text(
                            f"✅ <b>Workorder berhasil diproses di OSS Incident</b> (<code>{html.escape(query_text)}</code>)\n"
                            f"• Info OSS: <code>{html.escape(str(oss_res.get('message') or 'OK'))}</code>\n"
                            f"• Status TACC: <code>{html.escape(str(last_lu_exc or 'Menunggu sinkronisasi'))}</code>\n\n"
                            "<i>Tunggu beberapa detik lalu klik tombol ➕ Add WO di bawah untuk cek ulang.</i>",
                            parse_mode="HTML",
                            reply_markup=InlineKeyboardMarkup(
                                [
                                    [
                                        InlineKeyboardButton("➕ Add WO", callback_data="ops:addwo:assur"),
                                        InlineKeyboardButton("⬅️ Kembali", callback_data=back_cb),
                                    ]
                                ]
                            ),
                        )
                        return
                else:
                    raise first_exc
            order_sto = str(res["sto"] or "").strip().upper()
            if is_tech_only and auto_tech_info:
                t_sto_lock = normalize_tech_sto(str(auto_tech_info.get("sto") or ""))
                if t_sto_lock and order_sto and t_sto_lock != order_sto:
                    await status_msg.edit_text(
                        f"⛔ <b>Order di luar STO Anda!</b>\n\n"
                        f"• Order <code>{html.escape(query_text)}</code> milik STO: <b>{html.escape(order_sto)}</b>\n"
                        f"• Akun Anda terdaftar di STO: <b>{html.escape(t_sto_lock)}</b>\n\n"
                        "Assign dibatalkan agar tidak salah STO.",
                        parse_mode="HTML",
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Menu Teknisi", callback_data="menu:home")]]),
                    )
                    return

            all_techs = res["technicians"]
            save_lensa_tech_cache(config.schedules_file.parent, all_techs)
            tech_sto_scope = (
                [normalize_tech_sto(str(auto_tech_info.get("sto") or ""))]
                if (is_tech_only and auto_tech_info and normalize_tech_sto(str(auto_tech_info.get("sto") or "")))
                else active_stos
            )
            filtered_techs = filter_technicians_by_sto(all_techs, tech_sto_scope)
            eff_filter = tech_filter
            tech_locked = False
            if is_tech_only and auto_tech_info:
                a_nik = str(auto_tech_info.get("nik") or "").strip()
                a_name = str(auto_tech_info.get("name") or "").strip()
                matched_self: list[dict[str, str]] = []
                if a_nik:
                    matched_self = [t for t in filtered_techs if a_nik in t["value"] or a_nik in t["label"]]
                if not matched_self and a_name:
                    name_low = a_name.lower()
                    matched_self = [t for t in filtered_techs if name_low in t["label"].lower()]
                if a_nik or a_name:
                    tech_locked = True
                    filtered_techs = matched_self
                    eff_filter = a_nik or a_name
            elif not eff_filter and auto_tech_info:
                a_nik = str(auto_tech_info.get("nik") or "").strip()
                a_name = str(auto_tech_info.get("name") or "").strip()
                if a_nik and any(a_nik in t["value"] or a_nik in t["label"] for t in filtered_techs):
                    eff_filter = a_nik
                elif a_name:
                    name_low = a_name.lower()
                    if any(name_low in t["label"].lower() for t in filtered_techs):
                        eff_filter = a_name
            sess = {
                "query": res["query"],
                "order": res["order"],
                "sto": res["sto"],
                "all_technicians": all_techs,
                "technicians": filtered_techs,
                "sto_filter": tech_sto_scope,
                "filter": eff_filter,
                "page": 0,
                "origin": origin,
                "is_tech_only": is_tech_only,
                "tech_locked": tech_locked,
                "add_wo_meta": res.get("add_wo_meta") or {},
            }
            context.bot_data.setdefault("ops_pending", {})[chat_id] = sess
            text, markup = _render_ops_addwo_view(sess) if add_wo_mode else _render_ops_picker_view(sess)
            await status_msg.edit_text(text, parse_mode="HTML", reply_markup=markup)
        except Exception as exc:
            err_html = (
                f"❌ <b>Gagal mencari order di Lensa Ops</b> (<code>{html.escape(query_text)}</code>):\n"
                f"<code>{html.escape(str(exc))}</code>"
            )
            back_cb = "menu:home" if is_tech_only else ("menu:assurance" if origin == "assur" else "menu:provisioning")
            retry_cb = f"ops:addwo:{origin}" if add_wo_mode else f"ops:assign:{origin}"
            err_rows = [
                [
                    InlineKeyboardButton("🔄 Coba Lagi", callback_data=retry_cb),
                    InlineKeyboardButton("➕ Add WO", callback_data=f"ops:addwo:{origin}"),
                ],
            ]
            if not is_tech_only and any(
                k in str(exc).lower() for k in ("login", "ops_pass", "password", "sso", "unauthorized", "401", "kredensial")
            ):
                err_rows.append(
                    [InlineKeyboardButton("🔑 Perbarui Password TACC / Lensa Ops", callback_data="cred:set:ops")]
                )
            err_rows.append([InlineKeyboardButton("⬅️ Kembali", callback_data=back_cb)])
            try:
                await status_msg.edit_text(
                    err_html,
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(err_rows),
                )
            except TelegramError:
                await context.bot.send_message(chat_id=chat_id, text=err_html, parse_mode="HTML")

    asyncio.create_task(_run())


def _spawn_ops_assign_task(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    status_msg: Any,
    order_data: dict[str, Any],
    query_text: str,
    sto: str,
    tech_nik: str,
    tech_label: str,
    *,
    origin: str = "prov",
    reason: str = "Lain-lain: WO tidak bisa di pickup",
) -> None:
    """Jalankan Assign / Reassign Lensa Ops (Lensa Core w_dispatch_list / fallback reassign-manual) di background."""
    config: BotConfig = context.bot_data["config"]
    worker: OpsAssignWorker = context.bot_data.setdefault("ops_worker", OpsAssignWorker(config.schedules_file.parent))

    async def _notify_otp(msg_html: str) -> None:
        await context.bot.send_message(chat_id=chat_id, text=msg_html, parse_mode="HTML")

    async def _run() -> None:
        is_tech_chat = _is_tech_chat(chat_id, config, context.bot_data)
        back_cb = "menu:home" if is_tech_chat else ("menu:assurance" if origin == "assur" else "menu:provisioning")
        back_lbl = "⬅️ Menu Teknisi" if is_tech_chat else ("⬅️ Kembali ke Assurance" if origin == "assur" else "⬅️ Kembali ke Provisioning")
        raw_reason = (reason or "").strip()
        clean_reason = (raw_reason if len(raw_reason) >= 15 else "Lain-lain: WO tidak bisa di pickup")[:500]
        try:
            res = await worker.assign_order(order_data, tech_nik, _notify_otp, reason=clean_reason)
            cust_val = str(
                order_data.get("Customer Name")
                or order_data.get("customer_name")
                or order_data.get("summary")
                or ""
            ).strip()
            is_assur = origin == "assur" or query_text.upper().startswith("INC") or "ASSURANCE]" in tech_label.upper()
            record_checklist_order(
                config.schedules_file.parent,
                config.tzinfo,
                "assurance" if is_assur else "provisioning",
                query_text,
                customer=cust_val[:60],
                tech=tech_label,
                area=f"STO {sto}" if sto else "",
            )
            resp_preview = str(res.get("response") or "Berhasil di-assign").strip()
            record_ops_assign_history(
                config.schedules_file.parent,
                config.tzinfo,
                order=query_text,
                tech=tech_label,
                nik=tech_nik,
                sto=sto,
                status="ok",
                source="Manual",
                detail=resp_preview,
                customer=cust_val,
            )
            if len(resp_preview) > 250:
                resp_preview = resp_preview[:247] + "..."
            msg_html = (
                "✅ <b>Assign / Reassign Lensa Ops Berhasil!</b>\n\n"
                f"📋 Order: <code>{html.escape(query_text)}</code>\n"
                f"🏢 STO: <code>{html.escape(sto or '-')}</code>\n"
                f"👷 Teknisi: <b>{html.escape(tech_label)}</b> (<code>{html.escape(tech_nik)}</code>)\n"
                f"📝 Alasan Reassign : <code>{html.escape(clean_reason)}</code>\n"
                f"📌 Respon: <code>{html.escape(resp_preview)}</code>"
            )
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("👷 Assign Order Lain", callback_data=f"ops:assign:{origin}")],
                    [
                        InlineKeyboardButton(back_lbl, callback_data=back_cb),
                        InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                    ],
                ]
            )
            try:
                await status_msg.edit_text(msg_html, parse_mode="HTML", reply_markup=markup)
            except TelegramError:
                await context.bot.send_message(chat_id=chat_id, text=msg_html, parse_mode="HTML", reply_markup=markup)
        except Exception as exc:
            record_ops_assign_history(
                config.schedules_file.parent,
                config.tzinfo,
                order=query_text,
                tech=tech_label,
                nik=tech_nik,
                sto=sto,
                status="fail",
                source="Manual",
                detail=str(exc)[:150],
            )
            err_html = (
                f"❌ <b>Gagal Assign</b> <code>{html.escape(query_text)}</code> ke <b>{html.escape(tech_label)}</b>:\n"
                f"<code>{html.escape(str(exc))}</code>"
            )
            err_kb_rows = []
            if not is_tech_only and any(
                k in str(exc).lower() for k in ("login", "ops_pass", "password", "sso", "unauthorized", "401", "kredensial")
            ):
                err_kb_rows.append(
                    [InlineKeyboardButton("🔑 Perbarui Password TACC / Lensa Ops", callback_data="cred:set:ops")]
                )
            err_kb_rows.append([InlineKeyboardButton(back_lbl, callback_data=back_cb)])
            try:
                await status_msg.edit_text(
                    err_html,
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(err_kb_rows),
                )
            except TelegramError:
                await context.bot.send_message(chat_id=chat_id, text=err_html, parse_mode="HTML")

    asyncio.create_task(_run())


async def ops_assign_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Mulai alur Assign WO Provisioning / INC Assurance via Lensa Ops (ops.tacc.id)."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    tech_info = get_tech_user(update, config) or {}
    is_prov_tech = (not is_admin(update, config, context.bot_data)) and (tech_info.get("division") == "PROVISIONING")
    if not is_admin(update, config, context.bot_data) and query.data.endswith(":prov") and not is_prov_tech:
        await deny_access(update)
        return ConversationHandler.END
    await query.answer()

    origin = "prov" if (is_prov_tech or (is_admin(update, config, context.bot_data) and not query.data.endswith(":assur"))) else "assur"
    is_addwo = query.data.startswith("ops:addwo:")
    context.user_data["ops_origin"] = origin
    context.user_data["ops_mode"] = "addwo" if is_addwo else "assign"
    if is_addwo:
        await query.edit_message_text(
            "<b>➕ Add WO — Lensa Ops</b>\n\n"
            "Enter WO or INC number (contoh: <code>INC55700046</code> atau <code>WO069272106</code>):",
            parse_mode="HTML",
            reply_markup=build_cancel_keyboard(),
        )
        return OPS_ASK_QUERY
    title = "👷 Assign WO / AO / SC (Lensa Ops)" if origin == "prov" else "👷 Assign INC Assurance (Lensa Ops)"
    example = "<code>WO069272106</code>, <code>AO...</code>, atau <code>SC...</code>" if origin == "prov" else "<code>INC55411910</code>"
    await query.edit_message_text(
        f"<b>{title}</b>\n\n"
        f"Ketik nomor order (contoh: {example}).\n"
        "<i>Tips: boleh langsung tambah nama/NIK teknisi di belakangnya, misal: <code>WO069272106 ARIFIN</code>.</i>",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return OPS_ASK_QUERY


async def ops_receive_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text or not update.effective_chat:
        return OPS_ASK_QUERY
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END

    parts = update.message.text.strip().split(None, 1)
    raw_q = parts[0].strip()
    q_up = raw_q.upper()
    query_text = raw_q if q_up.startswith(("AO", "SC")) else q_up
    tech_filter = parts[1].strip() if len(parts) > 1 else ""
    tech_only = not is_admin(update, config, context.bot_data)
    auto_tech = get_tech_user(update, config) or ({"name": getattr(update.effective_user, "full_name", "") or ""} if update.effective_user else None)
    tech_div = str((auto_tech or {}).get("division") or "").upper()
    if tech_only:
        if tech_div == "PROVISIONING":
            if not q_up.startswith(("WO", "AO", "SC")):
                await update.message.reply_html(
                    "⛔ Akses teknisi Provisioning dikunci untuk <b>Assign WO / AO / SC</b> (contoh: <code>WO069272106</code>, <code>AO...</code>, <code>SC...</code>).",
                    reply_markup=build_cancel_keyboard(),
                )
                return OPS_ASK_QUERY
        elif not q_up.startswith("INC"):
            await update.message.reply_html(
                "⛔ Akses teknisi dikunci hanya untuk <b>Assign INC Assurance</b> (contoh: <code>INC55411910</code>).",
                reply_markup=build_cancel_keyboard(),
            )
            return OPS_ASK_QUERY
    origin = ("prov" if tech_div == "PROVISIONING" else "assur") if tech_only else str(context.user_data.pop("ops_origin", "assur" if q_up.startswith("INC") else "prov"))
    add_wo_mode = str(context.user_data.pop("ops_mode", "assign")) == "addwo"

    status_msg = await update.message.reply_html(
        f"⏳ <b>{'Add WO' if add_wo_mode else 'Mencari order'}</b> <code>{html.escape(query_text)}</code> di Lensa Ops (ops.tacc.id)..."
    )
    _spawn_ops_search_task(
        context,
        update.effective_chat.id,
        status_msg,
        query_text,
        tech_filter=tech_filter,
        origin=origin,
        auto_tech_info=auto_tech,
        is_tech_only=tech_only,
        add_wo_mode=add_wo_mode,
    )
    return ConversationHandler.END


async def ops_filter_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    if update.effective_chat:
        sess_chk = context.bot_data.get("ops_pending", {}).get(update.effective_chat.id) or {}
        if sess_chk.get("tech_locked"):
            await query.answer("Filter terkunci ke profil teknisi Anda.", show_alert=True)
            return ConversationHandler.END
    await query.answer()
    await query.edit_message_text(
        "<b>🔍 Cari Teknisi (Lensa Ops)</b>\n\n"
        "Ketik sebagian <b>Nama</b> atau <b>NIK</b> teknisi untuk memfilter daftar:",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return OPS_FILTER_TECH


async def ops_receive_filter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text or not update.effective_chat:
        return OPS_FILTER_TECH
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END

    sess = context.bot_data.get("ops_pending", {}).get(update.effective_chat.id)
    if not sess:
        await update.message.reply_html(
            "Sesi Assign Lensa Ops sudah berakhir. Mulai lagi dengan /assign.",
            reply_markup=build_back_menu_keyboard(),
        )
        return ConversationHandler.END

    sess["filter"] = update.message.text.strip()
    sess["page"] = 0
    text, markup = _render_ops_picker_view(sess)
    await update.message.reply_html(text, reply_markup=markup)
    return ConversationHandler.END


async def ops_reason_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    await query.answer()
    chat = update.effective_chat
    sess = context.bot_data.get("ops_pending", {}).get(chat.id) if chat else None
    chosen = sess.get("chosen") if sess else None
    if not sess or not chosen:
        await query.edit_message_text(
            "Sesi Assign Lensa Ops sudah berakhir. Mulai lagi dengan /assign.",
            reply_markup=build_back_menu_keyboard(),
        )
        return ConversationHandler.END
    await query.edit_message_text(
        "✍️ <b>Alasan Reassign (Lensa Ops)</b>\n\n"
        f"📋 Order: <code>{html.escape(str(sess.get('query') or ''))}</code>\n"
        f"👷 Teknisi: <b>{html.escape(chosen['label'])}</b>\n\n"
        "Silakan ketik <b>Alasan Reassign</b> (kategori <b>Lain-lain</b>, minimal <b>15 karakter</b>, maks. 489 karakter, contoh: <code>WO tidak bisa di pickup</code>):",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return OPS_ASK_REASON


async def ops_receive_reason(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text or not update.effective_chat:
        return OPS_ASK_REASON
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END

    sess = context.bot_data.get("ops_pending", {}).get(update.effective_chat.id)
    chosen = sess.get("chosen") if sess else None
    if not sess or not chosen:
        await update.message.reply_html(
            "Sesi Assign Lensa Ops sudah berakhir. Mulai lagi dengan /assign.",
            reply_markup=build_back_menu_keyboard(),
        )
        return ConversationHandler.END

    raw_input = update.message.text.strip()[:489]
    if len(raw_input) < 15:
        await update.message.reply_text(
            f"Alasan reassign minimal 15 karakter (saat ini {len(raw_input)} karakter). "
            "Contoh: WO tidak bisa di pickup"
        )
        return OPS_ASK_REASON
    reason_text = raw_input if raw_input.lower().startswith("lain-lain:") else f"Lain-lain: {raw_input}"
    reason_text = reason_text[:500]

    status_msg = await update.message.reply_html(
        f"⏳ <b>Menugaskan</b> <code>{html.escape(str(sess.get('query') or ''))}</code> "
        f"ke <b>{html.escape(chosen['label'])}</b>\n"
        f"📝 Alasan Reassign : <code>{html.escape(reason_text)}</code>..."
    )
    _spawn_ops_assign_task(
        context,
        update.effective_chat.id,
        status_msg,
        sess["order"],
        str(sess.get("query") or ""),
        str(sess.get("sto") or ""),
        chosen["value"],
        chosen["label"],
        origin=str(sess.get("origin") or "prov"),
        reason=reason_text,
    )
    return ConversationHandler.END


async def cmd_assign(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Perintah cepat: /assign [WO / INC] [opsional: filter nama/NIK teknisi]."""
    if not update.message or not update.effective_chat:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    args = context.args or []
    tech_only = not is_admin(update, config, context.bot_data)
    auto_tech = get_tech_user(update, config) or ({"name": getattr(update.effective_user, "full_name", "") or ""} if update.effective_user else None)
    tech_div = str((auto_tech or {}).get("division") or "").upper()
    if not args:
        context.user_data.pop("ops_origin", None)
        if tech_only and tech_div == "PROVISIONING":
            prompt_txt = "<b>👷 Assign WO / AO / SC (Lensa Ops)</b>\n\nSilakan ketik nomor <b>WO</b>, <b>AO</b>, atau <b>SC</b> (contoh: <code>WO069272106</code>, <code>AO...</code>, <code>SC...</code>):"
        elif tech_only:
            prompt_txt = "<b>👷 Assign INC Assurance (Lensa Ops)</b>\n\nSilakan ketik nomor <b>INC</b> (contoh: <code>INC55411910</code>):"
        else:
            prompt_txt = (
                "<b>👷 Assign WO Provisioning / INC Assurance (Lensa Ops)</b>\n\n"
                "Silakan langsung ketik nomor <b>WO</b> atau <b>INC</b> (contoh: <code>WO069272106</code> atau <code>INC55411910</code>):"
            )
        await update.message.reply_html(prompt_txt, reply_markup=build_cancel_keyboard())
        return OPS_ASK_QUERY

    raw_q = args[0].strip()
    q_up = raw_q.upper()
    query_text = raw_q if q_up.startswith(("AO", "SC")) else q_up
    if tech_only:
        if tech_div == "PROVISIONING" and not q_up.startswith(("WO", "AO", "SC")):
            await update.message.reply_html("⛔ Akses teknisi Provisioning dikunci untuk <b>Assign WO / AO / SC</b> (contoh: <code>/assign WO069272106</code>).")
            return ConversationHandler.END
        if tech_div != "PROVISIONING" and not q_up.startswith("INC"):
            await update.message.reply_html("⛔ Akses teknisi dikunci hanya untuk <b>Assign INC Assurance</b> (contoh: <code>/assign INC55411910</code>).")
            return ConversationHandler.END
    tech_filter = " ".join(args[1:]).strip()
    origin = ("prov" if tech_div == "PROVISIONING" else "assur") if tech_only else ("assur" if q_up.startswith("INC") else "prov")
    status_msg = await update.message.reply_html(
        f"⏳ <b>Mencari order</b> <code>{html.escape(query_text)}</code> di Lensa Ops (ops.tacc.id)..."
    )
    _spawn_ops_search_task(
        context,
        update.effective_chat.id,
        status_msg,
        query_text,
        tech_filter=tech_filter,
        origin=origin,
        auto_tech_info=auto_tech,
        is_tech_only=tech_only,
    )
    return ConversationHandler.END


def _spawn_ops_status_task(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    status_msg: Any,
    query_text: str,
    *,
    origin: str = "prov",
    is_tech_only: bool = False,
) -> None:
    """Cek status tiket INC / WO / AO / SC di Lensa Ops (read-only) di background."""
    config: BotConfig = context.bot_data["config"]
    worker: OpsAssignWorker = context.bot_data.setdefault("ops_worker", OpsAssignWorker(config.schedules_file.parent))

    async def _notify_otp(msg_html: str) -> None:
        await context.bot.send_message(chat_id=chat_id, text=msg_html, parse_mode="HTML")

    async def _run() -> None:
        back_cb = "menu:home" if is_tech_only else ("menu:assurance" if origin == "assur" else "menu:provisioning")
        back_lbl = "⬅️ Menu Teknisi" if is_tech_only else ("⬅️ Kembali ke Assurance" if origin == "assur" else "⬅️ Kembali ke Provisioning")
        try:
            try:
                res = await worker.search_order(query_text, _notify_otp, allowed_stos=AVAILABLE_STOS)
            except Exception as first_exc:
                if query_text.upper().startswith(("AO", "SC")):
                    wfm_worker: WfmFlowWorker | None = context.bot_data.get("wfm_worker")
                    if wfm_worker is None:
                        raise first_exc
                    try:
                        await status_msg.edit_text(
                            f"🔄 Mengonversi <code>{html.escape(query_text)}</code> ke nomor WO via WFM FLOW...",
                            parse_mode="HTML",
                        )
                    except TelegramError:
                        pass
                    resolved_wo = await wfm_worker.resolve_wonum(query_text, _notify_otp)
                    res = await worker.search_order(resolved_wo, _notify_otp, allowed_stos=AVAILABLE_STOS)
                else:
                    raise first_exc

            resolved_q = str(res.get("query") or query_text)
            context.bot_data.setdefault("ops_status_last", {})[chat_id] = {
                "query": resolved_q,
                "origin": origin,
                "is_tech_only": is_tech_only,
            }
            summary_html = format_ops_order_summary_html(resolved_q, res["order"], res["sto"])
            nav_rows: list[list[InlineKeyboardButton]] = [
                [
                    InlineKeyboardButton("🔄 Refresh Status", callback_data="ops:statusref"),
                    InlineKeyboardButton("🔍 Cek Lainnya", callback_data=f"ops:status:{origin}"),
                ],
                [InlineKeyboardButton(back_lbl, callback_data=back_cb)]
                if is_tech_only
                else [
                    InlineKeyboardButton(back_lbl, callback_data=back_cb),
                    InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home"),
                ],
            ]
            await status_msg.edit_text(summary_html, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(nav_rows))
        except Exception as exc:
            err_html = (
                f"❌ <b>Gagal cek status</b> (<code>{html.escape(query_text)}</code>):\n"
                f"<code>{html.escape(str(exc))}</code>"
            )
            st_err_rows = [
                [
                    InlineKeyboardButton("🔄 Coba Lagi", callback_data=f"ops:status:{origin}"),
                    InlineKeyboardButton(back_lbl, callback_data=back_cb),
                ]
            ]
            if not is_tech_only and any(
                k in str(exc).lower() for k in ("login", "ops_pass", "password", "sso", "unauthorized", "401", "kredensial")
            ):
                st_err_rows.insert(
                    0, [InlineKeyboardButton("🔑 Perbarui Password TACC / Lensa Ops", callback_data="cred:set:ops")]
                )
            try:
                await status_msg.edit_text(
                    err_html,
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(st_err_rows),
                )
            except TelegramError:
                await context.bot.send_message(chat_id=chat_id, text=err_html, parse_mode="HTML")

    asyncio.create_task(_run())


async def ops_status_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Mulai alur Cek Status Tiket INC / WO / AO / SC (read-only)."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    tech_info = get_tech_user(update, config) or {}
    tech_only = not is_admin(update, config, context.bot_data)
    is_prov_tech = tech_only and (tech_info.get("division") == "PROVISIONING")
    if tech_only and query.data.endswith(":prov") and not is_prov_tech:
        await deny_access(update)
        return ConversationHandler.END
    await query.answer()

    origin = ("prov" if is_prov_tech else "assur") if tech_only else ("assur" if query.data.endswith(":assur") else "prov")
    context.user_data["ops_status_origin"] = origin
    if origin == "prov":
        prompt_txt = (
            "<b>🔍 Cek Status Order Provisioning</b>\n\n"
            "Ketik nomor <b>WO</b>, <b>AO</b>, atau <b>SC</b> "
            "(contoh: <code>WO069272106</code>, <code>AO...</code>, <code>SC...</code>):"
        )
    else:
        prompt_txt = (
            "<b>🔍 Cek Status Tiket Assurance</b>\n\n"
            "Ketik nomor <b>INC</b> (contoh: <code>INC55411910</code>):"
        )
    await query.edit_message_text(prompt_txt, parse_mode="HTML", reply_markup=build_cancel_keyboard())
    return OPS_STATUS_QUERY


async def ops_status_receive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text or not update.effective_chat:
        return OPS_STATUS_QUERY
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END

    raw_q = update.message.text.strip().split()[0]
    q_up = raw_q.upper()
    query_text = raw_q if q_up.startswith(("AO", "SC")) else q_up
    tech_only = not is_admin(update, config, context.bot_data)
    tech_info = get_tech_user(update, config) or {}
    tech_div = str(tech_info.get("division") or "").upper()
    if tech_only:
        if tech_div == "PROVISIONING" and not q_up.startswith(("WO", "AO", "SC")):
            await update.message.reply_html(
                "⛔ Cek status Provisioning hanya untuk nomor <b>WO / AO / SC</b>.",
                reply_markup=build_cancel_keyboard(),
            )
            return OPS_STATUS_QUERY
        if tech_div != "PROVISIONING" and not q_up.startswith("INC"):
            await update.message.reply_html(
                "⛔ Cek status hanya untuk tiket <b>INC</b> (contoh: <code>INC55411910</code>).",
                reply_markup=build_cancel_keyboard(),
            )
            return OPS_STATUS_QUERY
    origin = ("prov" if tech_div == "PROVISIONING" else "assur") if tech_only else str(
        context.user_data.pop("ops_status_origin", "assur" if q_up.startswith("INC") else "prov")
    )
    status_msg = await update.message.reply_html(
        f"⏳ <b>Mengecek status</b> <code>{html.escape(query_text)}</code> di Lensa Ops..."
    )
    _spawn_ops_status_task(
        context,
        update.effective_chat.id,
        status_msg,
        query_text,
        origin=origin,
        is_tech_only=tech_only,
    )
    return ConversationHandler.END


async def cmd_cek(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Perintah cepat: /cek [INC / WO / AO / SC] untuk melihat status order di Lensa Ops."""
    if not update.message or not update.effective_chat:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update, state_dir=config.schedules_file.parent)
        return ConversationHandler.END
    args = context.args or []
    tech_only = not is_admin(update, config, context.bot_data)
    tech_info = get_tech_user(update, config) or {}
    tech_div = str(tech_info.get("division") or "").upper()
    if not args:
        context.user_data.pop("ops_status_origin", None)
        if tech_only and tech_div == "PROVISIONING":
            txt = "<b>🔍 Cek Status Order Provisioning</b>\n\nKetik nomor <b>WO</b>, <b>AO</b>, atau <b>SC</b>:"
        elif tech_only:
            txt = "<b>🔍 Cek Status Tiket Assurance</b>\n\nKetik nomor <b>INC</b> (contoh: <code>INC55411910</code>):"
        else:
            txt = "<b>🔍 Cek Status Tiket / Order</b>\n\nKetik nomor <b>INC</b>, <b>WO</b>, <b>AO</b>, atau <b>SC</b>:"
        await update.message.reply_html(txt, reply_markup=build_cancel_keyboard())
        return OPS_STATUS_QUERY

    raw_q = args[0].strip()
    q_up = raw_q.upper()
    query_text = raw_q if q_up.startswith(("AO", "SC")) else q_up
    if tech_only:
        if tech_div == "PROVISIONING" and not q_up.startswith(("WO", "AO", "SC")):
            await update.message.reply_html("⛔ Cek status Provisioning hanya untuk nomor <b>WO / AO / SC</b>.")
            return ConversationHandler.END
        if tech_div != "PROVISIONING" and not q_up.startswith("INC"):
            await update.message.reply_html("⛔ Cek status hanya untuk tiket <b>INC</b> (contoh: <code>/cek INC55411910</code>).")
            return ConversationHandler.END
    origin = ("prov" if tech_div == "PROVISIONING" else "assur") if tech_only else ("assur" if q_up.startswith("INC") else "prov")
    status_msg = await update.message.reply_html(
        f"⏳ <b>Mengecek status</b> <code>{html.escape(query_text)}</code> di Lensa Ops..."
    )
    _spawn_ops_status_task(
        context,
        update.effective_chat.id,
        status_msg,
        query_text,
        origin=origin,
        is_tech_only=tech_only,
    )
    return ConversationHandler.END


async def tech_add_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    await query.answer()
    await query.edit_message_text(
        "<b>➕ Tambah Teknisi (Database per STO &amp; Divisi)</b>\n\n"
        "Ketik data teknisi dengan format:\n"
        "<code>USER_ID | NAMA | NIK | STO | DIVISI</code>\n"
        "Contoh: <code>5123456789 | RA'AFIANSYAH | 16995123 | NNK | ASSURANCE</code>\n\n"
        "• STO valid: <code>NNK</code>, <code>SNY</code>, <code>MLN</code>, <code>TPE</code>\n"
        "• Divisi valid: <code>ASSURANCE</code>, <code>MAINTENANCE</code>, <code>PROVISIONING</code>",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return TECH_ADD_INPUT


async def tech_add_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return TECH_ADD_INPUT
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    segs = [s.strip() for s in update.message.text.strip().split("|")]
    uid_raw = segs[0] if segs else ""
    if not uid_raw.lstrip("-").isdigit():
        await update.message.reply_html(
            "User ID harus angka.\nContoh: <code>5123456789 | RA'AFIANSYAH | 16995123 | NNK | ASSURANCE</code>"
        )
        return TECH_ADD_INPUT
    t_name = segs[1] if len(segs) > 1 else ""
    t_nik = segs[2] if len(segs) > 2 else ""
    t_sto = normalize_tech_sto(segs[3]) if len(segs) > 3 and segs[3] else ""
    t_div = normalize_tech_division(segs[4]) if len(segs) > 4 and segs[4] else ""
    if len(segs) > 3 and segs[3] and not t_sto:
        await update.message.reply_html("STO tidak valid. Gunakan: <code>NNK</code>, <code>SNY</code>, <code>MLN</code>, atau <code>TPE</code>.")
        return TECH_ADD_INPUT
    if len(segs) > 4 and segs[4] and not t_div:
        await update.message.reply_html("Divisi tidak valid. Gunakan: <code>ASSURANCE</code>, <code>MAINTENANCE</code>, atau <code>PROVISIONING</code>.")
        return TECH_ADD_INPUT
    techs = load_tech_users(config.schedules_file.parent)
    techs[uid_raw] = {
        "name": t_name,
        "nik": t_nik,
        "sto": t_sto,
        "division": t_div,
        "username": "",
        "approved_at": datetime.now(config.tzinfo).isoformat(timespec="seconds"),
    }
    save_tech_users(config.schedules_file.parent, techs)
    txt, markup = format_techs_menu(config.schedules_file.parent)
    await update.message.reply_html(f"✅ Teknisi ditambahkan.\n\n{txt}", reply_markup=markup)
    return ConversationHandler.END


def _build_tech_reg_sto_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🏢 NNK", callback_data="techreg:sto:NNK"),
                InlineKeyboardButton("🏢 SNY", callback_data="techreg:sto:SNY"),
            ],
            [
                InlineKeyboardButton("🏢 MLN", callback_data="techreg:sto:MLN"),
                InlineKeyboardButton("🏢 TPE", callback_data="techreg:sto:TPE"),
            ],
            [InlineKeyboardButton("❌ Batal", callback_data="wiz:cancel")],
        ]
    )


def _build_tech_reg_div_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🛠️ ASSURANCE", callback_data="techreg:div:ASSURANCE"),
                InlineKeyboardButton("🔧 MAINTENANCE", callback_data="techreg:div:MAINTENANCE"),
            ],
            [InlineKeyboardButton("📡 PROVISIONING", callback_data="techreg:div:PROVISIONING")],
            [InlineKeyboardButton("❌ Batal", callback_data="wiz:cancel")],
        ]
    )


async def tech_reg_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Alur verifikasi mandiri per-item (1/4 Nama -> 2/4 NIK -> 3/4 STO -> 4/4 Divisi)."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return ConversationHandler.END
    await query.answer()
    if context.user_data is not None:
        context.user_data["tech_reg"] = {}
    await query.edit_message_text(
        "<b>📝 Verifikasi Teknisi (Langkah 1/4 — Nama)</b>\n\n"
        f"User ID Anda: <code>{user.id}</code>\n\n"
        "Ketik <b>Nama Lengkap</b> Anda:\n"
        "<i>(Jika ada typo/salah ketik, bot otomatis mencocokkan dengan database Lensa Ops.)</i>",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return TECH_REG_NAME


async def tech_reg_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return TECH_REG_NAME
    raw_name = update.message.text.strip()
    if len(raw_name) < 2:
        await update.message.reply_html("❌ Nama terlalu pendek. Ketik Nama Lengkap Anda:", reply_markup=build_cancel_keyboard())
        return TECH_REG_NAME

    config: BotConfig = context.bot_data["config"]
    state_dir = config.schedules_file.parent
    matches = match_lensa_technician(raw_name, state_dir, context.bot_data)
    reg = context.user_data.setdefault("tech_reg", {}) if context.user_data is not None else {}
    reg["raw_name"] = raw_name.upper()
    reg["candidates"] = matches

    if matches:
        buttons: list[list[InlineKeyboardButton]] = []
        for idx, m in enumerate(matches):
            extra = f" | {m['sto']}/{m['division']}" if (m.get("sto") or m.get("division")) else ""
            nik_s = m.get("nik") or "-"
            btn_lbl = f"✅ {m['name']} ({nik_s}{extra})"
            if len(btn_lbl) > 56:
                btn_lbl = btn_lbl[:53] + "..."
            buttons.append([InlineKeyboardButton(btn_lbl, callback_data=f"techreg:pick:{idx}")])
        buttons.append([InlineKeyboardButton(f"✍️ Tetap pakai \"{raw_name[:20]}\"", callback_data="techreg:pick:manual")])
        buttons.append([InlineKeyboardButton("❌ Batal", callback_data="wiz:cancel")])
        await update.message.reply_html(
            "<b>🔍 Ditemukan nama yang cocok di database Lensa Ops:</b>\n"
            "Pilih nama Anda agar otomatis sesuai dengan data Lensa Ops (NIK ikut terisi):",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return TECH_REG_NAME

    reg["name"] = raw_name.upper()
    await update.message.reply_html(
        "<b>📝 Verifikasi Teknisi (Langkah 2/4 — NIK)</b>\n\n"
        f"• Nama: <b>{html.escape(reg['name'])}</b>\n\n"
        "Ketik <b>NIK</b> Anda (tanpa spasi):",
        reply_markup=build_cancel_keyboard(),
    )
    return TECH_REG_NIK


async def tech_reg_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return TECH_REG_NAME
    await query.answer()
    choice = (query.data or "").split(":", 2)[2]
    reg = context.user_data.setdefault("tech_reg", {}) if context.user_data is not None else {}
    if choice == "manual":
        reg["name"] = reg.get("raw_name") or ""
        await query.edit_message_text(
            "<b>📝 Verifikasi Teknisi (Langkah 2/4 — NIK)</b>\n\n"
            f"• Nama: <b>{html.escape(reg['name'])}</b>\n\n"
            "Ketik <b>NIK</b> Anda (tanpa spasi):",
            parse_mode="HTML",
            reply_markup=build_cancel_keyboard(),
        )
        return TECH_REG_NIK

    try:
        idx = int(choice)
    except ValueError:
        return TECH_REG_NAME
    candidates: list[dict[str, str]] = reg.get("candidates") or []
    if not (0 <= idx < len(candidates)):
        return TECH_REG_NAME
    picked = candidates[idx]
    reg["name"] = picked["name"]
    if picked.get("nik"):
        reg["nik"] = picked["nik"]
        await query.edit_message_text(
            "<b>📝 Verifikasi Teknisi (Langkah 3/4 — Pilih STO)</b>\n\n"
            f"• Nama (Lensa): <b>{html.escape(reg['name'])}</b>\n"
            f"• NIK: <code>{html.escape(reg['nik'])}</code>\n\n"
            "Pilih <b>STO</b> tempat Anda bekerja:",
            parse_mode="HTML",
            reply_markup=_build_tech_reg_sto_keyboard(),
        )
        return TECH_REG_STO

    await query.edit_message_text(
        "<b>📝 Verifikasi Teknisi (Langkah 2/4 — NIK)</b>\n\n"
        f"• Nama (Lensa): <b>{html.escape(reg['name'])}</b>\n\n"
        "Ketik <b>NIK</b> Anda (tanpa spasi):",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return TECH_REG_NIK


async def tech_reg_nik(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return TECH_REG_NIK
    t_nik = update.message.text.strip()
    if not t_nik or " " in t_nik:
        await update.message.reply_html("❌ NIK tidak boleh kosong atau mengandung spasi. Ketik ulang NIK Anda:", reply_markup=build_cancel_keyboard())
        return TECH_REG_NIK

    config: BotConfig = context.bot_data["config"]
    reg = context.user_data.setdefault("tech_reg", {}) if context.user_data is not None else {}
    reg["nik"] = t_nik
    nik_matches = match_lensa_technician("", config.schedules_file.parent, context.bot_data, nik_hint=t_nik, limit=1)
    auto_note = ""
    if nik_matches:
        reg["name"] = nik_matches[0]["name"]
        auto_note = " <i>(disesuaikan dari database Lensa)</i>"

    await update.message.reply_html(
        "<b>📝 Verifikasi Teknisi (Langkah 3/4 — Pilih STO)</b>\n\n"
        f"• Nama: <b>{html.escape(reg.get('name') or '-')}</b>{auto_note}\n"
        f"• NIK: <code>{html.escape(t_nik)}</code>\n\n"
        "Pilih <b>STO</b> tempat Anda bekerja:",
        reply_markup=_build_tech_reg_sto_keyboard(),
    )
    return TECH_REG_STO


async def tech_reg_sto(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return TECH_REG_STO
    sto_val = normalize_tech_sto((query.data or "").split(":", 2)[2])
    if not sto_val:
        await query.answer("STO tidak valid.", show_alert=True)
        return TECH_REG_STO
    await query.answer()
    reg = context.user_data.setdefault("tech_reg", {}) if context.user_data is not None else {}
    reg["sto"] = sto_val
    await query.edit_message_text(
        "<b>📝 Verifikasi Teknisi (Langkah 4/4 — Pilih Divisi)</b>\n\n"
        f"• Nama: <b>{html.escape(reg.get('name') or '-')}</b>\n"
        f"• NIK: <code>{html.escape(reg.get('nik') or '-')}</code>\n"
        f"• STO: <b>{html.escape(sto_val)}</b>\n\n"
        "Pilih <b>Divisi</b> Anda:",
        parse_mode="HTML",
        reply_markup=_build_tech_reg_div_keyboard(),
    )
    return TECH_REG_DIV


async def tech_reg_div(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return ConversationHandler.END
    div_val = normalize_tech_division((query.data or "").split(":", 2)[2])
    if not div_val:
        await query.answer("Divisi tidak valid.", show_alert=True)
        return TECH_REG_DIV
    await query.answer()

    config: BotConfig = context.bot_data["config"]
    reg = (context.user_data or {}).pop("tech_reg", {}) if context.user_data is not None else {}
    t_name = str(reg.get("name") or user.full_name or "-").strip()
    t_nik = str(reg.get("nik") or "-").strip()
    t_sto = str(reg.get("sto") or "-").strip()

    state_dir = config.schedules_file.parent
    pending = load_tech_pending(state_dir)
    uname = f"@{user.username}" if user.username else user.full_name
    uid_str = str(user.id)
    pending[uid_str] = {
        "name": t_name,
        "nik": t_nik,
        "sto": t_sto,
        "division": div_val,
        "username": uname,
        "requested_at": datetime.now(config.tzinfo).isoformat(timespec="seconds"),
    }
    save_tech_pending(state_dir, pending)

    await query.edit_message_text(
        "✅ <b>Pengajuan verifikasi terkirim ke Admin!</b>\n\n"
        f"• Nama: <b>{html.escape(t_name)}</b>\n"
        f"• NIK: <code>{html.escape(t_nik)}</code>\n"
        f"• STO: <b>{html.escape(t_sto)}</b>\n"
        f"• Divisi: <b>{html.escape(div_val)}</b>\n\n"
        "Mohon tunggu persetujuan Admin. Anda akan mendapat notifikasi otomatis setelah disetujui.",
        parse_mode="HTML",
    )

    admin_ids = set(config.admin_ids) | set(context.bot_data.get("extra_admins", set()))
    notify_html = (
        "🔔 <b>Pengajuan Verifikasi Teknisi Baru</b>\n\n"
        f"• User ID: <code>{uid_str}</code> ({html.escape(uname)})\n"
        f"• Nama: <b>{html.escape(t_name)}</b>\n"
        f"• NIK: <code>{html.escape(t_nik)}</code>\n"
        f"• STO: <b>{html.escape(t_sto)}</b>\n"
        f"• Divisi: <b>{html.escape(div_val)}</b>"
    )
    notify_kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Setujui", callback_data=f"tech:approve:{uid_str}"),
                InlineKeyboardButton("❌ Tolak", callback_data=f"tech:reject:{uid_str}"),
            ]
        ]
    )
    for aid in sorted(admin_ids):
        try:
            await context.bot.send_message(chat_id=aid, text=notify_html, parse_mode="HTML", reply_markup=notify_kb)
        except Exception as exc:
            logger.warning("Gagal kirim notif verifikasi ke admin %s: %s", aid, exc)
    return ConversationHandler.END


async def tech_otp_link_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Mulai alur hubungkan akun Telegram teknisi (opt-in) untuk Auto-Forward OTP @d_n_s_bot."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    await query.answer()
    await query.edit_message_text(
        "<b>🔗 Hubungkan Auto-OTP (Langkah 1/2 — Nomor HP)</b>\n\n"
        "Fitur ini akan mem-forward OTP yang masuk dari <b>@d_n_s_bot</b> (tidak membaca chat pribadi lain).\n"
        "Anda dapat memutus koneksi kapan saja lewat tombol <b>Putuskan Auto-OTP</b>.\n\n"
        "Kirim <b>Nomor HP Telegram</b> Anda (contoh: <code>+628123456789</code> atau <code>08123456789</code>):",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return OTP_LINK_PHONE


def _render_otp_keypad(buf: str, *, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    digits = list(buf[:5])
    slots = " ".join(digits[i] if i < len(digits) else "⬜" for i in range(5))
    note_line = f"\n\n{note}" if note else ""
    text = (
        "<b>📩 Hubungkan Auto-OTP (Langkah 2/2 — Kode Login)</b>\n\n"
        "Telegram telah mengirim <b>kode login 5 digit</b> ke chat resmi <i>Telegram</i> Anda.\n"
        "Masukkan kode lewat <b>tombol angka di bawah</b> (jangan diketik di chat agar kode tidak hangus oleh Telegram):\n\n"
        f"🔢 Kode: <code>{slots}</code>{note_line}"
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("1", callback_data="otpkp:1"),
                InlineKeyboardButton("2", callback_data="otpkp:2"),
                InlineKeyboardButton("3", callback_data="otpkp:3"),
            ],
            [
                InlineKeyboardButton("4", callback_data="otpkp:4"),
                InlineKeyboardButton("5", callback_data="otpkp:5"),
                InlineKeyboardButton("6", callback_data="otpkp:6"),
            ],
            [
                InlineKeyboardButton("7", callback_data="otpkp:7"),
                InlineKeyboardButton("8", callback_data="otpkp:8"),
                InlineKeyboardButton("9", callback_data="otpkp:9"),
            ],
            [
                InlineKeyboardButton("⌫ Hapus", callback_data="otpkp:del"),
                InlineKeyboardButton("0", callback_data="otpkp:0"),
                InlineKeyboardButton("✅ Kirim", callback_data="otpkp:ok"),
            ],
            [
                InlineKeyboardButton("🔄 Kirim Ulang Kode", callback_data="otpkp:resend"),
                InlineKeyboardButton("❌ Batal", callback_data="wiz:cancel"),
            ],
        ]
    )
    return text, kb


async def tech_otp_receive_phone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text or not update.effective_user:
        return OTP_LINK_PHONE
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    mgr: TechOtpLoginManager | None = context.bot_data.get("otp_login_mgr")
    if mgr is None:
        mgr = TechOtpLoginManager(config.schedules_file.parent, config.tzinfo, context.bot_data.get("otp_forwarder"))
        context.bot_data["otp_login_mgr"] = mgr
    try:
        await mgr.start_phone_login(str(update.effective_user.id), update.message.text.strip())
    except Exception as exc:
        await update.message.reply_html(
            f"❌ <b>Gagal kirim kode login:</b> <code>{html.escape(str(exc))}</code>\n"
            "Coba ketik ulang nomor HP Telegram Anda:",
            reply_markup=build_cancel_keyboard(),
        )
        return OTP_LINK_PHONE

    if context.user_data is not None:
        context.user_data["otp_code_buf"] = ""
    txt, kb = _render_otp_keypad("")
    await update.message.reply_html(txt, reply_markup=kb)
    return OTP_LINK_CODE


async def tech_otp_keypad_press(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not query.data:
        return OTP_LINK_CODE
    action = query.data.split(":", 1)[1]
    buf = str((context.user_data or {}).get("otp_code_buf") or "")
    config: BotConfig = context.bot_data["config"]
    mgr: TechOtpLoginManager | None = context.bot_data.get("otp_login_mgr")

    if action.isdigit():
        await query.answer()
        if len(buf) < 5:
            buf += action
            if context.user_data is not None:
                context.user_data["otp_code_buf"] = buf
            txt, kb = _render_otp_keypad(buf)
            try:
                await query.edit_message_text(txt, parse_mode="HTML", reply_markup=kb)
            except BadRequest:
                pass
        return OTP_LINK_CODE

    if action == "del":
        await query.answer()
        buf = buf[:-1]
        if context.user_data is not None:
            context.user_data["otp_code_buf"] = buf
        txt, kb = _render_otp_keypad(buf)
        try:
            await query.edit_message_text(txt, parse_mode="HTML", reply_markup=kb)
        except BadRequest:
            pass
        return OTP_LINK_CODE

    if action == "resend":
        await query.answer("Mengirim ulang kode...")
        if mgr is None:
            await query.edit_message_text("Sesi login kedaluwarsa. Klik 'Hubungkan Auto-OTP' lagi.")
            return ConversationHandler.END
        try:
            await mgr.resend_code(str(user.id))
            if context.user_data is not None:
                context.user_data["otp_code_buf"] = ""
            txt, kb = _render_otp_keypad("", note="✅ <i>Kode baru sudah dikirim ulang oleh Telegram.</i>")
            await query.edit_message_text(txt, parse_mode="HTML", reply_markup=kb)
        except Exception as exc:
            txt, kb = _render_otp_keypad(buf, note=f"❌ <code>{html.escape(str(exc))}</code>")
            await query.edit_message_text(txt, parse_mode="HTML", reply_markup=kb)
        return OTP_LINK_CODE

    if action == "ok":
        if len(buf) < 5:
            await query.answer("Masukkan 5 digit kode terlebih dahulu.", show_alert=True)
            return OTP_LINK_CODE
        await query.answer("Memverifikasi kode...")
        if mgr is None:
            await query.edit_message_text("Sesi login kedaluwarsa. Klik 'Hubungkan Auto-OTP' lagi.")
            return ConversationHandler.END
        try:
            res = await mgr.submit_code(str(user.id), buf)
        except Exception as exc:
            if context.user_data is not None:
                context.user_data["otp_code_buf"] = ""
            txt, kb = _render_otp_keypad(
                "",
                note=f"❌ <b>Gagal:</b> <code>{html.escape(str(exc))}</code>\n<i>Klik '🔄 Kirim Ulang Kode' jika kode kedaluwarsa.</i>",
            )
            await query.edit_message_text(txt, parse_mode="HTML", reply_markup=kb)
            return OTP_LINK_CODE

        if context.user_data is not None:
            context.user_data.pop("otp_code_buf", None)
        if res == "NEED_2FA":
            await query.edit_message_text(
                "🔐 Akun Anda menggunakan <b>Verifikasi 2 Langkah (2FA)</b>.\n"
                "Ketik <b>Password 2FA</b> Telegram Anda:",
                parse_mode="HTML",
                reply_markup=build_cancel_keyboard(),
            )
            return OTP_LINK_2FA

        tech_info = get_tech_user(update, config) or {}
        await query.edit_message_text(
            "✅ <b>Auto-OTP Berhasil Dihubungkan!</b>\n"
            "OTP dari <b>@d_n_s_bot</b> sekarang akan otomatis diteruskan lengkap dengan Nama &amp; NIK Anda.",
            parse_mode="HTML",
            reply_markup=build_tech_menu_keyboard(tech_info, otp_linked=True),
        )
        return ConversationHandler.END

    return OTP_LINK_CODE


async def tech_otp_receive_code(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.effective_user:
        return OTP_LINK_CODE
    if context.user_data is not None:
        context.user_data["otp_code_buf"] = ""
    txt, kb = _render_otp_keypad(
        "",
        note="⚠️ <b>Jangan ketik kode di chat</b> karena Telegram akan menghanguskannya.\n"
        "Klik <b>🔄 Kirim Ulang Kode</b> lalu masukkan kode baru lewat <b>tombol angka di atas</b>.",
    )
    await update.message.reply_html(txt, reply_markup=kb)
    return OTP_LINK_CODE


async def tech_otp_receive_2fa(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text or not update.effective_user:
        return OTP_LINK_2FA
    config: BotConfig = context.bot_data["config"]
    mgr: TechOtpLoginManager | None = context.bot_data.get("otp_login_mgr")
    if mgr is None:
        await update.message.reply_html("Sesi login kedaluwarsa. Klik 'Hubungkan Auto-OTP' lagi.")
        return ConversationHandler.END
    try:
        await mgr.submit_2fa_password(str(update.effective_user.id), update.message.text.strip())
    except Exception as exc:
        await update.message.reply_html(
            f"❌ <b>Password 2FA salah:</b> <code>{html.escape(str(exc))}</code>\n"
            "Ketik ulang Password 2FA Anda:",
            reply_markup=build_cancel_keyboard(),
        )
        return OTP_LINK_2FA

    tech_info = get_tech_user(update, config) or {}
    await update.message.reply_html(
        "✅ <b>Auto-OTP Berhasil Dihubungkan!</b>\n"
        "OTP dari <b>@d_n_s_bot</b> sekarang akan otomatis diteruskan lengkap dengan Nama &amp; NIK Anda.",
        reply_markup=build_tech_menu_keyboard(tech_info, otp_linked=True),
    )
    return ConversationHandler.END


async def cmd_otpops(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Masukkan 6 digit kode OTP Google Authenticator untuk Lensa Ops (ops.tacc.id)."""
    if not update.message:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return
    worker: OpsAssignWorker | None = context.bot_data.get("ops_worker")
    code = " ".join(context.args or []).strip()
    if not code:
        await update.message.reply_html("Gunakan format: <code>/otpops 123456</code> (6 digit dari Google Authenticator Lensa Ops)")
        return
    if worker and worker.submit_otp(code):
        await update.message.reply_html("✅ Kode OTP Lensa Ops diterima! Melanjutkan verifikasi...")
    else:
        await update.message.reply_html("ℹ️ Saat ini tidak ada sesi Lensa Ops yang sedang menunggu OTP.")


async def cmd_otposs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Masukkan 6 digit kode OTP Google Authenticator untuk OSS Incident (insera-sso.telkom.co.id)."""
    if not update.message:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return
    oss_worker: OssIncidentWorker | None = context.bot_data.get("oss_worker")
    code = " ".join(context.args or []).strip()
    if not code:
        await update.message.reply_html("Gunakan format: <code>/otposs 123456</code> (6 digit dari Google Authenticator OSS Incident)")
        return
    if oss_worker and oss_worker.submit_otp(code):
        await update.message.reply_html("✅ Kode OTP OSS Incident diterima! Melanjutkan verifikasi...")
    else:
        await update.message.reply_html("ℹ️ Saat ini tidak ada sesi OSS Incident yang sedang menunggu OTP.")


async def cmd_sto(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Buka menu Filter STO (NNK, SNY, MLN, TPE)."""
    if not update.message:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return
    selected = load_sto_filter(config.schedules_file.parent)
    txt, markup = render_sto_filter_menu(selected, from_picker=False)
    await update.message.reply_html(txt, reply_markup=markup)


async def cmd_checklist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Buka menu Checklist Hasil Pekerjaan (Provisioning / Assurance / Maintenance)."""
    if not update.message:
        return
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return
    await update.message.reply_html(
        "✅ <b>Checklist Hasil Pekerjaan</b>\n\nPilih divisi untuk melihat &amp; mencentang order (Done Progress / Tech Closed / SCC):",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("⚡ Provisioning", callback_data="chk:list:provisioning:0")],
                [InlineKeyboardButton("🛠️ Assurance", callback_data="chk:list:assurance:0")],
                [InlineKeyboardButton("🔧 Maintenance", callback_data="chk:list:maintenance:0")],
                [InlineKeyboardButton("🏠 Menu Awal", callback_data="menu:home")],
            ]
        ),
    )


async def chk_add_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    config: BotConfig = context.bot_data["config"]
    if not is_tech_allowed(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END
    await query.answer()
    parts = query.data.split(":")
    division = _normalize_checklist_division(parts[2] if len(parts) > 2 else "provisioning")
    context.user_data["chk_div"] = division
    await query.edit_message_text(
        f"➕ <b>Tambah Order Checklist — {division.upper()}</b>\n\n"
        "Ketik data order dengan format:\n"
        "<code>NO_ORDER | NAMA_PELANGGAN | TEKNISI</code>\n"
        "atau cukup ketik <b>No Order / WO / INC / Keterangan</b> saja.",
        parse_mode="HTML",
        reply_markup=build_cancel_keyboard(),
    )
    return CHK_ASK_ORDER


async def chk_receive_order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text or not update.effective_chat:
        return CHK_ASK_ORDER
    config: BotConfig = context.bot_data["config"]
    if not is_admin(update, config, context.bot_data):
        await deny_access(update)
        return ConversationHandler.END

    division = _normalize_checklist_division(str(context.user_data.pop("chk_div", "provisioning")))
    raw = update.message.text.strip()
    if not raw:
        await update.message.reply_text("Input tidak boleh kosong. Ketik nomor order:")
        return CHK_ASK_ORDER

    segs = [s.strip() for s in raw.split("|")]
    order_id = segs[0] if segs else raw
    customer = segs[1] if len(segs) > 1 else ""
    tech = segs[2] if len(segs) > 2 else ""
    record_checklist_order(
        config.schedules_file.parent,
        config.tzinfo,
        division,
        order_id,
        customer=customer,
        tech=tech,
    )
    text, markup = render_checklist_list_view(config.schedules_file.parent, config.tzinfo, division, page=0)
    await update.message.reply_html(f"✅ Order ditambahkan ke checklist.\n\n{text}", reply_markup=markup)
    return ConversationHandler.END


async def post_init(application: Application) -> None:
    config: BotConfig = application.bot_data["config"]
    application.bot_data["wfm_worker"] = WfmFlowWorker(config.schedules_file.parent)
    application.bot_data["lensa_worker"] = LensaOntWorker(state_dir=config.schedules_file.parent)
    application.bot_data["ops_worker"] = OpsAssignWorker(config.schedules_file.parent)
    t_lensa = asyncio.create_task(application.bot_data["lensa_worker"].warmup())

    async def _on_ops_disconnect(msg_html: str) -> None:
        for adm in (config.admin_ids or {217411824}):
            try:
                await application.bot.send_message(chat_id=adm, text=msg_html, parse_mode="HTML")
            except TelegramError:
                pass

    t_ops = asyncio.create_task(
        application.bot_data["ops_worker"].start_keep_alive_loop(600, on_disconnect_cb=_on_ops_disconnect)
    )

    async def _on_wfm_disconnect(msg_html: str) -> None:
        for adm in (config.admin_ids or {217411824}):
            try:
                await application.bot.send_message(chat_id=adm, text=msg_html, parse_mode="HTML")
            except TelegramError:
                pass

    t_wfm = asyncio.create_task(
        application.bot_data["wfm_worker"].start_keep_alive_loop(600, on_disconnect_cb=_on_wfm_disconnect)
    )

    async def _psb_auto_sync_loop() -> None:
        await asyncio.sleep(25)
        while True:
            try:
                cnt, _ = await sync_psb_list_from_channels(config.schedules_file.parent, config.tzinfo)
                if cnt > 0:
                    logger.info("[PSB] Auto-sync dari 7 channel selesai (%d order terbaca).", cnt)
            except Exception as exc:
                logger.debug("[PSB] Auto-sync skipped: %s", exc)
            await asyncio.sleep(600)

    t_psb = asyncio.create_task(_psb_auto_sync_loop())

    async def _assur_auto_sync_loop() -> None:
        await asyncio.sleep(40)
        last_fp = ""
        while True:
            try:
                rep = await fetch_assurance_closing_report(
                    config.tzinfo,
                    detail=False,
                    state_dir=config.schedules_file.parent,
                    force_refresh=True,
                )
                new_fp = str(rep.get("fingerprint") or "")
                if new_fp != last_fp:
                    last_fp = new_fp
                    logger.info(
                        "[ASSUR] Auto-sync tersimpan (total_closed=%d, areas=%s).",
                        rep.get("total_closed", 0),
                        rep.get("areas_found", []),
                    )
            except Exception as exc:
                logger.debug("[ASSUR] Auto-sync skipped: %s", exc)
            await asyncio.sleep(300)

    t_assur = asyncio.create_task(_assur_auto_sync_loop())
    otp_fwd = AutoOtpForwarder(
        state_dir=config.schedules_file.parent,
        tz=config.tzinfo,
        bot=application.bot,
        get_admin_ids=lambda: get_all_admin_ids(config, application.bot_data),
        get_tech_users=lambda: load_tech_users(config.schedules_file.parent),
        on_group_message=lambda cid, txt, uids: _handle_ading_auto_assign(application, cid, txt, uids),
        group_watch_ids={ADING_AUTO_ASSIGN_GROUP_ID},
    )
    application.bot_data["otp_forwarder"] = otp_fwd
    application.bot_data["otp_login_mgr"] = TechOtpLoginManager(
        config.schedules_file.parent, config.tzinfo, otp_fwd
    )
    t_otp = asyncio.create_task(otp_fwd.run_forever())
    application.bot_data["bg_tasks"] = [t_wfm, t_psb, t_assur, t_lensa, t_ops, t_otp]
    start_ading_http_bridge(application, asyncio.get_running_loop())
    ensure_schedules_file(config.schedules_file)
    jobs = load_schedules(config.schedules_file)
    default_divisions = {
        "custom_20261123_1319": "assurance",
        "custom_20261123_1438": "provisioning",
        "custom_20261123_1731": "maintenance",
        "custom_20261125_1730": "maintenance",
        "custom_20261125_1737": "maintenance",
    }
    divisions_migrated = False
    for job in jobs:
        if not job.division and job.id in default_divisions:
            job.division = default_divisions[job.id]
            divisions_migrated = True
    if divisions_migrated:
        save_schedules(config.schedules_file, jobs)
    extra_admins = load_extra_admins(config.resolved_admins_file)
    known_groups = load_known_groups(config.resolved_groups_file)
    known_members = load_known_members(config.resolved_members_file)
    tag_presets = load_tag_presets(config.resolved_presets_file)

    # Otomatis ambil nama grup dari chat_ids negatif yang sudah ada di schedules.json
    groups_updated = False
    for job in jobs:
        for cid in job.chat_ids:
            if isinstance(cid, int) and cid < 0 and str(cid) not in known_groups:
                try:
                    chat_obj = await application.bot.get_chat(cid)
                    known_groups[str(chat_obj.id)] = {
                        "title": chat_obj.title or f"Grup {chat_obj.id}",
                        "type": chat_obj.type,
                    }
                    groups_updated = True
                except ChatMigrated as migrated:
                    try:
                        chat_obj = await application.bot.get_chat(migrated.new_chat_id)
                        known_groups[str(chat_obj.id)] = {
                            "title": chat_obj.title or f"Grup {chat_obj.id}",
                            "type": chat_obj.type,
                        }
                        groups_updated = True
                    except TelegramError:
                        pass
                except TelegramError:
                    pass
    if groups_updated:
        save_known_groups(config.resolved_groups_file, known_groups)

    scheduler = AsyncIOScheduler(timezone=config.tzinfo)
    register_jobs(scheduler, application.bot, jobs, config, known_groups, tag_presets)
    scheduler.start()

    application.bot_data["scheduler"] = scheduler
    application.bot_data["jobs"] = jobs
    application.bot_data["extra_admins"] = extra_admins
    application.bot_data["known_groups"] = known_groups
    application.bot_data["known_members"] = known_members
    application.bot_data["tag_presets"] = tag_presets

    tech_commands = get_tech_commands()
    admin_commands = [
        BotCommand("menu", "Buka menu utama interaktif"),
        BotCommand("wo", "Ambil SS HD Workorder (WONUM / AO / SC)"),
        BotCommand("assign", "Assign WO / INC (Lensa Ops)"),
        BotCommand("cek", "Cek status INC / WO / AO / SC (Lensa Ops)"),
        BotCommand("ukuront", "Ukur / Restart ONT (I-Booster)"),
        BotCommand("listpsb", "List PSB Harian Provisioning"),
        BotCommand("listclosing", "List Closing Tiket Assurance"),
    ]
    await application.bot.set_my_commands(tech_commands)
    all_admins = get_all_admin_ids(config, application.bot_data)
    for aid in all_admins:
        try:
            await application.bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=aid))
        except Exception as exc:
            logger.debug("Gagal set command scope admin %s: %s", aid, exc)
    for t_uid, t_info in load_tech_users(config.schedules_file.parent).items():
        try:
            t_id = int(t_uid)
            if t_id not in all_admins:
                await application.bot.set_my_commands(
                    get_tech_commands(t_info.get("division") or ""),
                    scope=BotCommandScopeChat(chat_id=t_id),
                )
        except Exception as exc:
            logger.debug("Gagal set command scope teknisi %s: %s", t_uid, exc)
    logger.info(
        "Bot siap, menu perintah terdaftar, admin=%s, scheduler berjalan (timezone=%s).",
        sorted(all_admins) if all_admins else "TERBUKA",
        config.timezone,
    )


async def post_shutdown(application: Application) -> None:
    for task in application.bot_data.get("bg_tasks", []):
        if not task.done():
            task.cancel()
    scheduler: AsyncIOScheduler | None = application.bot_data.get("scheduler")
    if scheduler and scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("Scheduler dihentikan.")


def run_check(schedules_override: str | None = None) -> int:
    """Validasi konfigurasi & tampilkan jadwal berikutnya tanpa koneksi ke Telegram."""
    config = load_config(require_token=False)
    schedules_path = Path(schedules_override) if schedules_override else config.schedules_file
    jobs = load_schedules(schedules_path)
    now = datetime.now(config.tzinfo)

    print(f"Timezone : {config.timezone}")
    print(f"File     : {schedules_path}")
    print(f"Token    : {'Terisi' if config.bot_token else 'BELUM DIISI (isi di .env sebelum run)'}")
    print(f"Total    : {len(jobs)} jadwal ditemukan\n")

    for job in jobs:
        trigger = build_trigger(job, config.tzinfo)
        next_fire = trigger.get_next_fire_time(None, now)
        status = "AKTIF" if job.enabled else "NONAKTIF"
        is_valid_next = bool(next_fire and (job.trigger != "date" or next_fire > now))
        next_str = next_fire.strftime("%Y-%m-%d %H:%M:%S %Z") if is_valid_next else "SUDAH LEWAT"
        print(f"[{status}] {job.id} ({job.name})")
        print(f"  Trigger   : {trigger}")
        print(f"  Target    : {job.chat_ids}")
        print(f"  Berikutnya: {next_str}\n")

    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Telegram AutoSender Bot")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validasi schedules.json dan tampilkan jadwal berikutnya tanpa menjalankan bot.",
    )
    parser.add_argument(
        "--schedules",
        type=str,
        default=None,
        help="Path opsional ke file schedules.json.",
    )
    args = parser.parse_args()

    if args.check:
        raise SystemExit(run_check(args.schedules))

    config = load_config(require_token=True)
    if args.schedules:
        config.schedules_file = Path(args.schedules)

    application = (
        ApplicationBuilder()
        .token(config.bot_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.bot_data["config"] = config

    wizard_handler = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(wiz_new_start, pattern=r"^custom:new$"),
            CallbackQueryHandler(edit_list_jobs, pattern=r"^custom:edit$"),
            CallbackQueryHandler(edit_show_actions, pattern=r"^editpick:.+$"),
            CallbackQueryHandler(admin_add_start, pattern=r"^admin:add$"),
            CallbackQueryHandler(target_add_start, pattern=r"^tgtadd:.+$"),
            CallbackQueryHandler(preset_new_start, pattern=r"^preset:new$"),
            CallbackQueryHandler(restore_start, pattern=r"^backup:restore$"),
            CommandHandler("restore", restore_start),
            CallbackQueryHandler(ont_ask_start, pattern=r"^prov:ont:(restart|ukur)$"),
            CallbackQueryHandler(ont_setpass_start, pattern=r"^(?:prov:ont:setpass(?::\d+)?|cred:set:(?:ops|lensa|flow|oss))$"),
            CommandHandler(["restartont", "rebootont"], cmd_restartont),
            CommandHandler(["ukuront", "ukur", "ont"], cmd_ukuront),
            CallbackQueryHandler(ops_assign_start, pattern=r"^ops:(?:assign|addwo):(prov|assur)$"),
            CallbackQueryHandler(ops_status_start, pattern=r"^ops:status:(prov|assur)$"),
            CallbackQueryHandler(ops_filter_start, pattern=r"^ops:filter$"),
            CallbackQueryHandler(ops_reason_start, pattern=r"^ops:reason$"),
            CommandHandler(["assign", "reassign"], cmd_assign),
            CommandHandler(["cek", "status"], cmd_cek),
            CommandHandler(["wo", "ao", "sc"], cmd_wo),
            CallbackQueryHandler(chk_add_start, pattern=r"^chk:add:(provisioning|assurance|maintenance)$"),
            CallbackQueryHandler(provi_rekap_custom_start, pattern=r"^prov:(rekap_xlsx|gsheet_sync):custom$"),
            CallbackQueryHandler(tech_add_start, pattern=r"^tech:add$"),
            CallbackQueryHandler(tech_otp_link_start, pattern=r"^tech:otplink$"),
            CallbackQueryHandler(tech_reg_start, pattern=r"^techreg:start$"),
        ],
        states={
            ASK_TARGET: [
                CallbackQueryHandler(wiz_target_toggle, pattern=r"^wiztgt:toggle:.+$"),
                CallbackQueryHandler(wiz_target_done, pattern=r"^wiztgt:done$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, wiz_target_text),
            ],
            ASK_DATETIME: [
                CallbackQueryHandler(wiz_time_mode, pattern=r"^time:mode:.+$"),
                CallbackQueryHandler(wiz_time_day_action, pattern=r"^time:day:.+$"),
                CallbackQueryHandler(wiz_time_day_apply, pattern=r"^time:dayapply:.+$"),
                CallbackQueryHandler(wiz_datetime_quick, pattern=r"^time:quick:.+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, wiz_datetime_text),
            ],
            ASK_MESSAGE: [
                MessageHandler(filters.Document.ALL | filters.PHOTO | (filters.TEXT & ~filters.COMMAND), wiz_message_text),
            ],
            ASK_MENTIONS: [
                CallbackQueryHandler(wiz_mentions_preset, pattern=r"^wiztag:p:\d+$"),
                CallbackQueryHandler(wiz_mentions_toggle, pattern=r"^wiztag:t:\d+$"),
                CallbackQueryHandler(wiz_mentions_done, pattern=r"^wiztag:done$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, wiz_mentions_text),
            ],
            CONFIRM_SAVE: [
                CallbackQueryHandler(wiz_confirm_test_self, pattern=r"^wiz:testself$"),
                CallbackQueryHandler(wiz_confirm_save, pattern=r"^wiz:save$"),
            ],
            EDIT_SELECT_JOB: [
                CallbackQueryHandler(edit_show_actions, pattern=r"^editpick:.+$"),
            ],
            EDIT_ACTION: [
                CallbackQueryHandler(edit_ask_message, pattern=r"^editact:msg$"),
                CallbackQueryHandler(edit_ask_time, pattern=r"^editact:time$"),
                CallbackQueryHandler(edit_ask_target, pattern=r"^editact:target$"),
                CallbackQueryHandler(edit_ask_mentions, pattern=r"^editact:mentions$"),
                CallbackQueryHandler(edit_ask_hours, pattern=r"^editact:hours$"),
                CallbackQueryHandler(edit_ask_thread, pattern=r"^editact:thread$"),
                CallbackQueryHandler(edit_toggle_autodel, pattern=r"^editact:autodel$"),
                CallbackQueryHandler(edit_toggle_ack, pattern=r"^editact:ack$"),
                CallbackQueryHandler(edit_duplicate_job, pattern=r"^editact:dup$"),
                CallbackQueryHandler(edit_toggle_enabled, pattern=r"^editact:toggle$"),
                CallbackQueryHandler(edit_set_division, pattern=r"^editdiv:(provisioning|assurance|maintenance)$"),
            ],
            EDIT_NEW_MESSAGE: [
                MessageHandler(filters.Document.ALL | filters.PHOTO | (filters.TEXT & ~filters.COMMAND), edit_save_message),
            ],
            EDIT_NEW_TIME: [
                CallbackQueryHandler(edit_time_mode, pattern=r"^time:mode:.+$"),
                CallbackQueryHandler(edit_time_day_action, pattern=r"^time:day:.+$"),
                CallbackQueryHandler(edit_time_day_apply, pattern=r"^time:dayapply:.+$"),
                CallbackQueryHandler(edit_save_time_quick, pattern=r"^time:quick:.+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, edit_save_time_text),
            ],
            EDIT_NEW_TARGET: [
                CallbackQueryHandler(edit_target_toggle, pattern=r"^edittgt:toggle:.+$"),
                CallbackQueryHandler(edit_target_done, pattern=r"^edittgt:done$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, edit_save_target_text),
            ],
            EDIT_NEW_MENTIONS: [
                CallbackQueryHandler(edit_mentions_toggle, pattern=r"^edittag:t:\d+$"),
                CallbackQueryHandler(edit_mentions_done, pattern=r"^edittag:done$"),
                CallbackQueryHandler(edit_clear_mentions, pattern=r"^edittag:clear$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, edit_save_mentions_text),
            ],
            EDIT_NEW_HOURS: [
                CallbackQueryHandler(edit_save_hours_quick, pattern=r"^hours:q:.+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, edit_save_hours_text),
            ],
            EDIT_NEW_THREAD: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, edit_save_thread),
            ],
            ADMIN_ADD_ID: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_save),
            ],
            TARGET_ADD_INPUT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, target_add_save),
            ],
            PRESET_ASK_NAME: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, preset_name_text),
            ],
            PRESET_PICK_MEMBERS: [
                CallbackQueryHandler(preset_pick_toggle, pattern=r"^prpick:t:\d+$"),
                CallbackQueryHandler(preset_pick_done, pattern=r"^prpick:done$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, preset_pick_text),
            ],
            RESTORE_UPLOAD: [
                MessageHandler(filters.Document.ALL | (filters.TEXT & ~filters.COMMAND), restore_receive_file),
            ],
            ONT_ASK_NUMBER: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, ont_receive_number),
            ],
            ONT_SET_PASS: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, ont_setpass_receive),
            ],
            OPS_ASK_QUERY: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, ops_receive_query),
            ],
            OPS_STATUS_QUERY: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, ops_status_receive),
            ],
            OPS_FILTER_TECH: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, ops_receive_filter),
            ],
            OPS_ASK_REASON: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, ops_receive_reason),
            ],
            WO_ASK_QUERY: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, wo_receive_query),
            ],
            CHK_ASK_ORDER: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, chk_receive_order),
            ],
            PROVI_REKAP_ASK_RANGE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, provi_rekap_custom_receive),
            ],
            TECH_ADD_INPUT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, tech_add_save),
            ],
            TECH_REG_NAME: [
                CallbackQueryHandler(tech_reg_pick, pattern=r"^techreg:pick:.+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, tech_reg_name),
            ],
            TECH_REG_NIK: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, tech_reg_nik),
            ],
            TECH_REG_STO: [
                CallbackQueryHandler(tech_reg_sto, pattern=r"^techreg:sto:.+$"),
            ],
            TECH_REG_DIV: [
                CallbackQueryHandler(tech_reg_div, pattern=r"^techreg:div:.+$"),
            ],
            OTP_LINK_PHONE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, tech_otp_receive_phone),
            ],
            OTP_LINK_CODE: [
                CallbackQueryHandler(tech_otp_keypad_press, pattern=r"^otpkp:(\d|del|ok|resend)$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, tech_otp_receive_code),
            ],
            OTP_LINK_2FA: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, tech_otp_receive_2fa),
            ],
        },
        fallbacks=[
            CallbackQueryHandler(wiz_cancel, pattern=r"^wiz:cancel$"),
            CommandHandler("cancel", wiz_cancel),
            CommandHandler(["start", "help", "menu"], wiz_fallback_menu),
            CallbackQueryHandler(
                wiz_fallback_callback,
                pattern=r"^(menu:|job:|admin:del:|tgtdel:|tgtrefresh|presetdel:|(?!prov:(?:ont:(?:restart|ukur|setpass(?::\d+)?)|rekap_xlsx:custom)$)prov:|assur:|ading:|editdiv:|(?!ops:(?:assign:|addwo:|status:|filter$|reason$))ops:|(?!chk:add:)chk:|(?!tech:(?:add|otplink|rekap:start)$)tech:|(?!techreg:)techreg:)",
            ),
        ],
        allow_reentry=True,
        per_message=False,
    )

    # Passive tracker grup/channel agar daftar grup selalu up-to-date otomatis
    application.add_handler(ChatMemberHandler(track_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER), group=-1)
    application.add_handler(MessageHandler(filters.ChatType.GROUPS | filters.ChatType.CHANNEL, track_group_activity), group=-1)

    application.add_handler(wizard_handler)
    application.add_handler(CommandHandler(["start", "help", "menu"], cmd_menu))
    application.add_handler(CommandHandler(["targets", "target"], cmd_targets))
    application.add_handler(CommandHandler(["presets", "preset"], cmd_presets))
    application.add_handler(CommandHandler(["history", "riwayat"], cmd_history))
    application.add_handler(CommandHandler("backup", cmd_backup))
    application.add_handler(CommandHandler(["admin", "admins"], cmd_admins))
    application.add_handler(CommandHandler("chatid", cmd_chatid))
    application.add_handler(CommandHandler(["schedule", "jadwalkan"], cmd_schedule))
    application.add_handler(CommandHandler("setpesan", cmd_setpesan))
    application.add_handler(CommandHandler(["delete", "hapus"], cmd_delete))
    application.add_handler(CommandHandler("list", cmd_list))
    application.add_handler(CommandHandler("test", cmd_test))
    application.add_handler(CommandHandler("reload", cmd_reload))
    application.add_handler(CommandHandler("otp", cmd_otp))
    application.add_handler(CommandHandler("otpops", cmd_otpops))
    application.add_handler(CommandHandler("otposs", cmd_otposs))
    application.add_handler(CommandHandler("listpsb", cmd_listpsb))
    application.add_handler(CommandHandler("rekappsb", cmd_rekappsb))
    application.add_handler(CommandHandler("listclosing", cmd_listclosing))
    application.add_handler(CommandHandler("sto", cmd_sto))
    application.add_handler(CommandHandler("checklist", cmd_checklist))
    application.add_handler(CallbackQueryHandler(handle_menu_callback))

    logger.info("Menjalankan Telegram AutoSender Bot...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
