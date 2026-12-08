from datetime import datetime
import io
from zoneinfo import ZoneInfo

from openpyxl import load_workbook

from provi_rekap import (
    PSB_PROVI_HEADERS,
    REKAP_PSB_HEADERS,
    build_provi_rekap_xlsx,
    merge_pt1_and_sonic,
    parse_pt_satu_message,
    parse_sonic_valins_message,
)

PT1_SAMPLE = """📬 TASK ASSIGNED BARU 📬
   ◾ AO/SC | WO: AOi4261031033657382d2e920 | WO067574152
   ◾ Teknisi: ANJELO (16060723)
   ◾ Nama Pelanggan: WIDYA KASIH PERTIWI
   ◾ Id Pelanggan : 161502308019
   ◾ ODP: ODP-NNK-FX/048
   ◾ Package: 100 Mbps Internet
   ◾ Alamat: Jalan Ujang dewa gang damai Jalan Ujang Dewa Kabupaten Nunukan 77482
   ◾ No HP: 628135586031
   🗓️ Booking Date: -
   📆 Status Booking: -
   Koordinat: 4.079402, 117.705372
   📝 Catatan: -
   🕵️ Assigned By: AHMAD PAIDI"""

SONIC_SAMPLE = """Valins ID: 36431237
Teknisi: ? - ? (?)
Time: 2026-11-02 09:34:39
Type Valins: valins apk
Summary ODP: ODP-NNK-FX/048
Panel: PANEL01
IP OLT: 172.20.163.21
Slot: 1
Port: 3

port_odp|onu_id|onu_sn|sip1|sip2|no_hsi|sid|onu_rx_before|onu_rx_affter
1|NONE||
8|BT||

ODP Power Checking: 
ONU SN: 48575443296998BB
ONU RX LEVEL: -22.68

QR-Code ODP
T2X0I7XF81NX
QR-Code Dropcore
1. 
8. T2X0I7XF81NX
9. 

-----------------------------
STATUS  | <1 | <3 | <6 | >=6 """


def test_parse_merge_and_export_provi_rekap_xlsx() -> None:
    tz = ZoneInfo("Asia/Makassar")
    pt_dt = datetime(2026, 11, 2, 8, 0, tzinfo=tz)
    sonic_dt = datetime(2026, 11, 2, 9, 35, tzinfo=tz)

    pt = parse_pt_satu_message(PT1_SAMPLE, pt_dt)
    assert pt is not None
    assert pt["wonum"] == "WO067574152"
    assert pt["no_order"] == "AOi4261031033657382d2e920"
    assert pt["nama_teknisi"] == "ANJELO"
    assert pt["nik"] == "16060723"
    assert pt["sto"] == "NNK"
    assert pt["no_internet"] == "161502308019"

    sonic = parse_sonic_valins_message(SONIC_SAMPLE, sonic_dt)
    assert sonic is not None
    assert sonic["odp"] == "ODP-NNK-FX/048"
    assert sonic["onu_sn"] == "48575443296998BB"
    assert sonic["qr_odp"] == "T2X0I7XF81NX"
    assert sonic["dropcore_by_port"]["8"] == "T2X0I7XF81NX"

    merged = merge_pt1_and_sonic([pt], [sonic])
    assert len(merged) == 1
    row = merged[0]
    assert row["onu_sn"] == "48575443296998BB"
    assert row["qr_odp"] == "T2X0I7XF81NX"
    assert row["qr_pelanggan"] == "T2X0I7XF81NX"
    assert row["tanggal_pi"] == "02/11/2026"
    assert row["status"] == ""

    xlsx_bytes = build_provi_rekap_xlsx(merged, period_title="November 2026")
    wb = load_workbook(io.BytesIO(xlsx_bytes))
    assert wb.sheetnames == ["PSB PROVI", "REKAP PSB", "REKAP HARIAN"]

    ws = wb["PSB PROVI"]
    headers = [ws.cell(row=2, column=i).value for i in range(1, len(PSB_PROVI_HEADERS) + 1)]
    assert headers == PSB_PROVI_HEADERS
    assert ws.cell(row=3, column=6).value == "WO067574152"
    assert ws.cell(row=3, column=11).value == "48575443296998BB"
    assert ws.cell(row=3, column=17).value == "T2X0I7XF81NX"
    assert ws.auto_filter.ref == "A2:Q3"
    assert len(ws.data_validations.dataValidation) == 1
    assert "OGP,SURVEY,IKR OKE" in str(ws.data_validations.dataValidation[0].formula1)

    ws_r = wb["REKAP PSB"]
    r_headers = [ws_r.cell(row=1, column=i).value for i in range(1, len(REKAP_PSB_HEADERS) + 1)]
    assert r_headers == REKAP_PSB_HEADERS
    assert ws_r.cell(row=2, column=1).value == "ANJELO"
    assert ws_r.cell(row=2, column=5).value == 1


