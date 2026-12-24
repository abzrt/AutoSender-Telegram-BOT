"""Pengujian end-to-end untuk seluruh fitur Telegram AutoSender Bot."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from telegram.error import ChatMigrated, TelegramError

from bot import (
    build_mentions_picker_keyboard,
    build_target_picker_keyboard,
    collect_mention_candidates,
    format_admins_menu,
    format_targets_menu,
    is_admin,
    remember_group,
    remember_manual_mentions,
    resolve_chat_target,
    send_scheduled_message,
)
from config import (
    BotConfig,
    ScheduleJob,
    ensure_schedules_file,
    load_schedules,
    parse_flexible_schedule,
    render_message_with_mentions,
    save_schedules,
)


def _make_update(user_id: int) -> SimpleNamespace:
    return SimpleNamespace(effective_user=SimpleNamespace(id=user_id))


def test_wita_timezone_default() -> None:
    cfg = BotConfig(bot_token="dummy")
    assert cfg.timezone == "Asia/Makassar"
    assert cfg.tzinfo == ZoneInfo("Asia/Makassar")
    from datetime import datetime

    assert datetime.now(cfg.tzinfo).strftime("%Z") == "WITA"


def test_admin_access_control() -> None:
    cfg = BotConfig(bot_token="dummy", admin_ids={217411824})
    bot_data = {"extra_admins": {172640153}}

    # Owner & extra admin diizinkan
    assert is_admin(_make_update(217411824), cfg, bot_data) is True
    assert is_admin(_make_update(172640153), cfg, bot_data) is True
    # Orang asing ditolak
    assert is_admin(_make_update(999999999), cfg, bot_data) is False

    # Owner tidak punya tombol hapus, admin tambahan punya
    _, markup = format_admins_menu(cfg, {172640153})
    cbs = [btn.callback_data for row in markup.inline_keyboard for btn in row]
    assert "admin:del:172640153" in cbs
    assert "admin:del:217411824" not in cbs


def test_ensure_schedules_file_on_empty_volume(tmp_path) -> None:
    target = tmp_path / "data" / "schedules.json"
    seed = tmp_path / "seed.json"
    seed.write_text("[]\n", encoding="utf-8")

    created = ensure_schedules_file(target, seed_path=seed)
    assert created.exists()
    assert load_schedules(created) == []


@pytest.mark.anyio
async def test_resolve_chat_target_migration_and_supergroup_fallback() -> None:
    # 1. Kasus migrasi grup ke supergroup
    bot_migrated = AsyncMock()
    bot_migrated.get_chat.side_effect = [
        ChatMigrated(-1003977827975),
        SimpleNamespace(id=-1003977827975, title="QC Assurance", type="supergroup"),
    ]
    fid, title, rtype, ok = await resolve_chat_target(bot_migrated, -608483981, "group")
    assert (fid, title, rtype, ok) == (-1003977827975, "QC Assurance", "supergroup", True)

    # 2. Kasus ID grup tanpa awalan -100 -> fallback ke -100...
    bot_fallback = AsyncMock()
    bot_fallback.get_chat.side_effect = [
        TelegramError("Chat not found"),
        SimpleNamespace(id=-100999888, title="Grup Operasi", type="supergroup"),
    ]
    fid2, title2, rtype2, ok2 = await resolve_chat_target(bot_fallback, -999888, "group")
    assert (fid2, title2, rtype2, ok2) == (-100999888, "Grup Operasi", "supergroup", True)


@pytest.mark.anyio
async def test_collect_mention_candidates_only_saved_users(tmp_path) -> None:
    cfg = BotConfig(bot_token="dummy", schedules_file=tmp_path / "schedules.json")
    bot_data = {
        "config": cfg,
        "known_groups": {
            "-1003977827975": {"title": "QC Assurance", "type": "supergroup"},
            "172640153": {"title": "Nasir", "type": "user"},
            "@budi_qc": {"title": "Budi", "type": "user"},
        },
        "known_members": {
            # Anggota grup acak TIDAK boleh muncul lagi
            "-1003977827975": {
                "555": {"label": "Orang Asing", "token": "@asing"}
            },
            "_saved": {},
        },
    }
    remember_manual_mentions(bot_data, ["@ani_manual"])

    fake_bot = AsyncMock()
    candidates = await collect_mention_candidates(fake_bot, bot_data, [-1003977827975])
    tokens = {c["token"] for c in candidates}

    assert "Nasir:172640153" in tokens
    assert "@budi_qc" in tokens
    assert "@ani_manual" in tokens
    assert "@asing" not in tokens
    fake_bot.get_chat_administrators.assert_not_called()


@pytest.mark.anyio
async def test_send_scheduled_message_renders_mentions_below() -> None:
    fake_bot = AsyncMock()
    saved_targets = {
        "172640153": {"title": "Nasir", "type": "user"},
        "@budi_qc": {"title": "Budi", "type": "user"},
    }
    job = ScheduleJob(
        id="uji_1",
        name="Uji Kirim",
        trigger="interval",
        minutes=30,
        chat_ids=[-1003977827975],
        message="JANGAN LUPA UPDATE VALINS @Nasir!",
        mentions=["@budi_qc"],
        parse_mode="HTML",
    )

    ok, fail = await send_scheduled_message(fake_bot, job, saved_targets=saved_targets)
    assert (ok, fail) == (1, 0)

    sent_kwargs = fake_bot.send_message.call_args.kwargs
    assert sent_kwargs["chat_id"] == -1003977827975
    assert sent_kwargs["text"] == 'JANGAN LUPA UPDATE VALINS <a href="tg://user?id=172640153">Nasir</a>!\n\n@budi_qc'


def test_full_target_and_schedule_persistence(tmp_path) -> None:
    cfg = BotConfig(bot_token="dummy", schedules_file=tmp_path / "schedules.json")
    bot_data = {"config": cfg, "known_groups": {}}
    remember_group(bot_data, -1003977827975, "QC Assurance", "supergroup")
    remember_group(bot_data, 172640153, "Nasir", "user")

    text, markup = format_targets_menu(bot_data["known_groups"])
    assert "QC Assurance" in text
    assert "Nasir" in text
    cbs = [btn.callback_data for row in markup.inline_keyboard for btn in row]
    assert "tgtrefresh" in cbs

    picker = build_target_picker_keyboard(217411824, bot_data["known_groups"], [-1003977827975])
    picker_cbs = [btn.callback_data for row in picker.inline_keyboard for btn in row]
    assert "wiztgt:toggle:-1003977827975" in picker_cbs
    assert "wiztgt:done" in picker_cbs

    spec = parse_flexible_schedule("setiap 30 menit", cfg.tzinfo)
    job = ScheduleJob(
        id="j1",
        name="Test",
        trigger=spec["trigger"],
        minutes=spec["minutes"],
        chat_ids=[-1003977827975],
        message="Halo @all",
        mentions=["Nasir:172640153"],
    )
    save_schedules(cfg.schedules_file, [job])
    reloaded = load_schedules(cfg.schedules_file)
    assert len(reloaded) == 1
    assert reloaded[0].mentions == ["Nasir:172640153"]

    rendered = render_message_with_mentions(reloaded[0].message, reloaded[0].mentions, "HTML", bot_data["known_groups"])
    assert rendered.startswith('Halo <a href="tg://user?id=172640153">Nasir</a>')
    assert rendered.endswith('\n\n<a href="tg://user?id=172640153">Nasir</a>')

    m_picker = build_mentions_picker_keyboard([{"label": "Nasir", "token": "Nasir:172640153"}], ["Nasir:172640153"])
    assert any(btn.callback_data == "wiztag:done" for row in m_picker.inline_keyboard for btn in row)


def test_active_hours_window_parsing_and_checking() -> None:
    from datetime import datetime
    from config import format_active_window, is_within_active_window, parse_active_window

    ah, ad = parse_active_window("08:00-17:00 sen-jum")
    assert ah == "08:00-17:00"
    assert ad == [1, 2, 3, 4, 5]
    assert format_active_window(ah, ad) == "08:00-17:00 (Sen–Jum)"

    job = ScheduleJob(
        id="work",
        name="Jam Kerja",
        trigger="interval",
        minutes=30,
        chat_ids=[123],
        message="Halo",
        active_hours=ah,
        active_days=ad,
    )
    tz = ZoneInfo("Asia/Makassar")
    # Senin jam 10:00 WITA -> masuk jam kerja
    assert is_within_active_window(job, datetime(2026, 11, 23, 10, 0, tzinfo=tz)) is True
    # Senin jam 22:00 WITA -> di luar jam kerja
    assert is_within_active_window(job, datetime(2026, 11, 23, 22, 0, tzinfo=tz)) is False
    # Minggu jam 10:00 WITA -> di luar hari kerja
    assert is_within_active_window(job, datetime(2026, 11, 29, 10, 0, tzinfo=tz)) is False

    # Reset ke 24 jam
    assert parse_active_window("24 jam") == (None, None)


def test_presets_history_and_photo_job(tmp_path) -> None:
    from bot import format_history_menu, format_presets_menu
    from config import (
        append_delivery_history,
        load_delivery_history,
        load_tag_presets,
        save_tag_presets,
    )

    # Preset Tim
    presets_file = tmp_path / "presets.json"
    presets = {"Shift Pagi": ["Nasir:172640153", "@budi_qc"]}
    save_tag_presets(presets_file, presets)
    loaded_presets = load_tag_presets(presets_file)
    assert loaded_presets == presets

    ptext, pmarkup = format_presets_menu(loaded_presets)
    assert "Shift Pagi" in ptext
    assert any(btn.callback_data == "preset:new" for row in pmarkup.inline_keyboard for btn in row)

    # Auto-mention @ShiftPagi di pesan
    rendered = render_message_with_mentions("Cek update @ShiftPagi!", parse_mode="HTML", tag_presets=loaded_presets)
    assert '<a href="tg://user?id=172640153">Nasir</a>' in rendered
    assert "@budi_qc" in rendered

    # Riwayat pengiriman
    hist_file = tmp_path / "history.json"
    append_delivery_history(hist_file, {"timestamp": "23/11 14:45 WITA", "job_id": "j1", "chat_id": "-1001", "status": "ok"})
    hist = load_delivery_history(hist_file)
    assert len(hist) == 1
    htext, _ = format_history_menu(hist)
    assert "j1" in htext


@pytest.mark.anyio
async def test_send_photo_and_quiet_hours_skip(tmp_path) -> None:
    cfg = BotConfig(bot_token="dummy", schedules_file=tmp_path / "schedules.json")
    fake_bot = AsyncMock()
    photo_job = ScheduleJob(
        id="foto_1",
        name="Kirim Foto",
        trigger="interval",
        minutes=60,
        chat_ids=[-1003977827975],
        message="SOP terbaru",
        photo="AgACAgUAAxkBAAI_fake_file_id",
        mentions=["@budi_qc"],
    )
    ok, fail = await send_scheduled_message(fake_bot, photo_job, config=cfg, ignore_window=True)
    assert (ok, fail) == (1, 0)
    fake_bot.send_photo.assert_called_once()
    assert fake_bot.send_photo.call_args.kwargs["photo"] == "AgACAgUAAxkBAAI_fake_file_id"
    assert fake_bot.send_photo.call_args.kwargs["caption"] == "SOP terbaru\n\n@budi_qc"


@pytest.mark.anyio
async def test_send_self_preview_message_and_button() -> None:
    from types import SimpleNamespace
    from bot import format_jobs_list_and_keyboard, send_self_preview_message

    fake_bot = AsyncMock()
    fake_bot.get_chat_member.return_value = SimpleNamespace(
        status="member",
        user=SimpleNamespace(id=101, username="agus_ok", first_name="Agus"),
    )
    saved_targets = {
        "101": {"title": "Agus", "type": "user"},
    }
    ok, err, warnings = await send_self_preview_message(
        fake_bot,
        self_chat_id=217411824,
        message="Tes pesan custom",
        mentions=["Agus:101"],
        target_chat_ids=[-1003977827975],
        saved_targets=saved_targets,
    )
    assert ok is True
    assert err is None
    assert warnings == []
    fake_bot.send_message.assert_called_once()
    assert fake_bot.send_message.call_args.kwargs["chat_id"] == 217411824
    assert fake_bot.send_message.call_args.kwargs["text"] == "Tes pesan custom\n\n@agus_ok"

    # Pastikan tombol Tes Diri muncul di daftar jadwal
    fake_scheduler = SimpleNamespace(get_jobs=lambda: [])
    sample_job = ScheduleJob(
        id="custom_1",
        name="Pesan Custom",
        trigger="interval",
        minutes=30,
        chat_ids=[-1003977827975],
        message="Halo",
    )
    _, markup = format_jobs_list_and_keyboard(fake_scheduler, [sample_job])
    cbs = [btn.callback_data for row in markup.inline_keyboard for btn in row]
    assert "job:testself:custom_1" in cbs
    assert "job:test:custom_1" in cbs


def test_dynamic_placeholders_and_job_fields_persistence(tmp_path) -> None:
    from datetime import datetime
    from config import render_dynamic_placeholders

    tz = ZoneInfo("Asia/Makassar")
    fixed_dt = datetime(2026, 11, 26, 14, 30, 5, tzinfo=tz)  # Kamis
    out = render_dynamic_placeholders(
        "Laporan {hari}, {tanggal} ({tanggal_panjang}) jam {jam} | {bulan} {tahun} | {unknown}",
        now=fixed_dt,
    )
    assert out == "Laporan Kamis, 26/11/2026 (26 November 2026) jam 14:30 | November 2026 | {unknown}"

    out_file = tmp_path / "schedules.json"
    job = ScheduleJob(
        id="doc_topic",
        name="SOP PDF",
        trigger="interval",
        hours=2,
        chat_ids=[-100123456],
        message="",
        document="BQACAgUAAxkBAAI_fake_doc_id",
        thread_id=42,
        auto_delete_prev=True,
        require_ack=True,
    )
    job.validate()
    save_schedules(out_file, [job])
    reloaded = load_schedules(out_file)
    assert len(reloaded) == 1
    assert reloaded[0].document == "BQACAgUAAxkBAAI_fake_doc_id"
    assert reloaded[0].thread_id == 42
    assert reloaded[0].auto_delete_prev is True
    assert reloaded[0].require_ack is True


@pytest.mark.anyio
async def test_antispam_ack_retry_admin_alert_document_and_thread(tmp_path) -> None:
    from bot import handle_menu_callback
    from config import load_runtime_state

    cfg = BotConfig(bot_token="dummy", admin_ids={217411824}, schedules_file=tmp_path / "schedules.json")
    fake_bot = AsyncMock()
    fake_bot.send_document.side_effect = [
        SimpleNamespace(message_id=101),
        SimpleNamespace(message_id=102),
    ]

    job = ScheduleJob(
        id="sop_1",
        name="Pengingat SOP",
        trigger="interval",
        minutes=30,
        chat_ids=[-100999],
        message="Update tiket hari {hari}",
        document="DOC_FILE_ID",
        thread_id=77,
        auto_delete_prev=True,
        require_ack=True,
    )

    # Kiriman pertama: simpan message_id=101, kirim ke topic 77, ada tombol ack
    ok1, fail1 = await send_scheduled_message(fake_bot, job, config=cfg)
    assert (ok1, fail1) == (1, 0)
    kwargs1 = fake_bot.send_document.call_args_list[0].kwargs
    assert kwargs1["message_thread_id"] == 77
    assert kwargs1["document"] == "DOC_FILE_ID"
    assert "{hari}" not in kwargs1["caption"]
    ack_btn = kwargs1["reply_markup"].inline_keyboard[0][0]
    assert ack_btn.callback_data == "ack:done:sop_1"

    # Kiriman kedua: hapus pesan sebelumnya (101) lalu simpan 102
    ok2, fail2 = await send_scheduled_message(fake_bot, job, config=cfg)
    assert (ok2, fail2) == (1, 0)
    fake_bot.delete_message.assert_awaited_once_with(chat_id=-100999, message_id=101)
    assert load_runtime_state(cfg.resolved_state_file)["last_messages"]["sop_1"]["-100999"] == 102

    # Anggota grup (non-admin) klik tombol "✅ Sudah Dikerjakan"
    fake_query = SimpleNamespace(
        data="ack:done:sop_1",
        answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
        message=None,
    )
    fake_update = SimpleNamespace(
        callback_query=fake_query,
        effective_user=SimpleNamespace(id=555555, first_name="Nasir", last_name=None, username=None, full_name="Nasir"),
        effective_chat=SimpleNamespace(id=-100999, type="supergroup"),
    )
    fake_ctx = SimpleNamespace(bot_data={"config": cfg, "scheduler": SimpleNamespace(get_jobs=lambda: [])}, bot=fake_bot)
    await handle_menu_callback(fake_update, fake_ctx)
    fake_query.edit_message_reply_markup.assert_awaited_once()

    # Kiriman ketiga di hari yang sama dilewati karena sudah ack
    ok3, fail3 = await send_scheduled_message(fake_bot, job, config=cfg)
    assert (ok3, fail3) == (0, 0)

    # Auto-retry sukses pada percobaan ke-2
    retry_bot = AsyncMock()
    retry_bot.send_message.side_effect = [TelegramError("Temporary timeout"), SimpleNamespace(message_id=200)]
    simple_job = ScheduleJob(id="r1", name="Retry Test", trigger="interval", minutes=10, chat_ids=[-100888], message="Halo")
    ok_r, fail_r = await send_scheduled_message(retry_bot, simple_job, config=cfg, max_retries=2, retry_delay=0.0)
    assert (ok_r, fail_r) == (1, 0)
    assert retry_bot.send_message.await_count == 2

    # Jika semua retry gagal -> kirim notifikasi error ke admin (217411824)
    fail_bot = AsyncMock()
    fail_bot.send_message.side_effect = [
        TelegramError("Bot kicked"),
        TelegramError("Bot kicked"),
        SimpleNamespace(message_id=300),  # alert ke admin
    ]
    ok_f, fail_f = await send_scheduled_message(fail_bot, simple_job, config=cfg, max_retries=2, retry_delay=0.0)
    assert (ok_f, fail_f) == (0, 1)
    assert fail_bot.send_message.await_count == 3
    assert fail_bot.send_message.call_args_list[2].kwargs["chat_id"] == 217411824
    assert "Gagal Kirim Jadwal" in fail_bot.send_message.call_args_list[2].kwargs["text"]


def test_duplicate_cleanup_and_restore_backup(tmp_path) -> None:
    import json
    from datetime import datetime
    from bot import (
        duplicate_schedule_job,
        format_jobs_list_and_keyboard,
        purge_expired_date_jobs,
        restore_backup_file,
    )

    tz = ZoneInfo("Asia/Makassar")
    cfg = BotConfig(bot_token="dummy", schedules_file=tmp_path / "schedules.json")
    past_job = ScheduleJob(id="old_1", name="Lama", trigger="date", run_at="2025-01-01 08:00:00", chat_ids=[123], message="Lama")
    future_job = ScheduleJob(id="fut_1", name="Masa Depan", trigger="date", run_at="2027-01-01 08:00:00", chat_ids=[123], message="Nanti")
    active_job = ScheduleJob(id="int_1", name="Berkala", trigger="interval", minutes=30, chat_ids=[123], message="Rutin", thread_id=9, auto_delete_prev=True)

    # 1. Cleanup jadwal kadaluarsa
    kept, removed = purge_expired_date_jobs([past_job, future_job, active_job], tz, now=datetime(2026, 11, 26, 14, 0, tzinfo=tz))
    assert [j.id for j in removed] == ["old_1"]
    assert [j.id for j in kept] == ["fut_1", "int_1"]

    # Tombol cleanup muncul jika ada jadwal date kadaluarsa
    fake_scheduler = SimpleNamespace(get_jobs=lambda: [], remove_all_jobs=lambda: None, add_job=lambda *a, **kw: None)
    _, markup = format_jobs_list_and_keyboard(fake_scheduler, [past_job, active_job])
    cbs = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert "job:cleanup" in cbs

    # 2. Duplikat jadwal 1 klik
    bot_data = {"config": cfg, "jobs": [active_job], "scheduler": fake_scheduler, "known_groups": {}, "tag_presets": {}}
    fake_ctx = SimpleNamespace(bot_data=bot_data, bot=None)
    cloned = duplicate_schedule_job(fake_ctx, "int_1")
    assert cloned is not None
    assert cloned.id == "int_1_copy"
    assert cloned.enabled is False
    assert cloned.thread_id == 9
    assert cloned.auto_delete_prev is True
    assert len(load_schedules(cfg.schedules_file)) == 2

    # 3. Restore backup JSON (schedules, groups, admins, presets)
    sched_payload = json.dumps([active_job.to_dict()]).encode("utf-8")
    msg_s = restore_backup_file(cfg, "schedules.json", sched_payload, bot_data)
    assert "1 jadwal" in msg_s
    assert len(bot_data["jobs"]) == 1

    groups_payload = json.dumps({"-1001": {"title": "Grup QC", "type": "supergroup"}}).encode("utf-8")
    msg_g = restore_backup_file(cfg, "groups.json", groups_payload, bot_data)
    assert "1 target" in msg_g
    assert "-1001" in bot_data["known_groups"]

    admins_payload = json.dumps([111, 222]).encode("utf-8")
    msg_a = restore_backup_file(cfg, "admins.json", admins_payload, bot_data)
    assert "2 admin" in msg_a
    assert bot_data["extra_admins"] == {111, 222}

    presets_payload = json.dumps({"Shift Malam": ["@budi"]}).encode("utf-8")
    msg_p = restore_backup_file(cfg, "presets.json", presets_payload, bot_data)
    assert "1 preset" in msg_p
    assert bot_data["tag_presets"] == {"Shift Malam": ["@budi"]}

    with pytest.raises(ValueError, match="tidak didukung"):
        restore_backup_file(cfg, "random.txt", b"{}", bot_data)



@pytest.mark.anyio
async def test_wo_anti_spam_deletes_previous_message(tmp_path) -> None:
    from bot import extract_wo_key, replace_previous_wo_messages

    assert extract_wo_key("wo069272106") == "WO069272106"
    assert extract_wo_key("", "NO SC: 123\nWONUM: WO069325687\nALAMAT: Test") == "WO069325687"
    assert extract_wo_key("AOi4261128103031812876ff0", "NO SC: AOi4261128103031812876ff0\nWONUM: WO069339598") == "WO069339598"

    fake_bot = AsyncMock()
    # Kiriman pertama: tidak ada yang dihapus
    deleted1 = await replace_previous_wo_messages(
        fake_bot,
        tmp_path,
        "WO069272106",
        [{"chat_id": -1002202217652, "message_id": 101}],
    )
    assert deleted1 == 0
    fake_bot.delete_message.assert_not_called()

    # Kiriman kedua untuk WONUM yang sama: pesan lama (101) otomatis dihapus
    deleted2 = await replace_previous_wo_messages(
        fake_bot,
        tmp_path,
        "WO069272106",
        [{"chat_id": -1002202217652, "message_id": 202}],
    )
    assert deleted2 == 1
    fake_bot.delete_message.assert_awaited_once_with(chat_id=-1002202217652, message_id=101)


def test_format_dispatch_caption_and_markup() -> None:
    from bot import format_dispatch_caption_and_markup

    raw = (
        "NO SC: DGPS261128103031345874681-AOi4261128103031812876ff0_116190712-914518116~2026112810410846563836~3~WSA\n"
        "WONUM: WO069308951\n"
        "NO INTERNET: 161502308344\n"
        "CUSTOMER NAME: Yordan Yusak\n"
        "CONTACT NUMBER: 081228103431\n"
        "ALAMAT: Jl. Sei Fatimah Nunukan\n"
        "ODP: ODP-NNK-FL/012\n"
        "KORDINAT: 4.111723, 117.62325"
    )
    html_cap, markup = format_dispatch_caption_and_markup(raw)
    assert "NO SC: <code>AOi4261128103031812876ff0</code>" in html_cap
    assert "<code>WO069308951</code>" in html_cap
    assert "+6281228103431" in html_cap
    assert 'href="https://wa.me/6281228103431"' in html_cap
    assert 'href="https://maps.google.com/?q=4.111723,117.62325"' in html_cap
    assert markup is not None
    buttons = [b for row in markup.inline_keyboard for b in row]
    assert any(b.url == "https://wa.me/6281228103431" for b in buttons)
    assert any(b.url == "https://maps.google.com/?q=4.111723,117.62325" for b in buttons)
    copy_btns = [b for b in buttons if b.copy_text is not None]
    assert len(copy_btns) == 1
    assert len(copy_btns[0].copy_text.text) <= 250


def test_extract_otp_from_hcm_message() -> None:
    from wfm_worker import extract_otp_from_message_text

    assert extract_otp_from_message_text("Kode OTP login FLOW Anda: 482910. Berlaku 3 menit.") == "482910"
    assert extract_otp_from_message_text("NIK 16830482 meminta OTP: 903112") == "903112"
    assert extract_otp_from_message_text("Token akses: 123456") == "123456"
    assert extract_otp_from_message_text("Pesan tanpa kode") == ""


def test_psb_daily_list_auto_record_and_redispatch(tmp_path) -> None:
    from datetime import timezone, timedelta
    from bot import format_psb_daily_list, record_psb_daily_dispatch, resolve_psb_tech_label

    wita = timezone(timedelta(hours=8))
    assert resolve_psb_tech_label(["ARIFIN - 16985859"], "", "") == "ARIFIN"
    assert resolve_psb_tech_label(["AHMAD SYAHRIZAL RAMADHANI - 16013401"], "", "") == "DHANI"
    assert resolve_psb_tech_label(["ANJELLO"], "", "") == "ANJELO"

    record_psb_daily_dispatch(tmp_path, wita, "ARIFIN", "WO069308951", "NANI SATRIANI", date_key="2026-11-17")
    txt1 = format_psb_daily_list(tmp_path, wita, date_key="2026-11-17")
    assert txt1.startswith("LIST PSB NNK SNY 17/11/2026\n\nARIFIN\n1. NANI SATRIANI\n2. ")
    assert "\n\nRISQI\n1. \n2. " in txt1
    assert "\n\nDHANI\n1. \n2. " in txt1
    assert "\n\nALIF\n1. \n2. " in txt1

    # Re-dispatch WONUM yang sama ke DHANI: otomatis pindah dari ARIFIN ke DHANI tanpa duplikat
    record_psb_daily_dispatch(tmp_path, wita, "DHANI", "WO069308951", "NANI SATRIANI", date_key="2026-11-17")
    txt2 = format_psb_daily_list(tmp_path, wita, date_key="2026-11-17")
    assert "ARIFIN\n1. \n2. " in txt2
    assert "DHANI\n1. NANI SATRIANI\n2. " in txt2


def test_parse_assurance_closed_message() -> None:
    from bot import parse_assurance_closed_message

    sample = (
        "LIST WO 🎯 A6NNK2 (OPEN)\n"
        "• OHI [Non SLA]\n"
        "  1. INC99999999 | 162500000001 | 28/11 01:00 | -\n\n"
        "LIST WO 🎯 A6NNK2 (CLOSED HARI INI)\n\n"
        "• OHI [Non SLA]\n"
        "  1. INC55411910 | 162505301549 | 28/11 02:42 | 28/11 09:02\n"
        "     ODP-NNK-FJ/033\n"
        "• SQM [Non SLA]\n"
        "  1. INC55400267 | 162505211749 | 27/11 20:05 | 28/11 11:21\n"
        "     ODP-NNK-FAG/046\n"
        "• PL-TSEL / INDIHOME\n"
        "  • Gold [12 Jam]\n"
        "    1. INC55397441 | 162505207255 | 27/11 17:28 | 28/11 10:50 | 👎\n"
        "       ODP-NNK-FM/059\n"
        "    2. INC55428957 | 162505210713 | 28/11 08:55 | 28/11 10:00 | 👍\n"
        "       ODP-NNK-FAF/021\n"
        "TOTAL CLOSED HARI INI : 4"
    )
    parsed = parse_assurance_closed_message(sample)
    assert parsed["reported_total"] == 4
    assert len(parsed["tickets"]) == 4
    assert len(parsed["categories"]["OHI [Non SLA]"]) == 1
    assert len(parsed["categories"]["SQM [Non SLA]"]) == 1
    gold = parsed["categories"]["PL-TSEL / INDIHOME — Gold [12 Jam]"]
    assert len(gold) == 2
    assert gold[0]["sla"] == "out" and gold[0]["odp"] == "ODP-NNK-FM/059"
    assert gold[1]["sla"] == "in" and gold[1]["odp"] == "ODP-NNK-FAF/021"


def test_extract_formatted_text_preserves_telegram_formatting() -> None:
    import datetime
    from telegram import Chat, Message, MessageEntity
    from bot import _extract_formatted_text

    chat = Chat(1, "private")
    now = datetime.datetime.now()

    # 1. Formatting native Telegram (bold, italic, underline, strikethrough, spoiler, code, blockquote, link)
    msg_fmt = Message(
        1,
        now,
        chat,
        text="Bold Italic Quote Link",
        entities=(
            MessageEntity("bold", 0, 4),
            MessageEntity("italic", 5, 6),
            MessageEntity("blockquote", 12, 5),
            MessageEntity("text_link", 18, 4, url="https://ading.web.id"),
        ),
    )
    extracted = _extract_formatted_text(msg_fmt)
    assert extracted == '<b>Bold</b> <i>Italic</i> <blockquote>Quote</blockquote> <a href="https://ading.web.id">Link</a>'

    # 2. Caption foto/dokumen dengan formatting Telegram
    msg_cap = Message(
        2,
        now,
        chat,
        caption="Penting {hari}",
        caption_entities=(MessageEntity("bold", 0, 7),),
    )
    assert _extract_formatted_text(msg_cap, is_caption=True) == "<b>Penting</b> {hari}"

    # 3. Manual HTML tetap berfungsi (tidak di-double escape)
    msg_manual_html = Message(3, now, chat, text="<b>Manual</b> <i>HTML</i>")
    assert _extract_formatted_text(msg_manual_html) == "<b>Manual</b> <i>HTML</i>"

    # 4. Command /schedule dengan formatting setelah pemisah '|'
    msg_cmd = Message(
        4,
        now,
        chat,
        text="/schedule +5m | Halo Dunia",
        entities=(
            MessageEntity("bot_command", 0, 9),
            MessageEntity("bold", 16, 4),
            MessageEntity("italic", 21, 5),
        ),
    )
    assert _extract_formatted_text(msg_cmd, after_separator="|") == "/schedule +5m | <b>Halo</b> <i>Dunia</i>"


def test_jobs_list_shows_message_preview_and_number() -> None:
    from bot import format_jobs_list_and_keyboard

    fake_scheduler = SimpleNamespace(get_jobs=lambda: [])
    jobs = [
        ScheduleJob(
            id="custom_20261123_1438",
            name="Custom (Setiap 2 jam)",
            trigger="interval",
            hours=2,
            chat_ids=[-100123],
            message="<b>JANGAN LUPA</b> update laporan PSB hari ini",
            division="provisioning",
        ),
        ScheduleJob(
            id="custom_20261201_1626",
            name="Custom (Setiap hari pukul 08:00 WITA)",
            trigger="cron",
            cron="0 8 * * *",
            chat_ids=[-100123],
            message="",
            photo="FILE_ID_FOTO",
            division="provisioning",
        ),
    ]
    text, markup = format_jobs_list_and_keyboard(fake_scheduler, jobs, division="provisioning")
    assert "1. ⚪ <b>Custom (Setiap 2 jam)</b>" in text
    assert "💬 <i>JANGAN LUPA update laporan PSB hari ini</i>" in text
    assert "2. ⚪ <b>Custom (Setiap hari pukul 08:00 WITA)</b>" in text
    assert "💬 <i>🖼️ Foto</i>" in text

    btn_texts = [btn.text for row in markup.inline_keyboard for btn in row]
    assert any(t.startswith("⚙️ #1 JANGAN LUPA") for t in btn_texts)
    assert any(t.startswith("⚙️ #2 🖼️ Foto") for t in btn_texts)


@pytest.mark.anyio
async def test_antispam_works_across_private_group_channel_username_and_retries(tmp_path) -> None:
    import asyncio
    from bot import replace_previous_wo_messages, send_self_preview_message
    from config import load_runtime_state

    cfg = BotConfig(bot_token="dummy", schedules_file=tmp_path / "schedules.json")

    # 1. Scheduled job ke teknisi pribadi, grup, channel ID, dan @username channel + retry delete saat transient error
    fake_bot = AsyncMock()
    msg_seq = iter(
        [
            SimpleNamespace(message_id=11, chat=SimpleNamespace(id=217411824)),
            SimpleNamespace(message_id=12, chat=SimpleNamespace(id=-4042906266)),
            SimpleNamespace(message_id=13, chat=SimpleNamespace(id=-1002202217652)),
            SimpleNamespace(message_id=14, chat=SimpleNamespace(id=-100999888777)),
            SimpleNamespace(message_id=21, chat=SimpleNamespace(id=217411824)),
            SimpleNamespace(message_id=22, chat=SimpleNamespace(id=-4042906266)),
            SimpleNamespace(message_id=23, chat=SimpleNamespace(id=-1002202217652)),
            SimpleNamespace(message_id=24, chat=SimpleNamespace(id=-100999888777)),
        ]
    )
    fake_bot.send_message.side_effect = lambda **kw: next(msg_seq)
    # Simulasikan delete pertama gagal sesaat lalu sukses di retry ke-2
    fake_bot.delete_message.side_effect = [
        TelegramError("Temporary timeout"),
        None,
        None,
        None,
        None,
    ]

    job = ScheduleJob(
        id="multi_1",
        name="Multi Target",
        trigger="interval",
        minutes=30,
        chat_ids=[217411824, -4042906266, -1002202217652, "@channel_teknisi"],
        message="Pengingat multi target",
        auto_delete_prev=True,
    )

    ok1, fail1 = await send_scheduled_message(fake_bot, job, config=cfg)
    assert (ok1, fail1) == (4, 0)
    ok2, fail2 = await send_scheduled_message(fake_bot, job, config=cfg)
    assert (ok2, fail2) == (4, 0)

    deleted_pairs = [(c.kwargs["chat_id"], c.kwargs["message_id"]) for c in fake_bot.delete_message.call_args_list]
    assert (217411824, 11) in deleted_pairs
    assert (-4042906266, 12) in deleted_pairs
    assert (-1002202217652, 13) in deleted_pairs
    assert (-100999888777, 14) in deleted_pairs

    # 2. Dua job berjalan paralel tidak boleh saling menimpa state.json
    bot_par = AsyncMock()
    par_ids = iter([SimpleNamespace(message_id=301), SimpleNamespace(message_id=401)])
    bot_par.send_message.side_effect = lambda **kw: next(par_ids)
    j_a = ScheduleJob(id="par_a", name="A", trigger="interval", minutes=10, chat_ids=[111], message="A")
    j_b = ScheduleJob(id="par_b", name="B", trigger="interval", minutes=10, chat_ids=[222], message="B")
    await asyncio.gather(
        send_scheduled_message(bot_par, j_a, config=cfg),
        send_scheduled_message(bot_par, j_b, config=cfg),
    )
    st = load_runtime_state(cfg.resolved_state_file)["last_messages"]
    assert st["par_a"]["111"] == 301
    assert st["par_b"]["222"] == 401

    # 3. replace_previous_wo_messages mendukung @username, private chat, grup, dan channel
    bot_wo = AsyncMock()
    d1 = await replace_previous_wo_messages(
        bot_wo,
        tmp_path,
        "WO999888",
        [{"chat_id": "@channel_teknisi", "message_id": 501}, {"chat_id": 217411824, "message_id": 502}],
    )
    assert d1 == 0
    d2 = await replace_previous_wo_messages(
        bot_wo,
        tmp_path,
        "WO999888",
        [{"chat_id": "@channel_teknisi", "message_id": 601}, {"chat_id": 217411824, "message_id": 602}],
    )
    assert d2 == 2
    wo_del = [(c.kwargs["chat_id"], c.kwargs["message_id"]) for c in bot_wo.delete_message.call_args_list]
    assert ("@channel_teknisi", 501) in wo_del
    assert (217411824, 502) in wo_del

    # 4. Preview ke diri sendiri (pribadi) juga auto-delete preview sebelumnya
    bot_prev = AsyncMock()
    bot_prev.send_message.side_effect = [SimpleNamespace(message_id=701), SimpleNamespace(message_id=702)]
    await send_self_preview_message(bot_prev, self_chat_id=217411824, message="Preview 1", config=cfg)
    await send_self_preview_message(bot_prev, self_chat_id=217411824, message="Preview 2", config=cfg)
    bot_prev.delete_message.assert_awaited_once_with(chat_id=217411824, message_id=701)


@pytest.mark.anyio
async def test_register_jobs_skips_expired_date_and_editdiv_callback_works(tmp_path) -> None:
    from telegram.error import BadRequest
    from bot import handle_menu_callback, register_jobs

    cfg = BotConfig(bot_token="dummy", admin_ids={217411824}, schedules_file=tmp_path / "schedules.json")
    added: list[str] = []
    fake_scheduler = SimpleNamespace(
        remove_all_jobs=lambda: added.clear(),
        add_job=lambda *a, **kw: added.append(kw["id"]),
        get_jobs=lambda: [],
    )
    past_job = ScheduleJob(id="exp_1", name="Expired", trigger="date", run_at="2020-01-01 08:00:00", chat_ids=[123], message="Lama")
    active_job = ScheduleJob(id="ok_1", name="Active", trigger="interval", minutes=60, chat_ids=[123], message="Aktif")

    count = register_jobs(fake_scheduler, None, [past_job, active_job], cfg)
    assert count == 1
    assert added == ["ok_1"]

    # Callback editdiv:<div_name>:<job_id> di luar ConversationHandler (setelah edit pesan/target/tag)
    save_schedules(cfg.schedules_file, [active_job])
    fake_query = SimpleNamespace(
        data="editdiv:provisioning:ok_1",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=None,
    )
    fake_update = SimpleNamespace(
        callback_query=fake_query,
        effective_user=SimpleNamespace(id=217411824),
        effective_chat=SimpleNamespace(id=217411824, type="private"),
    )
    fake_ctx = SimpleNamespace(
        bot_data={"config": cfg, "scheduler": fake_scheduler, "jobs": [active_job]},
        user_data={},
        bot=AsyncMock(),
    )
    await handle_menu_callback(fake_update, fake_ctx)
    assert active_job.division == "provisioning"
    fake_query.edit_message_text.assert_awaited_once()

    # Klik Refresh prov:psblist saat konten tidak berubah tidak boleh melempar BadRequest
    fake_query2 = SimpleNamespace(
        data="prov:psblist",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(side_effect=BadRequest("Message is not modified")),
        message=None,
    )
    fake_update2 = SimpleNamespace(
        callback_query=fake_query2,
        effective_user=SimpleNamespace(id=217411824),
        effective_chat=SimpleNamespace(id=217411824, type="private"),
    )
    await handle_menu_callback(fake_update2, fake_ctx)


def test_lensa_ont_helpers_and_provisioning_buttons() -> None:
    from bot import build_provisioning_menu_keyboard
    from lensa_worker import (
        format_ont_report_html,
        is_ibooster_device_found,
        is_reboot_success,
        normalize_internet_number,
    )

    assert normalize_internet_number("1625-1100-6691") == "162511006691"
    with pytest.raises(ValueError, match="Nomor internet tidak valid"):
        normalize_internet_number("123")

    assert is_ibooster_device_found("Berikut hasil pengukuran i-booster untuk nomor internet 162511006691.") is True
    assert is_ibooster_device_found("Maaf, sepertinya sistem tidak menemukan device yang diduduki nomor internet 161502308366.") is False
    assert is_reboot_success("Action Reboot : Berhasil") is True
    assert is_reboot_success("Action Reboot : Gagal") is False

    html_out = format_ont_report_html(
        {
            "ok": True,
            "found": True,
            "no_internet": "162511006691",
            "ukur_text": "CLID = GPON02\nONU Status : ONLINE",
            "reboot_text": "Action Reboot : Berhasil",
        },
        include_reboot=True,
    )
    assert "Restart ONT Selesai" in html_out
    assert "162511006691" in html_out
    assert "Action Reboot : Berhasil" in html_out
    assert "<pre>" not in html_out
    assert "<blockquote" not in html_out

    html_ukur = format_ont_report_html(
        {
            "ok": True,
            "found": True,
            "no_internet": "162511006691",
            "ukur_text": "Berikut hasil pengukuran i-booster untuk nomor internet 162511006691.\n\nCLID = GPON02\nONU Status : ONLINE",
        },
        include_reboot=False,
    )
    assert "<blockquote expandable>" in html_ukur
    assert "<pre>" not in html_ukur
    assert "Berikut hasil pengukuran" not in html_ukur

    prov_cbs = [btn.callback_data for row in build_provisioning_menu_keyboard().inline_keyboard for btn in row]
    assert "prov:ont:ukur" in prov_cbs
    assert "prov:ont:restart" not in prov_cbs


@pytest.mark.anyio
async def test_cmd_ukuront_and_restartont_enter_interactive_input_state() -> None:
    from bot import ONT_ASK_NUMBER, cmd_restartont, cmd_ukuront

    cfg = BotConfig(bot_token="dummy", admin_ids={217411824})
    msg = SimpleNamespace(reply_html=AsyncMock(), reply_text=AsyncMock())
    upd = SimpleNamespace(
        message=msg,
        effective_chat=SimpleNamespace(id=217411824),
        effective_user=SimpleNamespace(id=217411824),
    )
    ctx = SimpleNamespace(bot_data={"config": cfg}, user_data={}, args=[])

    state_u = await cmd_ukuront(upd, ctx)
    assert state_u == ONT_ASK_NUMBER
    assert ctx.user_data["ont_mode"] == "ukur"

    state_r = await cmd_restartont(upd, ctx)
    assert state_r == ONT_ASK_NUMBER
    assert ctx.user_data["ont_mode"] == "restart"


@pytest.mark.anyio
async def test_ops_assign_helpers_menus_and_otp_flow(tmp_path) -> None:
    from bot import (
        OPS_ASK_QUERY,
        _render_ops_picker_view,
        build_assurance_menu_keyboard,
        build_provisioning_menu_keyboard,
        cmd_assign,
    )
    from ops_worker import (
        OpsAssignWorker,
        extract_order_sto,
        format_ops_order_summary_html,
        generate_totp_code,
    )

    # RFC 6238 test vector (secret "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ" at t=59 -> 287082)
    assert generate_totp_code("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", for_time=59) == "287082"

    sample_order = {
        "Order Code": "WO069272106",
        "Work Zone": "NNK",
        "Customer Name": "Budi Santoso",
        "Status": "STARTED",
    }
    assert extract_order_sto(sample_order) == "NNK"
    summary_html = format_ops_order_summary_html("WO069272106", sample_order, "NNK")
    assert "WO069272106" in summary_html
    assert "NNK" in summary_html
    assert "Budi Santoso" in summary_html

    # Tombol Assign muncul di menu Provisioning & Assurance
    prov_cbs = [btn.callback_data for row in build_provisioning_menu_keyboard().inline_keyboard for btn in row]
    assur_cbs = [btn.callback_data for row in build_assurance_menu_keyboard().inline_keyboard for btn in row]
    assert "ops:assign:prov" in prov_cbs
    assert "ops:assign:assur" in assur_cbs

    # Picker teknisi & filter nama/NIK
    sess = {
        "query": "INC55411910",
        "order": sample_order,
        "sto": "NNK",
        "technicians": [
            {"value": "16985859", "label": "ARIFIN - 16985859"},
            {"value": "16013401", "label": "AHMAD SYAHRIZAL RAMADHANI - 16013401"},
        ],
        "filter": "arifin",
        "page": 0,
        "origin": "assur",
    }
    txt, kb = _render_ops_picker_view(sess)
    assert "1 cocok" in txt
    cbs = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "ops:pick:0" in cbs
    assert "ops:pick:1" not in cbs
    assert "ops:resetfilter" in cbs

    # /assign tanpa argumen langsung masuk state OPS_ASK_QUERY
    cfg = BotConfig(bot_token="dummy", admin_ids={217411824})
    upd = SimpleNamespace(
        message=SimpleNamespace(reply_html=AsyncMock(), reply_text=AsyncMock()),
        effective_chat=SimpleNamespace(id=217411824),
        effective_user=SimpleNamespace(id=217411824),
    )
    ctx = SimpleNamespace(bot_data={"config": cfg}, user_data={}, args=[])
    assert await cmd_assign(upd, ctx) == OPS_ASK_QUERY

    # submit_otp menerima 6 digit Google Authenticator
    worker = OpsAssignWorker(tmp_path)
    assert worker.submit_otp("12345") is False
    loop = __import__("asyncio").get_running_loop()
    worker._otp_future = loop.create_future()
    assert worker.submit_otp("123 456") is True
    assert worker._otp_future.result() == "123456"


def test_assurance_checklist_lists_open_and_separates_closed(tmp_path) -> None:
    from datetime import datetime, timedelta, timezone
    from bot import (
        _save_assurance_closing_cache,
        format_checklist_recap_text,
        parse_assurance_open_tickets,
        render_checklist_list_view,
        toggle_checklist_option,
    )

    wita = timezone(timedelta(hours=8))
    dkey = datetime.now(wita).strftime("%Y-%m-%d")

    combined = (
        "LIST WO 🎯 A6NNK04\n"
        "━━━━━━━━━━━━━━━━━━━━━\n\n"
        "• OHI [Non SLA]\n"
        "   1. INC99990001 | 162500000001 | 07/12 08:10\n"
        "      ODP-NNK-FAF/022\n\n"
        "• PL-TSEL / INDIHOME\n"
        "   • Gold [12 Jam]\n"
        "      1. INC99990002 | 162500000002 | 07/12 07:30 | 07/12 19:30 |\n"
        "         ODP-NNK-FAJ/056\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "⚠️ TIKET KENDALA (1 Tiket)\n"
        "━━━━━━━━━━━━━━━━━━━━━\n\n"
        "• K. PELANGGAN\n"
        "   1. INC55412104 | 162505200040 | 28/11 02:42\n"
        "      -\n"
        "      ↳ ⚠️ 🏠 Rumah Kosong 📸 (Oleh: M'an 04/12 11:13)\n"
    )
    open_list = parse_assurance_open_tickets(combined)
    assert [x["inc"] for x in open_list] == ["INC99990001", "INC99990002", "INC55412104"]
    assert open_list[0]["category"] == "OHI [Non SLA]"
    assert open_list[1]["category"] == "PL-TSEL / INDIHOME — Gold [12 Jam]"
    assert open_list[2]["category"] == "⚠️ TIKET KENDALA — K. PELANGGAN"
    assert parse_assurance_open_tickets(
        "LIST WO 🎯 A6NNK2 (CLOSED HARI INI)\n  1. INC55411910 | 162505301549\nTOTAL CLOSED HARI INI : 1"
    ) == []

    _save_assurance_closing_cache(
        tmp_path,
        dkey,
        {
            "summary_text": "summary",
            "detail_text": (
                "═══ NNK02 & NNK04 AREA 2 (1) ═══\n"
                "• OHI [Non SLA]\n"
                "  1. INC55411910 | 162505301549 | 07/12 07:00 | 07/12 08:30\n"
            ),
            "total_closed": 1,
            "areas_found": ["NNK02 & NNK04 AREA 2"],
            "open_tickets": [
                {"inc": "INC99990001", "inet": "162500000001", "area": "NNK02 & NNK04 AREA 2", "category": "OHI [Non SLA]"},
                {"inc": "INC99990002", "inet": "162500000002", "area": "NNK02 & NNK04 AREA 2", "category": "PL-TSEL / INDIHOME — Gold [12 Jam]"},
                {"inc": "INC55412104", "inet": "162505200040", "area": "NNK02 & NNK04 AREA 2", "category": "⚠️ TIKET KENDALA — K. PELANGGAN"},
            ],
            "fingerprint": "fp",
        },
    )

    # Tampilan Semua memisahkan Tiket Masuk (Open) dan Sudah Close serta mengelompokkan jenis tiket
    txt_all, kb_all = render_checklist_list_view(tmp_path, wita, "assurance", page=0, status_filter="all")
    assert "Masuk: <b>3</b>" in txt_all
    assert "Close: <b>1</b>" in txt_all
    assert "📥 TIKET MASUK (OPEN)" in txt_all
    assert "✅ SUDAH CLOSE" in txt_all
    assert "• <b>OHI [Non SLA]</b>" in txt_all
    assert "• <b>PL-TSEL / INDIHOME — Gold [12 Jam]</b>" in txt_all
    assert "• <b>⚠️ TIKET KENDALA — K. PELANGGAN</b>" in txt_all
    assert txt_all.index("INC99990001") < txt_all.index("INC55411910")

    # Tab Masuk hanya menampilkan tiket open
    txt_open, _ = render_checklist_list_view(tmp_path, wita, "assurance", page=0, status_filter="open")
    assert "INC99990001" in txt_open and "INC99990002" in txt_open and "INC55412104" in txt_open
    assert "INC55411910" not in txt_open

    # Tab Close hanya menampilkan tiket closed, dan toggle memakai _store_idx yang benar
    txt_closed, kb_closed = render_checklist_list_view(tmp_path, wita, "assurance", page=0, status_filter="closed")
    assert "INC55411910" in txt_closed
    assert "INC99990001" not in txt_closed
    cbs = [b.callback_data for row in kb_closed.inline_keyboard for b in row]
    dp_cb = next(cb for cb in cbs if cb.startswith("chk:ltog:assurance:0:") and ":done_progress:closed" in cb)
    real_idx = int(dp_cb.split(":")[4])
    toggled = toggle_checklist_option(tmp_path, wita, "assurance", real_idx, "done_progress")
    assert toggled is not None and toggled["order_id"] == "INC55411910" and toggled["done_progress"] is True

    # Rekap juga memisahkan Tiket Masuk / Open dan Tiket Sudah Close beserta jenis tiketnya
    recap = format_checklist_recap_text(tmp_path, wita, "assurance")
    assert "📥 TIKET MASUK / OPEN (3)" in recap
    assert "✅ TIKET SUDAH CLOSE (1)" in recap
    assert "• PL-TSEL / INDIHOME — Gold [12 Jam]" in recap
    assert "• ⚠️ TIKET KENDALA — K. PELANGGAN" in recap
    assert recap.index("INC99990001") < recap.index("INC55411910")


def test_ops_worker_add_wo_research_and_500_retry(tmp_path, monkeypatch) -> None:
    import asyncio
    import httpx
    from ops_worker import OpsAssignWorker

    async def _run() -> None:
        # 1. Simulasi INC tidak ada di list awal -> Add WO (dispatch_lookup_assurance) sukses -> test search ulang ketemu
        w = OpsAssignWorker(tmp_path)
        monkeypatch.setattr(w, "_ensure_authenticated", AsyncMock(return_value=None))
        monkeypatch.setattr(w, "_get_lensacore_session", AsyncMock(return_value=("sess_dummy", ["NNK"])))

        get_calls = {"n": 0}
        post_actions: list[dict] = []

        class FakeLCClient:
            def __init__(self, *a, **kw):
                self.headers = dict(kw.get("headers") or {})

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, params=None):
                get_calls["n"] += 1
                if get_calls["n"] == 1:
                    return httpx.Response(200, json={"widget": {"data": {"assurance_workorders": [], "workorders": [], "technicians": []}}})
                return httpx.Response(
                    200,
                    json={
                        "widget": {
                            "data": {
                                "assurance_workorders": [
                                    {"external_id": "INC55698758", "work_zone": "NNK", "status": "OPEN"}
                                ],
                                "workorders": [],
                                "technicians": [{"nik": "16983839", "name": "ARIFIN", "workzone": "NNK"}],
                            }
                        }
                    },
                )

            async def post(self, url, json=None):
                post_actions.append(dict(json or {}))
                return httpx.Response(200, json={"ok": True, "found": False})

        monkeypatch.setattr(httpx, "AsyncClient", FakeLCClient)
        res = await w.search_order("INC55698758")
        assert post_actions == [{"action": "dispatch_lookup_assurance", "inc": "INC55698758"}]
        assert get_calls["n"] == 2
        assert res["sto"] == "NNK"
        assert res["order"]["external_id"] == "INC55698758"
        assert res["order"]["_ops_kind"] == "asr"

        # 2. Simulasi fallback /api/reassign-manual/ff HTTP 500 sekali lalu 200 OK saat retry
        w2 = OpsAssignWorker(tmp_path)
        monkeypatch.setattr(w2, "_ensure_authenticated", AsyncMock(return_value=None))
        monkeypatch.setattr(w2, "_search_order_lensacore", AsyncMock(return_value=None))

        ff_calls = {"n": 0}

        class FakeOpsClient:
            cookies = httpx.Cookies()

            async def post(self, url, json=None, headers=None):
                if url == "/api/reassign-manual/ff":
                    ff_calls["n"] += 1
                    if ff_calls["n"] == 1:
                        return httpx.Response(500, text="Internal Server Error")
                    return httpx.Response(200, json={"Ticket ID": "INC55699373", "Work Zone": "TRK"})
                return httpx.Response(200, json=[{"value": "16983839", "label": "ARIFIN - 16983839"}])

        monkeypatch.setattr(w2, "_get_client", lambda: FakeOpsClient())
        res2 = await w2.search_order("INC55699373")
        assert ff_calls["n"] == 2
        assert res2["sto"] == "TRK"
        assert len(res2["technicians"]) == 1

    asyncio.run(_run())


def test_render_ops_addwo_view_matches_modal() -> None:
    from bot import _render_ops_addwo_view

    sess = {
        "query": "INC55700046",
        "origin": "assur",
        "add_wo_meta": {
            "kind": "assurance",
            "inc": "INC55700046",
            "status": "BACKEND",
            "reported_date": "2026-12-07 08:31",
            "booking_id": None,
            "current_chief": "16971642",
            "description": "162505215544 _ LOSS MERAH _ HVC Gold",
            "already_assigned": True,
            "found": False,
        },
    }
    txt, kb = _render_ops_addwo_view(sess)
    assert "Add WO — <code>INC55700046</code>" in txt
    assert "Status:</b> <code>BACKEND</code>" in txt
    assert "Current chief:</b> <code>16971642</code>" in txt
    assert "Already assigned to <b>16971642</b>" in txt
    cbs = [b.callback_data for row in kb.inline_keyboard for b in row]
    labels = [b.text for row in kb.inline_keyboard for b in row]
    assert "ops:addwo:pick" in cbs
    assert "ops:addwo:assur" in cbs
    assert any("Re-push / Pilih Teknisi" in l for l in labels)


def test_oss_fallback_only_triggers_in_add_wo_mode(tmp_path, monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace
    from bot import _spawn_ops_search_task
    from config import BotConfig
    from oss_worker import OssIncidentWorker

    async def _run() -> None:
        # 1. submit_otp
        ow = OssIncidentWorker(tmp_path)
        assert ow.submit_otp("12345") is False
        loop = asyncio.get_running_loop()
        ow._otp_future = loop.create_future()
        assert ow.submit_otp("654 321") is True
        assert ow._otp_future.result() == "654321"

        # 2. add_wo_mode=True + INC gagal -> panggil oss_worker -> retry add_wo_lookup sukses
        orig_sleep = asyncio.sleep

        async def _fast_sleep(_delay=0):
            await orig_sleep(0)

        monkeypatch.setattr(asyncio, "sleep", _fast_sleep)
        calls = {"lu": 0, "oss": 0}

        class FakeOpsWorker:
            async def add_wo_lookup(self, q, notify_cb=None, *, allowed_stos=None):
                calls["lu"] += 1
                if calls["lu"] == 1:
                    raise RuntimeError("Add WO 'INC55700046': INC tidak ditemukan")
                return {
                    "query": q,
                    "order": {"external_id": q, "_ops_kind": "asr", "work_zone": "NNK"},
                    "sto": "NNK",
                    "technicians": [{"value": "16983839", "label": "ARIFIN - 16983839 [NNK]"}],
                    "add_wo_meta": {
                        "kind": "assurance",
                        "inc": q,
                        "status": "BACKEND",
                        "reported_date": "2026-12-07 08:31",
                        "booking_id": None,
                        "current_chief": "",
                        "description": "TEST DESC",
                        "already_assigned": False,
                        "found": True,
                    },
                }

            async def search_order(self, q, notify_cb=None, *, allowed_stos=None):
                raise RuntimeError("not found")

        class FakeOssWorker:
            async def create_wo_for_incident(self, inc, notify_otp_cb=None, status_cb=None):
                calls["oss"] += 1
                return {"ok": True, "inc": inc, "message": "WO created"}

        cfg = BotConfig(bot_token="dummy", admin_ids={1}, schedules_file=tmp_path / "schedules.json")
        status_msg = SimpleNamespace(edit_text=AsyncMock())
        ctx = SimpleNamespace(
            bot_data={"config": cfg, "ops_worker": FakeOpsWorker(), "oss_worker": FakeOssWorker()},
            bot=SimpleNamespace(send_message=AsyncMock()),
        )

        _spawn_ops_search_task(ctx, 1, status_msg, "INC55700046", origin="assur", add_wo_mode=True)
        await asyncio.sleep(0)
        for _ in range(10):
            if status_msg.edit_text.await_count >= 3:
                break
            await asyncio.sleep(0)
        assert calls["oss"] == 1
        assert calls["lu"] == 2
        last_text = status_msg.edit_text.await_args_list[-1].args[0]
        assert "Add WO — <code>INC55700046</code>" in last_text

        # 3. add_wo_mode=False (Assign biasa) TIDAK memanggil oss_worker
        calls["oss"] = 0
        status_msg2 = SimpleNamespace(edit_text=AsyncMock())
        _spawn_ops_search_task(ctx, 1, status_msg2, "INC55700046", origin="assur", add_wo_mode=False)
        for _ in range(10):
            if status_msg2.edit_text.await_count >= 1:
                break
            await asyncio.sleep(0)
        assert calls["oss"] == 0

        # 4. Bridge queue: poll_next_bridge_job + submit_bridge_result
        ow2 = OssIncidentWorker(tmp_path)
        assert ow2.is_bridge_online() is False
        assert ow2.poll_next_bridge_job() is None
        assert ow2.is_bridge_online() is True

        async def _bridge_consumer() -> None:
            await orig_sleep(0)
            job = ow2.poll_next_bridge_job()
            assert job is not None and job["inc"] == "INC55704980"
            assert ow2.submit_bridge_result(job["job_id"], {"ok": True, "inc": job["inc"], "message": "WO OK"}) is True

        consumer_task = asyncio.create_task(_bridge_consumer())
        bridge_res = await ow2.create_wo_for_incident("INC55704980")
        await consumer_task
        assert bridge_res["ok"] is True and bridge_res["message"] == "WO OK"

    asyncio.run(_run())


@pytest.mark.anyio
async def test_main_menu_sweeps_previous_private_chat_messages_only(tmp_path) -> None:
    from bot import replace_previous_wo_messages

    # 1. Chat pribadi (chat_id > 0): sweep batch menghapus pesan sebelum /menu & Menu Utama terbaru
    bot_priv = AsyncMock()
    await replace_previous_wo_messages(
        bot_priv,
        tmp_path,
        "MAIN_MENU:217411824",
        [{"chat_id": 217411824, "message_id": 150}],
        preserve_message_ids=[149],
    )
    bot_priv.delete_messages.assert_awaited_once()
    call_kwargs = bot_priv.delete_messages.call_args.kwargs
    assert call_kwargs["chat_id"] == 217411824
    assert 148 in call_kwargs["message_ids"]
    assert 49 in call_kwargs["message_ids"]
    assert 149 not in call_kwargs["message_ids"]
    assert 150 not in call_kwargs["message_ids"]

    # 2. Chat grup (chat_id < 0): TIDAK boleh sweep batch agar pesan anggota grup tetap aman
    bot_grp = AsyncMock()
    await replace_previous_wo_messages(
        bot_grp,
        tmp_path,
        "MAIN_MENU:-100999888",
        [{"chat_id": -100999888, "message_id": 200}],
    )
    bot_grp.delete_messages.assert_not_called()


@pytest.mark.anyio
async def test_ading_group_auto_assign_triggers_only_with_sn_ont(tmp_path) -> None:
    from bot import (
        ADING_AUTO_ASSIGN_GROUP_ID,
        _ADING_AUTO_ASSIGN_DEDUP,
        _handle_ading_auto_assign,
        _match_ading_technician,
        parse_ading_group_update,
    )

    _ADING_AUTO_ASSIGN_DEDUP.clear()

    sample_done = (
        "DONE\n"
        "NO SC               : AOi42611300727444408c21c0\n"
        "NO WONUM            : WO069479002\n"
        "STO                 : NNK\n"
        "STATUS ORDER        : STARTWORK\n"
        "NO INTERNET         : 161502308363\n"
        "NAMA PELANGGAN      : FLENTIANA SOMA\n"
        "SN ONT              : ZTEGDF3AF928\n"
        "NAMA TIM            : DANI (NNK)\n"
        "STATUS              : DONE\n"
    )
    parsed = parse_ading_group_update(sample_done, entity_user_ids=[555001])
    assert parsed is not None
    assert parsed["queries"] == ["WO069479002", "AOi42611300727444408c21c0"]
    assert parsed["sn_ont"] == "ZTEGDF3AF928"
    assert parsed["sto"] == "NNK"
    assert parsed["nama_tim"] == "DANI (NNK)"

    # Tanpa SN ONT (masih "-") -> tidak boleh trigger
    sample_no_sn = sample_done.replace("ZTEGDF3AF928", "-")
    assert parse_ading_group_update(sample_no_sn) is None

    # Pencocokan teknisi: via entity_user_ids dan via daftar Lensa Ops (DANI -> AHMAD SYAHRIZAL RAMADHANI, bukan ADIOS RAMADANI)
    ops_techs = [
        {"value": "22990045", "label": "ADIOS RAMADANI - 22990045 [NNK/SNY/PROVISIONING]"},
        {"value": "991122", "label": "AHMAD SYAHRIZAL RAMADHANI - 991122 [NNK/PROVISIONING]"},
    ]
    nik_uid, _ = _match_ading_technician(
        "DANI (NNK)",
        [555001],
        {"555001": {"name": "Dani", "nik": "991122", "sto": "NNK", "division": "PROVISIONING"}},
        ops_techs,
        sto="NNK",
    )
    assert nik_uid == "991122"
    nik_ops, _ = _match_ading_technician("DANI (NNK)", [], {}, ops_techs, sto="NNK")
    assert nik_ops == "991122"

    # End-to-end _handle_ading_auto_assign: assign sekali, lalu dedup pada panggilan kedua
    cfg = BotConfig(bot_token="dummy", admin_ids={217411824}, schedules_file=tmp_path / "schedules.json")
    fake_worker = SimpleNamespace(
        search_order=AsyncMock(
            return_value={
                "query": "WO069479002",
                "order": {"wonum": "WO069479002", "chief": "000000"},
                "sto": "NNK",
                "technicians": ops_techs,
            }
        ),
        assign_order=AsyncMock(return_value={"response": "OK Assigned"}),
    )
    fake_bot = AsyncMock()
    fake_app = SimpleNamespace(
        bot=fake_bot,
        bot_data={"config": cfg, "ops_worker": fake_worker, "extra_admins": set()},
    )
    ok1 = await _handle_ading_auto_assign(fake_app, ADING_AUTO_ASSIGN_GROUP_ID, sample_done)
    assert ok1 is True
    fake_worker.search_order.assert_awaited_once()
    fake_worker.assign_order.assert_awaited_once()
    assert fake_worker.assign_order.call_args.args[1] == "991122"
    fake_bot.send_message.assert_awaited_once()

    # Panggilan kedua untuk order yang sama -> ter-dedup, tidak assign ulang
    ok2 = await _handle_ading_auto_assign(fake_app, ADING_AUTO_ASSIGN_GROUP_ID, sample_done)
    assert ok2 is False
    assert fake_worker.assign_order.await_count == 1

    # Grup lain -> diabaikan
    ok3 = await _handle_ading_auto_assign(fake_app, -100111222333, sample_done)
    assert ok3 is False


@pytest.mark.anyio
async def test_lensa_ont_auth_error_shows_change_password_and_updates_credentials(tmp_path, monkeypatch) -> None:
    import asyncio
    from telegram.ext import ConversationHandler
    from bot import ONT_SET_PASS, _spawn_ont_task, ont_setpass_receive, ont_setpass_start
    from lensa_worker import LensaOntWorker

    monkeypatch.setenv("LENSA_USER", "97123456")
    monkeypatch.setenv("LENSA_PASS", "oldpass")

    # 1. set_credentials menyimpan persisten ke lensa_credentials.json & dipakai _credentials()
    worker = LensaOntWorker(state_dir=tmp_path)
    u, p = worker.set_credentials("newpass123")
    assert (u, p) == ("97123456", "newpass123")
    worker2 = LensaOntWorker(state_dir=tmp_path)
    assert worker2._credentials()[:2] == ("97123456", "newpass123")

    # 2. Saat login Lensa-Chat terkunci, _spawn_ont_task menampilkan tombol Ganti Password I-Booster
    cfg = BotConfig(bot_token="dummy", admin_ids={217411824}, schedules_file=tmp_path / "schedules.json")
    failing_worker = SimpleNamespace(
        ukur_ont=AsyncMock(side_effect=RuntimeError("Login Lensa-Chat gagal: User anda sudah terkunci. Silahkan aktifkan kembali")),
    )
    status_msg = SimpleNamespace(edit_text=AsyncMock())
    ctx = SimpleNamespace(
        bot=AsyncMock(),
        bot_data={"config": cfg, "lensa_worker": failing_worker, "extra_admins": set()},
        user_data={},
    )
    _spawn_ont_task(ctx, 217411824, status_msg, "162505211098", do_reboot=False)
    for _ in range(20):
        if status_msg.edit_text.await_count >= 1:
            break
        await asyncio.sleep(0)
    assert status_msg.edit_text.await_count == 1
    markup = status_msg.edit_text.call_args.kwargs["reply_markup"]
    cbs = [btn.callback_data for row in markup.inline_keyboard for btn in row]
    assert "prov:ont:setpass:162505211098" in cbs

    # 3. Alur ont_setpass_start -> ont_setpass_receive menghapus pesan password & verifikasi login
    q = SimpleNamespace(
        data="prov:ont:setpass",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    upd_start = SimpleNamespace(
        callback_query=q,
        effective_user=SimpleNamespace(id=217411824),
        effective_chat=SimpleNamespace(id=217411824, type="private"),
    )
    st1 = await ont_setpass_start(upd_start, ctx)
    assert st1 == ONT_SET_PASS

    live_worker = LensaOntWorker(state_dir=tmp_path)
    live_worker.verify_login = AsyncMock(return_value="99887766")  # type: ignore[method-assign]
    ctx.bot_data["lensa_worker"] = live_worker
    sent_status = SimpleNamespace(edit_text=AsyncMock())
    ctx.bot.send_message = AsyncMock(return_value=sent_status)
    pwd_msg = SimpleNamespace(text="99887766|SecretBaru!", delete=AsyncMock())
    upd_recv = SimpleNamespace(
        message=pwd_msg,
        effective_user=SimpleNamespace(id=217411824),
        effective_chat=SimpleNamespace(id=217411824, type="private"),
    )
    st2 = await ont_setpass_receive(upd_recv, ctx)
    assert st2 == ConversationHandler.END
    pwd_msg.delete.assert_awaited_once()
    assert live_worker._credentials()[:2] == ("99887766", "SecretBaru!")
    sent_status.edit_text.assert_awaited_once()


@pytest.mark.anyio
async def test_lensa_worker_circuit_breaker_prevents_login_spam_lockout(tmp_path, monkeypatch) -> None:
    from lensa_worker import LensaOntWorker

    monkeypatch.setenv("LENSA_USER", "18920473")
    monkeypatch.setenv("LENSA_PASS", "wrongpass")

    fake_resp = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {"success": False, "message": "Password salah"},
    )
    fake_client = SimpleNamespace(post=AsyncMock(return_value=fake_resp))

    w1 = LensaOntWorker(state_dir=tmp_path)
    with pytest.raises(RuntimeError, match="Password salah"):
        await w1._login_and_resolve(fake_client)
    assert fake_client.post.await_count == 1

    # Percobaan otomatis kedua (dan bahkan setelah restart/instance baru) TIDAK boleh hit API /login lagi!
    w2 = LensaOntWorker(state_dir=tmp_path)
    with pytest.raises(RuntimeError, match="ditahan agar akun tidak terkunci"):
        await w2._login_and_resolve(fake_client)
    assert fake_client.post.await_count == 1

    # Setelah ganti password baru yang berbeda -> circuit breaker terbuka
    w2.set_credentials("PasswordBenarBaru")
    assert w2._blocked_cred_hash == ""


def test_ops_assign_history_records_ok_skip_and_fail_with_filters(tmp_path) -> None:
    from zoneinfo import ZoneInfo
    from bot import format_ops_assign_history_view, load_ops_assign_history, record_ops_assign_history

    tz = ZoneInfo("Asia/Makassar")
    record_ops_assign_history(tmp_path, tz, order="WO111", tech="ARIFIN - 16983839", nik="16983839", sto="NNK", status="ok", source="Manual", detail="OK")
    record_ops_assign_history(tmp_path, tz, order="WO222", tech="ANJELO MARTIN WEO", nik="16060723", sto="NNK", status="skip", source="Auto ADING", detail="Sudah ter-assign")
    record_ops_assign_history(tmp_path, tz, order="WO333", tech="DANI (NNK)", sto="NNK", status="fail", source="Auto ADING", detail="Order tidak ditemukan")

    items = load_ops_assign_history(tmp_path)
    assert len(items) == 3
    assert [x["status"] for x in items] == ["fail", "skip", "ok"]

    html_all, kb_all = format_ops_assign_history_view(tmp_path, filter_mode="all", origin="prov")
    assert "WO111" in html_all and "WO222" in html_all and "WO333" in html_all
    assert "Order tidak ditemukan" in html_all
    cbs = [btn.callback_data for row in kb_all.inline_keyboard for btn in row]
    assert "ops:history:prov:fail:0" in cbs

    html_fail, _ = format_ops_assign_history_view(tmp_path, filter_mode="fail", origin="prov")
    assert "WO333" in html_fail and "WO111" not in html_fail

    html_ok, _ = format_ops_assign_history_view(tmp_path, filter_mode="ok", origin="prov")
    assert "WO111" in html_ok and "WO222" in html_ok and "WO333" not in html_ok


@pytest.mark.anyio
async def test_tech_psb_rekap_parser_menu_and_gsheet_submit(tmp_path, monkeypatch) -> None:
    from zoneinfo import ZoneInfo
    from bot import build_tech_menu_keyboard
    from gsheet_psb import PSB_GSHEET_URL, parse_tech_psb_report, submit_tech_psb_to_gsheet

    # 1. Menu teknisi tetap ringkas (tanpa tombol Rekap PSB manual; auto-rekap jalan otomatis dari ADING)
    kb_prov = build_tech_menu_keyboard({"division": "PROVISIONING"})
    prov_cbs = [btn.callback_data for row in kb_prov.inline_keyboard for btn in row if btn.callback_data]
    assert "tech:rekap:start" not in prov_cbs

    kb_assur = build_tech_menu_keyboard({"division": "ASSURANCE"})
    assur_cbs = [btn.callback_data for row in kb_assur.inline_keyboard for btn in row if btn.callback_data]
    assert "tech:rekap:start" not in assur_cbs

    # 2. Parser mendukung paste ADING maupun format key-value ringkas
    rep1 = parse_tech_psb_report(
        "NO SC : AOi42612110947279947d7a10\n"
        "NO WONUM : WO070157169\n"
        "NAMA PELANGGAN : triyadi\n"
        "LABEL DC : T2X03QNEH71S\n"
        "QR ODP : T2X04RMR8KDK\n"
    )
    assert rep1["sc"] == "AOi42612110947279947d7a10"
    assert rep1["wonum"] == "WO070157169"
    assert rep1["tipe_order"] == "CREATE"
    assert rep1["nama_customer"] == "triyadi"
    assert rep1["qr_pelanggan"] == "T2X03QNEH71S"
    assert rep1["qr_odp"] == "T2X04RMR8KDK"

    rep_pda = parse_tech_psb_report("SC: PDAk4261208023731339218130\nWO: WO069975743\nNAMA: LIDYA")
    assert rep_pda["tipe_order"] == "PDA"

    # 3. Submit lokal & webhook (tanpa webhook -> tersimpan lokal rapi)
    monkeypatch.delenv("PSB_GSHEET_WEBHOOK_URL", raising=False)
    res = await submit_tech_psb_to_gsheet(
        tmp_path,
        ZoneInfo("Asia/Makassar"),
        nik="16060723",
        nama_teknisi="ANJELO MARTIN WEO",
        report=rep1,
    )
    assert res["ok"] is True
    assert res["synced"] is False
    assert (tmp_path / "tech_psb_rekap.json").exists()


@pytest.mark.anyio
async def test_ading_done_auto_sync_to_gsheet_nnk_sny_only(tmp_path, monkeypatch) -> None:
    from zoneinfo import ZoneInfo
    from gsheet_psb import parse_ading_done_for_gsheet, resolve_nnk_sny_technician, sync_ading_done_to_gsheet

    sample_done = (
        "DONE\n"
        "NO SC               : AOi4261130031835807fe3920\n"
        "NO WONUM            : WO069459357\n"
        "STO                 : NNK\n"
        "STATUS ORDER        : COMPWORK\n"
        "NAMA PELANGGAN      : SURASNI\n"
        "NAMA ODP            : ODP-NNK-FAJ/065\n"
        "SN ONT              : ZTEGDF3AF940\n"
        "LABEL DC            : T2X0363BMIS8\n"
        "NAMA TIM            : ANJELO (NNK)\n"
        "STATUS              : DONE\n"
    )
    p = parse_ading_done_for_gsheet(sample_done)
    assert p is not None
    assert p["wonum"] == "WO069459357"
    assert p["nama_customer"] == "SURASNI"
    assert p["qr_pelanggan"] == "T2X0363BMIS8"
    assert resolve_nnk_sny_technician(p["nama_tim"]) == ("16060723", "ANJELO MARTIN WEO")

    # Bukan STO NNK/SNY (misal MLN) -> diabaikan
    assert parse_ading_done_for_gsheet(sample_done.replace("STO                 : NNK", "STO                 : MLN")) is None
    # Status selain DONE (misal STARTWORK / KENDALA) tetap ikut terdata untuk NNK/SNY
    p_non_done = parse_ading_done_for_gsheet(
        sample_done.replace("DONE\n", "STARTWORK\n").replace("STATUS              : DONE", "STATUS              : STARTWORK")
    )
    assert p_non_done is not None and p_non_done["status"] == "STARTWORK"

    # Mock submit_tech_psb_to_gsheet -> dipanggil sekali, lalu ter-dedup pada panggilan kedua
    calls: list[dict] = []

    async def _fake_submit(state_dir, tz, *, nik, nama_teknisi, report):
        calls.append({"nik": nik, "nama": nama_teknisi, "report": report})
        return {"ok": True, "synced": True, "sheet": f"{nik} {nama_teknisi}", "tanggal": "2026-12-23", "message": "OK", "report": report}

    import gsheet_psb
    monkeypatch.setattr(gsheet_psb, "submit_tech_psb_to_gsheet", _fake_submit)
    r1 = await sync_ading_done_to_gsheet(tmp_path, ZoneInfo("Asia/Makassar"), sample_done)
    assert r1 is not None and r1["synced"] is True
    assert len(calls) == 1 and calls[0]["nik"] == "16060723"
    r2 = await sync_ading_done_to_gsheet(tmp_path, ZoneInfo("Asia/Makassar"), sample_done)
    assert r2 is None and len(calls) == 1

    # SC sama dengan WONUM berbeda: non-DONE masuk dulu, lalu saat DONE datang -> upgrade & non-DONE berikutnya di-skip
    from gsheet_psb import _order_dedup_key, _resolve_gsheet_date_range, _should_replace_order

    non_done_msg = (
        "STARTWORK\n"
        "NO SC               : AOk4261113082914213d01c40\n"
        "NO WONUM            : WO068376917\n"
        "STO                 : NNK\n"
        "NAMA PELANGGAN      : A AHMAD HIDAYAT\n"
        "NAMA TIM            : RISQI (NNK)\n"
        "STATUS              : STARTWORK\n"
    )
    done_msg = (
        "DONE\n"
        "NO SC               : AOk4261113082914213d01c40\n"
        "NO WONUM            : WO068376916\n"
        "STO                 : NNK\n"
        "NAMA PELANGGAN      : A AHMAD HIDAYAT\n"
        "LABEL DC            : T2X0I68EMQ9S\n"
        "NAMA TIM            : RISQI (NNK)\n"
        "STATUS              : DONE\n"
    )
    assert _order_dedup_key(parse_ading_done_for_gsheet(non_done_msg)) == "AOK4261113082914213D01C40"
    assert _order_dedup_key(parse_ading_done_for_gsheet(done_msg)) == "AOK4261113082914213D01C40"
    assert _should_replace_order({"is_done": False, "qr_pelanggan": "", "dt": "2026-11-13 10:00:00"}, {"is_done": True, "qr_pelanggan": "T2X", "dt": "2026-11-13 09:00:00"}) is True
    assert _should_replace_order({"is_done": True, "qr_pelanggan": "T2X", "dt": "2026-11-13 09:00:00"}, {"is_done": False, "qr_pelanggan": "", "dt": "2026-11-13 12:00:00"}) is False

    r_nd = await sync_ading_done_to_gsheet(tmp_path, ZoneInfo("Asia/Makassar"), non_done_msg)
    assert r_nd is not None and r_nd["is_done"] is False and len(calls) == 2
    # Non-DONE ulang pada SC sama -> skip
    assert await sync_ading_done_to_gsheet(tmp_path, ZoneInfo("Asia/Makassar"), non_done_msg) is None
    # DONE datang untuk SC sama (meski WONUM beda) -> boleh upgrade
    r_d = await sync_ading_done_to_gsheet(tmp_path, ZoneInfo("Asia/Makassar"), done_msg)
    assert r_d is not None and r_d["is_done"] is True and len(calls) == 3
    # Setelah DONE, non-DONE yang datang lagi -> skip
    assert await sync_ading_done_to_gsheet(tmp_path, ZoneInfo("Asia/Makassar"), non_done_msg) is None

    s_dt, e_dt, lbl = _resolve_gsheet_date_range(ZoneInfo("Asia/Makassar"), "2026-11-11..2026-12-23")
    assert s_dt.strftime("%Y-%m-%d") == "2026-11-11"
    assert e_dt.strftime("%Y-%m-%d") == "2026-12-24"
    assert lbl == "11/11/2026 - 23/12/2026"


@pytest.mark.anyio
async def test_service_credential_updates_and_menu(tmp_path, monkeypatch) -> None:
    import cred_store
    from bot import ONT_SET_PASS, build_autosender_menu_keyboard, ont_setpass_start
    from ops_worker import OpsAssignWorker
    from oss_worker import OssIncidentWorker
    from wfm_worker import WfmFlowWorker

    # Jangan sentuh .env asli saat unit test
    monkeypatch.setattr(cred_store, "_sync_dotenv_vars", lambda updates, env_path=None: None)
    monkeypatch.setenv("OPS_USER", "16830482")
    monkeypatch.setenv("OPS_PASS", "old_ops")
    monkeypatch.setenv("FLOW_USER", "16830482")
    monkeypatch.setenv("FLOW_PASS", "old_flow")
    monkeypatch.setenv("OSS_USER", "16830482")
    monkeypatch.setenv("OSS_PASS", "old_oss")

    # Menu Setting menampilkan tombol Password Login
    set_cbs = [btn.callback_data for row in build_autosender_menu_keyboard().inline_keyboard for btn in row]
    assert "cred:menu" in set_cbs

    ops_w = OpsAssignWorker(tmp_path)
    assert ops_w.set_credentials("new_ops_pass") == ("16830482", "new_ops_pass")
    assert ops_w._credentials()[:2] == ("16830482", "new_ops_pass")

    wfm_w = WfmFlowWorker(tmp_path)
    assert wfm_w.set_credentials("new_flow_pass", "16999999") == ("16999999", "new_flow_pass")
    assert WfmFlowWorker(tmp_path).flow_pass == "new_flow_pass"

    oss_w = OssIncidentWorker(tmp_path)
    assert oss_w.set_credentials("new_oss_pass") == ("16830482", "new_oss_pass")
    assert oss_w._credentials()[:2] == ("16830482", "new_oss_pass")

    # Entry point cred:menu & cred:set:ops berjalan tanpa error
    from bot import handle_menu_callback

    cfg = BotConfig(bot_token="dummy", admin_ids={217411824}, schedules_file=tmp_path / "schedules.json")
    q_menu = SimpleNamespace(data="cred:menu", answer=AsyncMock(), edit_message_text=AsyncMock(), message=None)
    upd_menu = SimpleNamespace(
        callback_query=q_menu,
        effective_user=SimpleNamespace(id=217411824),
        effective_chat=SimpleNamespace(id=217411824, type="private"),
    )
    ctx_menu = SimpleNamespace(bot_data={"config": cfg, "scheduler": None, "jobs": []}, user_data={}, bot=AsyncMock())
    await handle_menu_callback(upd_menu, ctx_menu)
    q_menu.edit_message_text.assert_awaited_once()

    q = SimpleNamespace(data="cred:set:ops", answer=AsyncMock(), edit_message_text=AsyncMock())
    upd = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=217411824))
    ctx = SimpleNamespace(bot_data={"config": cfg}, user_data={})
    st = await ont_setpass_start(upd, ctx)
    assert st == ONT_SET_PASS
    assert ctx.user_data["cred_target"] == "ops"


















