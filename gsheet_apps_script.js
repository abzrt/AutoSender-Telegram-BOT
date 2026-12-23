/**
 * Google Apps Script Web App untuk menerima laporan Rekap PSB dari Bot Telegram
 * dan memasukkannya otomatis ke tab sheet milik masing-masing teknisi (berdasarkan NIK).
 *
 * Cara Pasang (1 Menit):
 * 1. Buka Google Sheet: https://docs.google.com/spreadsheets/d/1KtL_7-V6T_SlKME_BiiK5FRZXSmIEDaQ60yEY8fZZ4g/edit
 * 2. Klik menu: Extensions (Ekstensi) -> Apps Script
 * 3. Hapus isi lama, paste seluruh kode ini, lalu klik Save (Ctrl+S)
 * 4. Klik Deploy -> New deployment -> pilih Type: Web app
 *    - Execute as: Me
 *    - Who has access: Anyone
 * 5. Klik Deploy -> Authorize -> salin "Web app URL" (https://script.google.com/macros/s/.../exec)
 * 6. Tempel URL tersebut di file .env bot:
 *    PSB_GSHEET_WEBHOOK_URL=https://script.google.com/macros/s/.../exec
 */

const SECRET_KEY = "ading-psb-rekap-2026";
const HEADERS = [
  "TANGGAL",
  "NIK",
  "Nama Teknisi",
  "SC",
  "WONUM",
  "TIPE ORDER",
  "Nama Costumer",
  "QR PELANGGAN",
  "QR ODP"
];

function doPost(e) {
  try {
    const data = JSON.parse(e.postData.contents || "{}");
    if (SECRET_KEY && data.secret !== SECRET_KEY) {
      return _json({ ok: false, error: "Unauthorized secret" });
    }

    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const nik = String(data.nik || "").trim();
    const nama = String(data.nama_teknisi || "").trim();
    if (!nik) {
      return _json({ ok: false, error: "NIK teknisi kosong" });
    }

    // Cari sheet yang diawali NIK teknisi (misal "16060723 ANJELO MARTIN WEO")
    let targetSheet = null;
    const sheets = ss.getSheets();
    for (let i = 0; i < sheets.length; i++) {
      const sName = sheets[i].getName().trim();
      if (sName === nik || sName.indexOf(nik + " ") === 0 || sName.indexOf(nik) === 0) {
        targetSheet = sheets[i];
        break;
      }
    }

    // Jika belum ada sheet untuk NIK tersebut, buat otomatis dengan header standar
    if (!targetSheet) {
      const newName = (nik + (nama ? " " + nama : "")).substring(0, 95);
      targetSheet = ss.insertSheet(newName);
      targetSheet.appendRow(HEADERS);
    }

    // Mode batch timpa seluruh data (baris 2..akhir) agar tanggal berurutan rapi
    if (data.action === "replace_rows" && Array.isArray(data.rows)) {
      const lastRow = targetSheet.getLastRow();
      if (lastRow > 1) {
        targetSheet.getRange(2, 1, lastRow - 1, HEADERS.length).clearContent();
      }
      if (data.rows.length > 0) {
        targetSheet.getRange(2, 1, data.rows.length, HEADERS.length).setValues(data.rows);
      }
      return _json({
        ok: true,
        sheet: targetSheet.getName(),
        count: data.rows.length,
        message: "Berhasil menimpa " + data.rows.length + " baris di sheet " + targetSheet.getName()
      });
    }

    const rowValues = [
      data.tanggal || Utilities.formatDate(new Date(), "Asia/Makassar", "yyyy-MM-dd"),
      nik,
      nama,
      data.sc || "",
      data.wonum || "",
      data.tipe_order || "CREATE",
      data.nama_customer || "",
      data.qr_pelanggan || "",
      data.qr_odp || ""
    ];

    // Cegah dobel berdasarkan nomor SC (kolom D / index 3): jika sudah ada, timpa baris tersebut (misal non-DONE -> DONE)
    const scKey = String(data.sc || "").trim().toUpperCase();
    const lastRow = targetSheet.getLastRow();
    if (scKey && lastRow > 1) {
      const scCol = targetSheet.getRange(2, 4, lastRow - 1, 1).getValues();
      for (let r = scCol.length - 1; r >= 0; r--) {
        if (String(scCol[r][0] || "").trim().toUpperCase() === scKey) {
          targetSheet.getRange(r + 2, 1, 1, HEADERS.length).setValues([rowValues]);
          return _json({
            ok: true,
            sheet: targetSheet.getName(),
            updated: true,
            message: "Berhasil diperbarui di sheet " + targetSheet.getName()
          });
        }
      }
    }

    targetSheet.appendRow(rowValues);

    return _json({
      ok: true,
      sheet: targetSheet.getName(),
      message: "Berhasil ditambahkan ke sheet " + targetSheet.getName()
    });
  } catch (err) {
    return _json({ ok: false, error: String(err) });
  }
}

function _json(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