def test_sender_name_multi_message_merge_and_blank_missing() -> None:
    tz = ZoneInfo("Asia/Makassar")
    t1 = datetime(2026, 11, 5, 9, 0, tzinfo=tz)
    t2 = datetime(2026, 11, 5, 10, 0, tzinfo=tz)

    # Pesan 1 dikirim langsung teknisi tanpa baris 'Teknisi:'
    m1 = parse_pt_satu_message(
        "WO069999999\nNama Pelanggan: SITI AMINAH\nODP: ODP-NNK-FX/010",
        t1,
        sender_id="1433434314",
        sender_name="Arifin",
        sender_is_bot=False,
    )
    # Pesan 2 follow-up untuk WO sama yang melengkapi SN & Status
    m2 = parse_pt_satu_message(
        "WO069999999\nONU SN: ZTEG12345678\nStatus: PS",
        t2,
        sender_id="1433434314",
        sender_name="Arifin",
        sender_is_bot=False,
    )
    assert m1 is not None and m2 is not None
    merged = merge_pt1_and_sonic(
        [m1, m2],
        [],
        uid_lookup={"1433434314": {"name": "ARIFIN", "nik": "16983839"}},
    )
    assert len(merged) == 1
    r = merged[0]
    assert r["nama_teknisi"] == "ARIFIN"
    assert r["nik"] == "16983839"
    assert r["onu_sn"] == "ZTEG12345678"
    assert r["status"] == "PS"
    # Kolom yang tidak ketemu dibiarkan kosong
    assert r["qr_odp"] == ""
    assert r["qr_pelanggan"] == ""
    assert r["paket"] == ""


def test_async_reply_and_valins_different_time_matching() -> None:
    tz = ZoneInfo("Asia/Makassar")
    # Pesan 1: TASK ASSIGNED di PT 1 (msg_id=500)
    m1 = parse_pt_satu_message(PT1_SAMPLE, datetime(2026, 11, 2, 10, 35, tzinfo=tz), msg_id=500)
    # Pesan 2: Reply teknisi 2 jam kemudian TANPA mengulang WO, hanya SN + Valins ID + OLT
    m2 = parse_pt_satu_message(
        "48575443296998BB\nValins ID: 36431237\nSummary ODP: ODP-NNK-FX/048\nIP OLT: 172.20.163.21\nSlot: 1\nPort: 3",
        datetime(2026, 11, 2, 12, 40, tzinfo=tz),
        msg_id=501,
        reply_to_msg_id=500,
    )
    # Pesan SONIC dikirim 1 hari sebelumnya (waktu tidak bersamaan)
    s_early = parse_sonic_valins_message(SONIC_SAMPLE, datetime(2026, 11, 1, 9, 34, tzinfo=tz))
    assert m1 is not None and m2 is not None and s_early is not None

    merged = merge_pt1_and_sonic([m1, m2], [s_early])
    assert len(merged) == 1
    r = merged[0]
    assert r["wonum"] == "WO067574152"
    assert r["onu_sn"] == "48575443296998BB"
    assert r["qr_odp"] == "T2X0I7XF81NX"
    assert r["qr_pelanggan"] == "T2X0I7XF81NX"


