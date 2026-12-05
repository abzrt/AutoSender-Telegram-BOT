import asyncio
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

from otp_forwarder import (
    AutoOtpForwarder,
    extract_otp_from_bot_message,
    format_otp_forward_html,
    load_otp_config,
)


def test_extract_otp_matches_tech_and_bot_name() -> None:
    techs = {
        "1433434314": {"name": "ARIFIN", "nik": "16983839", "sto": "NNK", "division": "PROVISIONING"},
        "5488412744": {"name": "RA'AFIANSYAH", "nik": "16995123", "sto": "NNK", "division": "ASSURANCE"},
    }
    parsed = extract_otp_from_bot_message(
        "Halo ARIFIN (16983839), kode OTP login Anda adalah 482910. Berlaku 3 menit.",
        bot_name="HCM Telkom Akses",
        bot_username="HCMTelkomAksesBot",
        techs_map=techs,
    )
    assert parsed is not None
    assert parsed["code"] == "482910"
    assert parsed["bot_label"] == "HCM Telkom Akses (@HCMTelkomAksesBot)"
    assert parsed["tech_uid"] == "1433434314"
    assert parsed["tech_name"] == "ARIFIN"
    assert parsed["tech_nik"] == "16983839"

    # Pesan biasa tanpa kata kunci OTP harus diabaikan
    assert extract_otp_from_bot_message("Laporan harian selesai 123456", bot_name="InfoBot") is None

    html_txt, kb = format_otp_forward_html(parsed, "08:30:00 WITA")
    assert "482910" in html_txt
    assert "HCM Telkom Akses" in html_txt
    assert "ARIFIN" in html_txt
    assert kb.inline_keyboard[0][0].copy_text.text == "482910"


def test_auto_otp_forwarder_sends_and_dedups(tmp_path) -> None:
    bot_mock = MagicMock()
    bot_mock.send_message = AsyncMock()
    techs = {"1433434314": {"name": "ARIFIN", "nik": "16983839", "sto": "NNK", "division": "PROVISIONING"}}
    fwd = AutoOtpForwarder(
        state_dir=tmp_path,
        tz=ZoneInfo("Asia/Makassar"),
        bot=bot_mock,
        get_admin_ids=lambda: {999},
        get_tech_users=lambda: techs,
    )
    parsed = extract_otp_from_bot_message(
        "Kode verifikasi Anda: 918273 untuk NIK 16983839",
        bot_name="Lensa OTP",
        bot_username="LensaOtpBot",
        techs_map=techs,
    )
    assert parsed is not None

    sent1 = asyncio.run(fwd._handle_parsed(parsed))
    # Terkirim ke DM teknisi (1433434314) + Admin (999)
    assert sent1 == 2
    assert bot_mock.send_message.await_count == 2
    # Deduplikasi dalam 30 detik tidak kirim ulang
    sent2 = asyncio.run(fwd._handle_parsed(parsed))
    assert sent2 == 0
    cfg = load_otp_config(tmp_path)
    assert len(cfg["recent"]) == 1
    assert cfg["recent"][0]["code"] == "918273"


def test_dns_bot_lensa_otp_broadcasts_to_registered_techs(tmp_path) -> None:
    bot_mock = MagicMock()
    bot_mock.send_message = AsyncMock()
    techs = {
        "1433434314": {"name": "ARIFIN", "nik": "16983839", "sto": "NNK", "division": "PROVISIONING"},
        "5488412744": {"name": "RA'AFIANSYAH", "nik": "16995123", "sto": "NNK", "division": "ASSURANCE"},
    }
    fwd = AutoOtpForwarder(
        state_dir=tmp_path,
        tz=ZoneInfo("Asia/Makassar"),
        bot=bot_mock,
        get_admin_ids=lambda: {999},
        get_tech_users=lambda: techs,
    )
    msg = (
        "LENSA - Jangan berikan kode ini kepada siapapun.\n"
        "Kode Verifikasi untuk login LENSA Anda adalah 424424"
    )
    parsed = extract_otp_from_bot_message(
        msg,
        bot_name="DNS Bot",
        bot_username="d_n_s_bot",
        techs_map=techs,
    )
    assert parsed is not None
    assert parsed["code"] == "424424"
    assert parsed["app_name"] == "LENSA"
    assert parsed["bot_username"] == "@d_n_s_bot"

    html_txt, kb = format_otp_forward_html(parsed, "08:52:00 WITA")
    assert "LENSA" in html_txt
    assert "424424" in html_txt
    assert "@d_n_s_bot" in html_txt
    assert kb.inline_keyboard[0][0].copy_text.text == "424424"

    # Tanpa NIK/nama teknisi -> hanya kirim ke Admin (tidak broadcast ke teknisi lain)
    sent = asyncio.run(fwd._handle_parsed(parsed))
    assert sent == 1
    sent_chat_ids = {call.kwargs["chat_id"] for call in bot_mock.send_message.call_args_list}
    assert sent_chat_ids == {999}


def test_per_technician_session_attributes_owner_and_forwards_to_admin(tmp_path) -> None:
    bot_mock = MagicMock()
    bot_mock.send_message = AsyncMock()
    techs = {
        "1433434314": {"name": "ANJELO MARTIN WEO", "nik": "16060723", "sto": "NNK", "division": "PROVISIONING"},
    }
    fwd = AutoOtpForwarder(
        state_dir=tmp_path,
        tz=ZoneInfo("Asia/Makassar"),
        bot=bot_mock,
        get_admin_ids=lambda: {217411824},
        get_tech_users=lambda: techs,
    )
    msg = (
        "LENSA - Jangan berikan kode ini kepada siapapun.\n"
        "Kode Verifikasi untuk login LENSA Anda adalah 778899"
    )
    parsed = extract_otp_from_bot_message(
        msg,
        bot_name="DNS Bot",
        bot_username="d_n_s_bot",
        techs_map=techs,
    )
    assert parsed is not None
    # Masuk dari sesi milik Anjelo (owner_uid="1433434314") -> kirim ke Anjelo (pemilik NIK) + Admin
    sent = asyncio.run(fwd._handle_parsed(parsed, owner_uid="1433434314"))
    assert sent == 2
    assert parsed["tech_name"] == "ANJELO MARTIN WEO"
    assert parsed["tech_nik"] == "16060723"
    sent_ids = {c.kwargs["chat_id"] for c in bot_mock.send_message.call_args_list}
    assert sent_ids == {1433434314, 217411824}
    call_kwargs = bot_mock.send_message.call_args.kwargs
    assert "ANJELO MARTIN WEO" in call_kwargs["text"]
    assert "778899" in call_kwargs["text"]
