# Rencana Perbaikan — Keamanan Unggah & Unduh PDF

> **Status:** diimplementasikan (Fase 1–5, 7, 8). Fase 6 (uji manual lintas browser & Garage) belum dikerjakan. Penyesuaian dicatat di [§10](#10-catatan-implementasi).
> **Branch:** `fix/sanitasi-pdf-simpel`
> **Batasan:** **tanpa library Python baru**: hanya stdlib dan paket yang sudah ada di `requirements.txt`.
> **Terkait:** [S3BUCKET_FILE_UPLOAD.MD](S3BUCKET_FILE_UPLOAD.MD) (penyimpanan & presigned URL),
> [PASPOR_DESIGN_GUIDE.MD](PASPOR_DESIGN_GUIDE.MD) (modal pratinjau `data-doc-preview`, aturan unggah).

---

## Daftar Isi

1. [Latar Belakang](#1-latar-belakang)
2. [Kondisi Saat Ini](#2-kondisi-saat-ini)
3. [Cakupan](#3-cakupan)
4. [Rancangan Teknis](#4-rancangan-teknis)
5. [Daftar Perubahan per Berkas](#5-daftar-perubahan-per-berkas)
6. [Rencana Implementasi per Fase](#6-rencana-implementasi-per-fase)
7. [Test](#7-test)
8. [Keputusan & Pertanyaan Terbuka](#8-keputusan--pertanyaan-terbuka)
9. [Sisa Risiko & Rencana Lanjutan](#9-sisa-risiko--rencana-lanjutan)
10. [Catatan Implementasi](#10-catatan-implementasi)

---

## 1. Latar Belakang

Temuan keamanan pada fitur unggah dokumen:

- PDF yang diunggah tidak diperiksa isinya selain tanda tangan `%PDF-`. PDF berisi
  JavaScript, aksi otomatis (`/OpenAction`, `/AA`), berkas tertanam (`/EmbeddedFile`)
  atau aksi `/Launch` tetap diterima dan disajikan ke pengguna lain.
- Belum ada pemindaian malware pada jalur unggah.
- Dokumen pengguna dibuka **inline** di tab baru (`target="_blank"`), bukan diunduh
  sebagai attachment.

Rekomendasi aslinya memakai `qpdf`/`mutool` (sanitasi) dan ClamAV (antivirus).
Rencana ini mengambil bagian yang **bisa dikerjakan tanpa dependensi baru**. Sisanya
dicatat di [§9](#9-sisa-risiko--rencana-lanjutan).

## 2. Kondisi Saat Ini

### 2.1 Validasi unggah: sudah terpusat

Semua aturan "hanya PDF" ada di [`paspor/validators.py`](../../paspor/validators.py):

| Fungsi | Peran |
|---|---|
| `error_pdf(berkas, maks)` | Inti: ekstensi `.pdf`, MIME `application/pdf`, magic bytes `%PDF-`, ukuran |
| `validate_pdf` / `validate_pdf_laporan` | Validator Django Form (2 MB / 10 MB) |
| `periksa_pdf(request, berkas)` | Untuk view yang membaca `request.FILES` langsung |
| `tandai_ditolak` + `UnggahDitolakMiddleware` | Response ditolak menjadi status 400 |

Pemakai: `pengajuan/forms.py` (dokumen tahap, laporan PDLN, dasar kegiatan),
`pengajuan/views_pakln.py:1891`, `views_unor.py:229`, `views_pegawai.py:859`
(pendukung & dokumen kepegawaian), `fileupload/forms.py`.

**Konsekuensi:** pemeriksaan baru cukup ditambahkan di `error_pdf()` dan otomatis
berlaku di seluruh jalur unggah PDF.

### 2.2 Penyajian berkas

- Storage: `storages.backends.s3.S3Storage` dengan `querystring_auth=True`, sehingga
  `FieldFile.url` menghasilkan presigned URL ke endpoint S3 (Garage), berlaku 1 jam.
- `Content-Type` yang diterima browser berasal dari metadata objek, yaitu tebakan
  django-storages dari ekstensi saat unggah. Belum dipaksa di URL.
- `Content-Disposition` tidak diset (default inline), kecuali `fileupload:view` yang
  memaksa `inline` ([`fileupload/views.py:57`](../../fileupload/views.py)).
- Filter `file_url` di `pengajuan/templatetags/pengajuan_extras.py` **tidak dipakai**
  di template mana pun. Template memanggil `{{ x.file.url }}` langsung.

### 2.3 Tempat dokumen dibuka di tab baru / diunduh

**A. Modal pratinjau bersama**: [`templates/base.html`](../../templates/base.html)
- `<iframe id="docPreviewFrame">` (baris 70) memuat presigned URL.
- Tombol `#docPreviewOpen` "Buka di tab baru" (baris 73) memakai `target="_blank"`.
  `href` diisi JS (baris 333) untuk **semua** tombol `data-doc-preview`, yaitu dokumen
  kepegawaian, dokumen tahap, pendukung, laporan PDLN, dasar kegiatan, dan demo upload.

**B. Link unduh langsung (`target="_blank"`)**

| Lokasi | Berkas |
|---|---|
| `templates/pegawai/upload.html:39` | Template Dokumen |
| `templates/unor/upload.html:25` | Template Dokumen |
| `templates/unor/surat_tugas.html:40` | Template Dokumen |
| `templates/bpsdm/upload.html:20` | Template Dokumen |
| `templates/pakln/edit_template.html:37` | Template Dokumen (berkas saat ini) |
| `pengajuan/views_pakln.py:978` | Template Dokumen (DataTable) |
| `templates/fileupload/upload.html:41` | Demo upload ("⬇ Buka", `inline`) |
| `templates/pakln/upload.html:28-29` | ND Kabag/Karo: PDF buatan server, sudah `attachment` |

**C. Link unduh tanpa `target="_blank"`**
- `pengajuan/views_pakln.py:430`: log ND tergenerate (`download` attr; diabaikan
  browser untuk URL lintas origin).
- `pengajuan/views_pegawai.py:433`: `FileResponse(as_attachment=True)`, sudah benar.

**Bukan dokumen (tidak diubah):** tautan eksternal dasar kegiatan
(`kegiatan/form.html:85`, `_ringkasan_pengajuan.html:24`), link ke halaman detail
(`pegawai/laporan_form.html:46,49`), `_kontak_wa.html`, `bersama/manual/*`.

## 3. Cakupan

| # | Langkah | Tanpa library baru |
|---|---|---|
| 1 | Deteksi & tolak objek aktif PDF | ✅ stdlib `re`, `zlib` |
| 2 | Rapikan batas ukuran & MIME | ✅ |
| 3 | Paksa `Content-Disposition: attachment` untuk tombol unduh | ✅ parameter presigned S3 |
| 4 | Hapus `target="_blank"` dari tombol unduh/pratinjau | ✅ template |
| 5 | Paksa `Content-Type` di presigned URL (pratinjau & unduh) | ✅ |
| 6 | Sanitasi nama berkas di header `Content-Disposition` | ✅ `urllib.parse.quote` |
| 7 | Atribut `sandbox` pada iframe pratinjau (bila kompatibel) | ✅ |

**Di luar cakupan:** menulis ulang/membersihkan PDF (`qpdf`/`mutool`) dan pemindaian
ClamAV. Lihat [§9](#9-sisa-risiko--rencana-lanjutan).

**Prinsip:** pratinjau inline **dipertahankan**. Hanya jalur "buka penuh di tab baru"
yang ditutup dan diganti unduhan attachment.

## 4. Rancangan Teknis

### 4.1 Deteksi objek aktif PDF (`paspor/pdf_aman.py`, modul baru)

Fungsi utama: `cari_objek_aktif(data: bytes) -> list[str]`, yang mengembalikan nama
objek berbahaya yang ditemukan (kosong berarti aman).

**Langkah:**

1. **Baca seluruh berkas.** Aman karena ukuran sudah dibatasi maks. 10 MB, dan
   pemeriksaan ukuran dijalankan **lebih dulu**.
2. **Normalisasi nama PDF.** Token `/Nama` yang memakai escape hex (`/J#61vaScript`)
   didekode menjadi `/JavaScript` sebelum dicocokkan.
3. **Dekompresi stream.** Setiap blok `stream … endstream` dicoba didekompresi dengan
   `zlib` (FlateDecode). Ini juga mencakup Object Stream (`/ObjStm`) yang
   menyembunyikan dictionary. Hasilnya ikut dipindai.
   - **Batas anti zip-bomb:** total hasil dekompresi maks. 50 MB, memakai
     `zlib.decompressobj().decompress(buf, max_length)`. Melebihi batas berarti
     **ditolak**.
   - Stream yang gagal didekompresi (filter lain atau gambar) dilewati. Filter selain
     Flate jarang membawa dictionary aktif.
4. **Cocokkan daftar terlarang** (setelah normalisasi):

   | Nama | Alasan |
   |---|---|
   | `/JavaScript`, `/JS` | Skrip |
   | `/Launch` | Menjalankan program/berkas |
   | `/EmbeddedFile`, `/EmbeddedFiles` | Berkas tertanam (payload) |
   | `/RichMedia`, `/Movie`, `/Sound`, `/3D` | Konten multimedia aktif |
   | `/XFA` | Formulir XFA (berskrip) |
   | `/SubmitForm`, `/ImportData` | Mengirim/mengambil data |
   | `/GoToR`, `/GoToE` | Membuka dokumen lain/tertanam |
   | `/OpenAction`, `/AA` | Pemicu aksi otomatis (lihat [§8 K1](#8-keputusan--pertanyaan-terbuka)) |

5. **Gagal urai berarti tolak.** Error tak terduga saat memindai mengembalikan
   penolakan, bukan meloloskan berkas (fail-closed).

**Integrasi** di `paspor/validators.py`:

```python
PESAN_PDF_AKTIF = "Berkas PDF memuat konten aktif (skrip/aksi otomatis/berkas tertanam) dan tidak dapat diterima. Cetak ulang dokumen ke PDF (Print → Save as PDF) lalu unggah kembali."
KODE_PDF_AKTIF = "pdf_aktif"

def error_pdf(berkas, maks=MAKS_UKURAN):
    ...ekstensi, MIME, magic bytes...
    if (pesan := error_ukuran(berkas, maks)):      # ukuran DULU, sebelum baca penuh
        return pesan
    if cari_objek_aktif(baca_penuh(berkas)):       # seek(0) sebelum & sesudah
        return PESAN_PDF_AKTIF
    return None
```

`validate_pdf` memetakan pesan ke kode (`KODE_PDF_AKTIF`) seperti `KODE_TERLALU_BESAR`.
Saat ini kode dipilih dengan membandingkan string pesan; ini dirapikan menjadi
`error_pdf` yang mengembalikan pasangan `(kode, pesan)` di fungsi internal.
`pengajuan/tahap.py:83` dan `views_pegawai.py:553` yang mengecek `KODE_BUKAN_PDF`
juga harus mengenali `KODE_PDF_AKTIF` agar response tetap 400.

Nama objek yang ditemukan **dicatat di log sistem** (app `logs`): user, nama berkas,
dan daftar objek. Pesan ke pengguna tetap umum.

### 4.2 Batas ukuran & MIME

- Tetap: PDF maks. 2 MB, Laporan PDLN maks. 10 MB, Template `.pdf/.docx` maks. 2 MB,
  impor kalender `.xlsx/.csv` maks. 2 MB.
- Perbaiki pesan salah di `fileupload/views.py:38` ("maksimal 10MB" menjadi pesan dari
  form, karena validatornya 2 MB).
- Template Dokumen: tambahkan pemeriksaan magic bytes per ekstensi (`%PDF-` untuk
  `.pdf`, `PK\x03\x04` untuk `.docx`). PDF template ikut melewati `cari_objek_aktif`.
- Tolak `.docm`/makro: sudah tertolak karena ekstensi hanya `pdf, docx`.

### 4.3 URL pratinjau vs URL unduh (`paspor/unduhan.py`, modul baru)

Iframe pratinjau **tidak boleh** mendapat URL attachment (browser akan mengunduh dan
modal tampil kosong). Karena itu dibuat dua fungsi:

```python
def url_pratinjau(fieldfile) -> str:
    """Presigned URL inline dengan Content-Type dipaksa sesuai ekstensi."""
    return fieldfile.storage.url(fieldfile.name, parameters={
        "ResponseContentType": tebak_tipe(fieldfile.name),
        "ResponseContentDisposition": "inline",
    })

def url_unduh(fieldfile, nama=None) -> str:
    """Presigned URL attachment, dengan nama berkas aman."""
    return fieldfile.storage.url(fieldfile.name, parameters={
        "ResponseContentType": tebak_tipe(fieldfile.name),
        "ResponseContentDisposition": disposition_attachment(nama or basename(fieldfile.name)),
    })
```

- `tebak_tipe`: whitelist eksplisit `{".pdf": "application/pdf", ".docx":
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}`.
  Selain itu `application/octet-stream`.
- `disposition_attachment(nama)`: buang `"`, `\`, CR/LF, dan karakter kontrol, lalu
  isi `filename="<ascii>"` sebagai fallback ASCII dan
  `filename*=UTF-8''<urllib.parse.quote(nama)>`.
- Dibungkus template filter `|url_pratinjau` dan `|url_unduh` di
  `pengajuan_extras.py`. Filter `file_url` yang tidak terpakai dihapus.
- Presigned URL S3 v4 mendukung `response-content-type` dan
  `response-content-disposition`, dan sudah terbukti jalan di `fileupload/views.py`.
  Perlu diverifikasi di Garage (lihat [§8 K4](#8-keputusan--pertanyaan-terbuka)).

### 4.4 Modal pratinjau (`templates/base.html`)

- Tombol `#docPreviewOpen` "Buka di tab baru" diganti menjadi **"⬇ Unduh"**, tanpa
  `target="_blank"`. `href` diisi dari atribut baru `data-doc-unduh` pada pemicu.
- Semua pemicu `data-doc-preview="{{ x.file.url }}"` diubah menjadi
  `data-doc-preview="{{ x.file|url_pratinjau }}" data-doc-unduh="{{ x.file|url_unduh }}"`.
  Bila `data-doc-unduh` tidak ada, tombol Unduh disembunyikan.
- Iframe ditambah atribut `sandbox`. Penampil PDF bawaan Chrome/Edge diketahui
  **menolak** berjalan di iframe yang di-sandbox, jadi perlu diuji (lihat
  [§8 K3](#8-keputusan--pertanyaan-terbuka)).
- Regex JS `/\.pdf($|\?)/` tetap cocok karena path presigned URL tetap berakhiran `.pdf`.

### 4.5 Link unduh langsung

Semua tautan di [§2.3 B/C](#23-tempat-dokumen-dibuka-di-tab-baru--diunduh) diubah
menjadi `href="{{ t.file|url_unduh }}"` **tanpa** `target="_blank"`:

- Template Dokumen (5 template + `views_pakln.py:978`): `url_unduh(t.file)` di Python.
- Log ND (`views_pakln.py:430`): `url_unduh(log.file)`.
- `fileupload:view`: parameter `?unduh=1` menghasilkan `attachment`, tanpa parameter
  tetap `inline` (dipakai pratinjau). Tombol "⬇ Buka" menjadi "⬇ Unduh"
  (`?unduh=1`, tanpa `target="_blank"`). `original_filename` disanitasi dengan
  `disposition_attachment`, karena saat ini dimasukkan mentah ke header.
- ND Kabag/Karo (`pakln/upload.html:28-29`): hapus `target="_blank"` karena response
  sudah `attachment`. Update assert di `pengajuan/tests/test_generate_nd_tombol.py:24`.

### 4.6 Pemeriksaan konfigurasi (non-kode)

- `S3_ENDPOINT` produksi **harus** berbeda origin dari domain aplikasi. Ini lapisan
  pelindung utama pratinjau inline. Jika Garage di-reverse-proxy di bawah domain yang
  sama, pindahkan ke subdomain tersendiri. Dicatat di `DEPLOY_SYNOLOGY.MD`.

## 5. Daftar Perubahan per Berkas

| Berkas | Perubahan |
|---|---|
| `paspor/pdf_aman.py` (baru) | `cari_objek_aktif()`, normalisasi nama, dekompresi berbatas |
| `paspor/validators.py` | Panggil `cari_objek_aktif` di `error_pdf`, `PESAN/KODE_PDF_AKTIF`, rapikan pemetaan kode |
| `paspor/unduhan.py` (baru) | `url_pratinjau`, `url_unduh`, `tebak_tipe`, `disposition_attachment` |
| `pengajuan/templatetags/pengajuan_extras.py` | Filter `url_pratinjau`, `url_unduh`; hapus `file_url` |
| `pengajuan/tahap.py`, `pengajuan/views_pegawai.py` | Kenali `KODE_PDF_AKTIF` untuk status 400 |
| `pengajuan/forms.py` | `DokumenTemplateForm`: magic bytes per ekstensi + cek objek aktif untuk `.pdf` |
| `pengajuan/views_pakln.py` | Baris 430 & 978 memakai `url_unduh`, hapus `target="_blank"` |
| `fileupload/views.py` | `?unduh=1` menjadi attachment, sanitasi nama, perbaiki pesan error |
| `templates/base.html` | Tombol Unduh menggantikan "Buka di tab baru", `data-doc-unduh`, `sandbox` |
| ±17 template pemicu `data-doc-preview` | `\|url_pratinjau` + `data-doc-unduh` |
| `templates/{pegawai,unor,bpsdm}/upload.html`, `unor/surat_tugas.html`, `pakln/edit_template.html` | `\|url_unduh`, hapus `target="_blank"` |
| `templates/fileupload/upload.html`, `templates/pakln/upload.html` | Hapus `target="_blank"` |
| `wiki/instructions/S3BUCKET_FILE_UPLOAD.MD`, `PASPOR_DESIGN_GUIDE.MD` | Dokumentasikan aturan baru |

## 6. Rencana Implementasi per Fase

| Fase | Isi | Selesai bila |
|---|---|---|
| 1 | `paspor/pdf_aman.py` + unit test fixture PDF sintetis | Semua kasus [§7.1](#71-deteksi-objek-aktif) lulus |
| 2 | Integrasi ke `error_pdf` + kode error + log sistem | Unggah PDF aktif di semua jalur menghasilkan 400 + pesan; PDF normal tetap diterima |
| 3 | `paspor/unduhan.py` + filter template | Unit test URL berisi parameter yang benar |
| 4 | Modal pratinjau & semua pemicu `data-doc-preview` | Pratinjau tampil, tombol Unduh mengunduh attachment |
| 5 | Link unduh langsung, `fileupload`, ND Kabag/Karo, hapus `target="_blank"` | `grep target="_blank"` tidak menyisakan link dokumen |
| 6 | Uji manual lintas browser (Chrome, Edge, Firefox) + Garage; tentukan `sandbox` | Checklist [§7.4](#74-uji-manual) terisi |
| 7 | Audit berkas lama (opsional): command `audit_pdf_aktif` memindai objek PDF di storage dan melaporkan (tidak menghapus) | Laporan daftar berkas bermasalah |
| 8 | Update dokumentasi wiki | — |

## 7. Test

### 7.1 Deteksi objek aktif

`paspor/tests/test_pdf_aman.py`, dengan fixture PDF minimal yang dibangun sebagai bytes di
dalam test:

- PDF normal (tanpa aksi) lolos.
- `/OpenAction << /S /JavaScript /JS (app.alert(1)) >>` ditolak.
- `/AA` pada halaman/widget ditolak.
- `/Launch`, `/EmbeddedFile`, `/RichMedia`, `/XFA`, `/SubmitForm` masing-masing ditolak.
- Nama ber-escape hex `/J#61vaScript` ditolak.
- `/JavaScript` di dalam stream FlateDecode / `/ObjStm` ditolak.
- Stream bom dekompresi (melebihi 50 MB setelah inflate) ditolak, tanpa kehabisan memori.
- Kata `JavaScript` di **teks biasa** (bukan nama `/…`) lolos (uji false positive).
- Sampel PDF nyata dari Word "Save as PDF", LibreOffice, dan scanner kantor lolos
  (uji false positive; sampel disimpan di `paspor/fixtures/pdf/`).

### 7.2 Integrasi unggah

- Setiap jalur unggah (dokumen tahap, laporan PDLN, pendukung Unor/PAKLN, dokumen
  kepegawaian, dasar kegiatan, demo upload, template `.pdf`) menolak PDF aktif dengan
  status 400 dan pesan `PESAN_PDF_AKTIF`, dan berkas **tidak** tersimpan di storage.
- Test lama di `test_pdf_only.py` & `test_ukuran_berkas.py` tetap lulus.

### 7.3 URL & template

- `url_unduh` berisi `response-content-disposition=attachment` & `response-content-type`.
- `url_pratinjau` berisi `inline`.
- Nama berkas berisi `"`, CR/LF, dan huruf non-ASCII disanitasi dengan benar.
- `fileupload:view?unduh=1` menghasilkan redirect dengan `attachment`.
- Halaman yang memuat dokumen tidak lagi mengandung `target="_blank"` pada link dokumen.
- Assert `test_generate_nd_tombol.py` diperbarui.

### 7.4 Uji manual

| Cek | Chrome | Edge | Firefox |
|---|---|---|---|
| Pratinjau PDF tampil di modal | | | |
| Pratinjau tampil dengan `sandbox` (opsi yang dipilih) | | | |
| Tombol "Unduh" di modal mengunduh, tidak membuka tab | | | |
| Link "⬇ Unduh" template mengunduh dengan nama benar | | | |
| Nama berkas non-ASCII benar saat diunduh | | | |
| Garage menghormati `response-content-*` | | | |

## 8. Keputusan & Pertanyaan Terbuka

| # | Pertanyaan | Usulan |
|---|---|---|
| K1 | `/OpenAction` dan `/AA` sering dipakai generator PDF yang sah untuk tampilan awal (mis. `/OpenAction [3 0 R /Fit]`). Tolak selalu? | **Tolak hanya** bila bentuknya dictionary aksi (`<<…/S…>>`) atau referensi objek yang berisi `/S` selain `/GoTo`. Bentuk array tujuan (`[ … /Fit ]`) diizinkan. Diverifikasi dengan sampel PDF nyata di Fase 1; bila terlalu rumit, tolak selalu dan ukur false positive |
| K2 | PDF terenkripsi (`/Encrypt`): isi stream tidak bisa dipindai | **Tolak** dengan pesan "Hapus proteksi kata sandi atau cetak ulang ke PDF". Perlu konfirmasi bahwa dokumen dinas (mis. dari aplikasi e-office) jarang terenkripsi |
| K3 | `sandbox` pada iframe membuat penampil PDF Chrome/Edge tidak jalan | Uji di Fase 6. Bila gagal, **tanpa sandbox** dan mengandalkan origin S3 terpisah + Content-Type dipaksa |
| K4 | Garage mungkin tidak mendukung semua parameter `response-content-*` | Verifikasi di Fase 6. Fallback: unduhan lewat view Django `FileResponse(as_attachment=True)` seperti `views_pegawai.py:433` |
| K5 | Berkas lama yang sudah tersimpan | Audit saja (Fase 7); penanganan berkas bermasalah diputuskan setelah laporan |
| K6 | Penolakan PDF aktif dicatat ke log sistem? | Ya, sebagai indikasi percobaan unggah berbahaya |

## 9. Sisa Risiko & Rencana Lanjutan

Setelah rencana ini, risiko yang tersisa:

- **PDF yang sangat disamarkan** (filter non-Flate berantai, struktur rusak yang
  ditafsirkan berbeda oleh penampil). Deteksi bersifat heuristik.
- **Celah zero-day penampil PDF browser.** Dikurangi oleh origin S3 terpisah dan
  browser yang selalu diperbarui.
- **Malware non-PDF-aktif** (mis. exploit di font/gambar tertanam).

Rencana lanjutan (memerlukan dependensi/infrastruktur):

1. **ClamAV**: layanan `clamd` (container) + klien `INSTREAM` lewat `socket` stdlib
   (tetap tanpa library Python). Perlu keputusan *fail-closed* bila `clamd` mati.
2. **Rewrite PDF**: `qpdf` / `mutool clean` (binary sistem) atau `pikepdf`, untuk
   membuang objek aktif alih-alih menolak, lalu memverifikasi ulang hasilnya.

## 10. Catatan Implementasi

Penyesuaian terhadap rancangan:

- **K1 `/OpenAction`:** diterapkan sesuai usulan. Bentuk array tujuan, `<< /S /GoTo … >>`,
  atau referensi ke objek berisi salah satunya diizinkan, termasuk objek di dalam Object
  Stream. Selain itu ditolak, begitu pula referensi yang tidak dapat ditelusuri.
  **`/AA` selalu ditolak.**
- **K2 PDF terenkripsi:** ditolak dengan pesan khusus `PESAN_PDF_TERENKRIPSI`.
- **K3 `sandbox` iframe:** **belum dipasang.** Penampil PDF Chrome/Edge berisiko tidak
  berjalan di iframe ber-sandbox, dan uji manual (Fase 6) belum dilakukan. Proteksi saat
  ini: origin S3 terpisah + `ResponseContentType` dipaksa.
- **K4 Garage:** belum diverifikasi (Fase 6). Parameter yang sama sudah dipakai
  `fileupload:view` sebelum perubahan ini.
- **K6 log:** penolakan dicatat lewat logger Python `paspor.keamanan` (level WARNING,
  berisi nama berkas dan daftar temuan), bukan tabel Log Sistem. Unggah gagal di
  `pengajuan/tahap.py` tetap tercatat di Log Sistem seperti sebelumnya.
- **Ruang pindai:** hanya bagian di luar stream (dictionary/objek) dan isi Object Stream
  yang dipindai. Isi stream lain (gambar, isi halaman, font) dilewati karena data biner
  acak mudah memicu false positive pada nama pendek seperti `/JS`. Dictionary stream
  (mis. `/Type /EmbeddedFile`) tetap dipindai.
- **Object Stream** dengan filter selain FlateDecode, rantai filter, atau `/DecodeParms`
  (predictor) dianggap tidak terbaca dan ditolak (fail-closed).
- **Kinerja:** regex `N G obj` dibatasi panjang digitnya (mencegah backtracking kuadratik
  pada deretan angka). Pemindaian 10 MB data acak/berulang sekitar 0,4–1 detik, dan kasus
  terburuk buatan (nama ber-escape hex berulang) sekitar 4 detik.
- **Uji false positive:** sekitar 60 PDF nyata (nota dinas/surat dari aplikasi persuratan,
  dokumen Word/LibreOffice, modul pelatihan, peraturan, hasil WeasyPrint) dipindai
  lokal tanpa satu pun temuan, termasuk puluhan yang memakai `/OpenAction` dan Object
  Stream. Sampel tidak disimpan di repo (berisi data pribadi); fixture test memakai
  PDF sintetis + PDF WeasyPrint.
- **Template tag:** library baru `{% load dokumen %}` (`paspor/templatetags/dokumen.py`).
  Filter `file_url` di `pengajuan_extras.py` yang tidak terpakai dihapus.
- **Tombol modal** `#docPreviewOpen` diganti `#docPreviewUnduh` ("⬇ Unduh") dan
  disembunyikan bila pemicu tidak punya `data-doc-unduh`.
- **Link log ND** (`views_pakln.py`, histori generate): atribut `download` diganti
  `url_unduh`, karena `download` diabaikan browser untuk URL lintas origin.
- **Test:** `paspor/tests/test_pdf_aman.py` (deteksi, validator, command audit),
  `paspor/tests/test_unduhan.py` (URL & sanitasi nama), dan tambahan di
  `pengajuan/tests/test_pdf_only.py` (PDF aktif di setiap jalur unggah, modal tanpa tab baru).
  `accounts/tests/test_profil_dokumen.py` dan `pengajuan/tests/test_generate_nd_tombol.py`
  disesuaikan.