def test_new_wo_replying_to_another_wo_keeps_own_row() -> None:
    tz = ZoneInfo("Asia/Makassar")
    m1 = parse_pt_satu_message(PT1_SAMPLE, datetime(2026, 11, 2, 10, 35, tzinfo=tz), msg_id=500)
    m2_text = (
        "📬 TASK ASSIGNED BARU 📬\n"
        "◾ AO/SC | WO: AOi4261101080815950b90b20 | WO067594084\n"
        "◾ Teknisi: ARIFIN (16983839)\n"
        "◾ Nama Pelanggan: MARKUS\n"
        "◾ Id Pelanggan : 161502308022\n"
        "◾ ODP: ODP-NNK-FAG/022\n"
        "◾ Package: 150 Mbps Internet\n"
    )
    # Dikirim sebagai reply ke msg_id=500 (atau topic yang sama), harus tetap jadi baris sendiri!
    m2 = parse_pt_satu_message(m2_text, datetime(2026, 11, 2, 11, 52, tzinfo=tz), msg_id=505, reply_to_msg_id=500)
    assert m1 is not None and m2 is not None
    merged = merge_pt1_and_sonic([m1, m2], [])
    assert len(merged) == 2
    assert {r["wonum"] for r in merged} == {"WO067574152", "WO067594084"}
    assert {r["no_order"] for r in merged} == {"AOi4261031033657382d2e920", "AOi4261101080815950b90b20"}


def test_filter_only_7_allowed_provi_technicians() -> None:
    tz = ZoneInfo("Asia/Makassar")
    ok_msg = parse_pt_satu_message(
        "WO069111111\nNama Pelanggan: BUDI",
        datetime(2026, 11, 10, 9, 0, tzinfo=tz),
        sender_id="6122512096",  # ANDI MUHAMMAD RAJAB (SNY)
        sender_name="Rajab",
    )
    other_msg = parse_pt_satu_message(
        "WO069222222\nTeknisi: TEKNISI LAIN (99999999)\nNama Pelanggan: ORANG LAIN",
        datetime(2026, 11, 10, 9, 5, tzinfo=tz),
        sender_id="1111111111",
        sender_name="Orang Lain",
    )
    assert ok_msg is not None and other_msg is not None
    merged = merge_pt1_and_sonic([ok_msg, other_msg], [])
    assert len(merged) == 1
    assert merged[0]["wonum"] == "WO069111111"
    assert merged[0]["nik"] == "16961127"
    assert merged[0]["nama_teknisi"] == "ANDI MUHAMMAD RAJAB"
    assert merged[0]["sto"] == "SNY"


def test_four_step_qr_odp_and_dropcore_via_sonic_valins_id() -> None:
    """Simulasi persis 4 SS: TEAM PT 1 (SS1) -> SONIC (SS2: Valins ID) -> TEAM PT 1 (SS3+SS4: QR ODP & Dropcore) -> Sheet."""
    tz = ZoneInfo("Asia/Makassar")
    t1 = datetime(2026, 10, 31, 13, 18, tzinfo=tz)
    t2 = datetime(2026, 11, 2, 10, 37, tzinfo=tz)
    t3 = datetime(2026, 11, 2, 9, 35, tzinfo=tz)

    # SS1: TASK ASSIGNED di TEAM PT 1 NUNUKAN
    pt1 = parse_pt_satu_message(PT1_SAMPLE, t1)
    assert pt1 is not None

    # SS2: Ringkasan order di SONIC PT.1 NUNUKAN (berisi AO/WO/Nama/Id Pelanggan + Valins ID, TANPA QR)
    sonic_summary_txt = """DGPS261031153657012360456-AOi4261031033657382d2e920
WO067574152
◾ Teknisi: ANJELO (16060723)
◾ Nama Pelanggan: WIDYA KASIH PERTIWI
◾ Id Pelanggan : 161502308019

48575443296998BB

Valins ID: 36431237
Summary ODP: ODP-NNK-FX/048
Panel: PANEL01
IP OLT: 172.20.163.21
Slot: 1
Port: 3
@embu_mamo_SK"""
    sonic_bridge = parse_sonic_valins_message(sonic_summary_txt, t2)
    assert sonic_bridge is not None
    assert sonic_bridge["valins_id"] == "36431237"
    assert sonic_bridge["wonum"] == "WO067574152"
    assert sonic_bridge["no_order"] == "AOi4261031033657382d2e920"
    assert sonic_bridge["no_internet"] == "161502308019"
    assert sonic_bridge["onu_sn"] == "48575443296998BB"
    assert sonic_bridge["qr_odp"] == ""

    # SS3 + SS4: Teks Valins APK lengkap di TEAM PT 1 NUNUKAN dengan Valins ID: 36431237
    pt1_valins_full = parse_sonic_valins_message(SONIC_SAMPLE, t3)
    assert pt1_valins_full is not None

    # Pengalih: Valins ID lain pada ODP yang sama dengan QR berbeda -> TIDAK boleh salah pilih!
    decoy_txt = SONIC_SAMPLE.replace("36431237", "99999999").replace("T2X0I7XF81NX", "WRONGQR99999").replace("48575443296998BB", "0000000000000000")
    decoy_valins = parse_sonic_valins_message(decoy_txt, datetime(2026, 10, 31, 13, 20, tzinfo=tz))
    assert decoy_valins is not None

    merged = merge_pt1_and_sonic([pt1], [sonic_bridge, pt1_valins_full, decoy_valins])
    assert len(merged) == 1
    row = merged[0]
    assert row["onu_sn"] == "48575443296998BB"
    assert row["qr_odp"] == "T2X0I7XF81NX"
    assert row["qr_pelanggan"] == "T2X0I7XF81NX"

    xlsx_bytes = build_provi_rekap_xlsx(merged, period_title="Oktober 2026")
    wb = load_workbook(io.BytesIO(xlsx_bytes))
    ws = wb["PSB PROVI"]
    assert ws.cell(row=3, column=16).value == "T2X0I7XF81NX"  # QR PELANGGAN
    assert ws.cell(row=3, column=17).value == "T2X0I7XF81NX"  # QR ODP


def test_valins_id_with_pipe_odp_and_mention_in_tech() -> None:
    """Pastikan format 'Valins ID: 36432873 | ODP-NNK-FF/052' dan '@username' di baris Teknisi tetap cocok ke QR ODP & Dropcore."""
    tz = ZoneInfo("Asia/Makassar")
    t1 = datetime(2026, 11, 2, 13, 27, tzinfo=tz)
    t2 = datetime(2026, 11, 2, 13, 33, tzinfo=tz)
    t3 = datetime(2026, 11, 2, 13, 26, tzinfo=tz)

    sonic_txt = """DGPS261101144654591268761-AOi4261101024654920746880 | WO067616298
◾️ Teknisi: MUHAMMAD RIZQI (16040678) @Modaryadekyaa 
◾️ Nama Pelanggan: Sulastri nur andini
◾️ Id Pelanggan : 161502308210
======
PAMASUKA/KALIMANTAN/DISTRICT TARAKAN/STO NUNUKAN (NNK)/GPON  GPON01-D6-NNK-4  172.20.163.5  AN5116-06B  5  8  HG260  HWTC296d3abb      HWTC  HG8145V5

Valins ID: 36432873 | ODP-NNK-FF/052"""

    pt1_valins_txt = """Valins ID: 36432873
Time: 2026-11-02 11:04:21
Summary ODP: ODP-NNK-FF/052
Panel: PANEL01
IP OLT: 172.20.163.5
Slot: 5
Port: 8

QR-Code ODP
T2X0F2HYDLAM
QR-Code Dropcore
1. T2X0F2HYDLAM
2.

ODP Power Checking:
ONU SN: 48575443296D3ABB"""

    pt1 = parse_pt_satu_message(sonic_txt, t1)
    assert pt1 is not None
    assert pt1["nik"] == "16040678"
    assert pt1["nama_teknisi"] == "MUHAMMAD RIZQI"
    assert pt1["_valins_id"] == "36432873"
    assert pt1["_odp"] == "ODP-NNK-FF/052"

    sonic = parse_sonic_valins_message(sonic_txt, t2)
    assert sonic is not None
    assert sonic["valins_id"] == "36432873"
    assert sonic["odp"] == "ODP-NNK-FF/052"
    assert sonic["onu_sn"] == "HWTC296D3ABB"

    valins_full = parse_sonic_valins_message(pt1_valins_txt, t3)
    assert valins_full is not None

    merged = merge_pt1_and_sonic([pt1], [sonic, valins_full])
    assert len(merged) == 1
    assert merged[0]["qr_odp"] == "T2X0F2HYDLAM"
    assert merged[0]["qr_pelanggan"] == "T2X0F2HYDLAM"


def test_ao_dedup_multi_valins_and_ascii_hex_sn() -> None:
    """Pastikan pesan AO saja + AO|WO menyatu jadi 1 baris, multi-Valins ID memilih yang ber-QR, dan HWTC <-> 48575443 cocok."""
    tz = ZoneInfo("Asia/Makassar")
    m_ao_only = parse_pt_satu_message(
        "AOk4261104041809036f5ee50\nTeknisi: ALIF JUNAIDI (16031793)\nHWTC29657FBB\nValins ID: 36450561 | ODP-NNK-FJ/064",
        datetime(2026, 11, 3, 8, 8, tzinfo=tz),
    )
    m_ao_wo = parse_pt_satu_message(
        "AO/SC | WO: AOk4261104041809036f5ee50 | WO067851269\nTeknisi: ALIF JUNAIDI (16031793)\nNama Pelanggan: ASRUL\nId Pelanggan: 162511006509\nODP: ODP-NNK-FJ/064",
        datetime(2026, 11, 3, 8, 36, tzinfo=tz),
    )
    s_new = parse_sonic_valins_message(
        "DGPS-AOk4261104041809036f5ee50 | WO067851269\nValins ID: 36450858 | ODP-NNK-FJ/064",
        datetime(2026, 11, 3, 8, 54, tzinfo=tz),
    )
    v_full = parse_sonic_valins_message(
        "Valins ID: 36450858\nSummary ODP: ODP-NNK-FJ/064\nQR-Code ODP\n-\nQR-Code Dropcore\n1. T2X05NO2AHLN\nONU SN: 4857544329657FBB",
        datetime(2026, 11, 3, 8, 36, tzinfo=tz),
    )
    assert m_ao_only and m_ao_wo and s_new and v_full
    merged = merge_pt1_and_sonic([m_ao_only, m_ao_wo], [s_new, v_full])
    assert len(merged) == 1
    assert merged[0]["no_order"] == "AOk4261104041809036f5ee50"
    assert merged[0]["wonum"] == "WO067851269"
    assert merged[0]["qr_pelanggan"] == "T2X05NO2AHLN"
    assert merged[0]["qr_odp"] == ""


def test_parse_custom_rekap_range() -> None:
    import pytest
    from provi_rekap import parse_custom_rekap_range

    assert parse_custom_rekap_range("01/11/2026 - 15/11/2026") == "2026-11-01..2026-11-15"
    assert parse_custom_rekap_range("15-11-2026 s/d 01-11-2026") == "2026-11-01..2026-11-15"
    assert parse_custom_rekap_range("2026-11-01..2026-11-10") == "2026-11-01..2026-11-10"
    assert parse_custom_rekap_range("05/11/2026") == "2026-11-05..2026-11-05"
    assert parse_custom_rekap_range("11/2026") == "2026-11"
    assert parse_custom_rekap_range("2026-11") == "2026-11"
    with pytest.raises(ValueError):
        parse_custom_rekap_range("tidak valid")


def test_parse_customer_name_ading_and_sonic_standalone_line() -> None:
    tz = ZoneInfo("Asia/Makassar")
    t1 = datetime(2026, 11, 21, 12, 29, tzinfo=tz)
    t2 = datetime(2026, 11, 21, 12, 33, tzinfo=tz)

    ading_txt = """NO SC: AOk426112003544492918c390
WONUM: WO068872231
BOOKING DATE: 2026-11-21 11:00:00
STO: NNK
PAKET: 75 Mbps Internet
NO INTERNET: 161502308321
CUSTOMER NAME: ALDI FAHMI ARRAAZZAAQ
CONTACT NUMBER: 6289531654060
ALAMAT: JL. PASAR BARU RT 01
ODP: ODP-NNK-FC/024
KORDINAT: 4.143036, 117.658028"""
    p1 = parse_pt_satu_message(ading_txt, t1, sender_id="6920987634", sender_name="Muhammad Rizqi")
    assert p1 is not None
    assert p1["nama_costumer"] == "ALDI FAHMI ARRAAZZAAQ"
    assert p1["cp_pelanggan"] == "6289531654060"
    assert p1["alamat_instalasi"] == "JL. PASAR BARU RT 01"

    sonic_txt = """FMC261120152821813002860-AOk426112003544492918c390 /
WO068872227 / 161502308321
ALDI FAHMI ARRAAZZAAQ
___________________________

ZTEGDE7144D7
Valins ID: 36642100
Time: 2026-11-21 11:19:29
Summary ODP: ODP-NNK-FC/024
Panel: PANEL01
IP OLT: 172.20.163.5
Slot: 2
Port: 7
@Modaryadekyaa"""
    s1 = parse_sonic_valins_message(sonic_txt, t2)
    assert s1 is not None
    assert s1["nama_costumer"] == "ALDI FAHMI ARRAAZZAAQ"
    assert s1["no_internet"] == "161502308321"
    assert s1["valins_id"] == "36642100"

    # Jika di PT1 hanya ada AO tanpa nama pelanggan, fallback dari SONIC tetap mengisi nama_costumer & no_internet
    p_min = parse_pt_satu_message("AOk426112003544492918c390", t1, sender_id="6920987634", sender_name="Muhammad Rizqi")
    assert p_min is not None and p_min["nama_costumer"] == ""
    merged = merge_pt1_and_sonic([p_min], [s1])
    assert len(merged) == 1
    assert merged[0]["nama_costumer"] == "ALDI FAHMI ARRAAZZAAQ"
    assert merged[0]["no_internet"] == "161502308321"


def test_ao_typo_1_char_merges_by_prefix_and_keeps_full_ao() -> None:
    tz = ZoneInfo("Asia/Makassar")
    t1 = datetime(2026, 11, 29, 15, 44, tzinfo=tz)
    t2 = datetime(2026, 11, 30, 15, 31, tzinfo=tz)
    m_typo = parse_pt_satu_message(
        "AOi42611290224557888267d\nOper bang buat besok",
        t1,
        sender_id="1433434314",
        sender_name="Arifin",
    )
    m_full = parse_pt_satu_message(
        "NO SC: AOi42611290224557888267d0\nWONUM: WO069396047\nNO INTERNET: 161502308351\nCUSTOMER NAME: AURA DWIPUTRI SANDRA\nODP: ODP-NNK-FAH/009",
        t2,
        sender_id="1433434314",
        sender_name="Arifin",
    )
    assert m_typo and m_full
    merged = merge_pt1_and_sonic([m_typo, m_full], [])
    assert len(merged) == 1
    assert merged[0]["no_order"] == "AOi42611290224557888267d0"
    assert merged[0]["wonum"] == "WO069396047"
    assert merged[0]["nama_costumer"] == "AURA DWIPUTRI SANDRA"






