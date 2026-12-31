"""Deteksi konten aktif PDF (paspor.pdf_aman) — wiki/instructions/UPLOAD_PDF_BUGFIX_PLAN.MD §7.1."""

import zlib

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings

from paspor import pdf_aman
from paspor.pdf_aman import cari_objek_aktif
from paspor.validators import (
    KODE_PDF_AKTIF, PESAN_ISI_TIDAK_SESUAI, PESAN_PDF_AKTIF, PESAN_PDF_TERENKRIPSI, error_pdf, validate_pdf,
    validate_template,
)


def susun_pdf(*objek, trailer=b"<< /Root 1 0 R >>"):
    """PDF minimal: `objek` = isi objek ke-1, ke-2, … (bytes)."""
    isi = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n"
    for i, o in enumerate(objek, start=1):
        isi += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    return isi + b"trailer\n" + trailer + b"\n%%EOF\n"


KATALOG = b"<< /Type /Catalog /Pages 2 0 R >>"
HALAMAN = b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"
HAL = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>"


def stream(kamus, data):
    return kamus + b"\nstream\n" + data + b"\nendstream"


KONTEN = stream(b"<< /Length 44 >>", b"BT /F1 12 Tf 72 712 Td (JavaScript /JS) Tj ET")


def pdf_normal(katalog=KATALOG, hal=HAL):
    return susun_pdf(katalog, HALAMAN, hal, KONTEN)


def objstm(*objek, nomor_awal=10, kamus_tambahan=b""):
    """Object Stream terkompresi Flate berisi `objek`."""
    badan, header, offset = b"", [], 0
    for i, o in enumerate(objek):
        header.append(b"%d %d" % (nomor_awal + i, offset))
        badan += o + b" "
        offset = len(badan)
    kepala = b" ".join(header) + b" "
    data = zlib.compress(kepala + badan)
    return stream(b"<< /Type /ObjStm /N %d /First %d /Filter /FlateDecode /Length %d%s >>"
                  % (len(objek), len(kepala), len(data), kamus_tambahan), data)


class DeteksiObjekAktifTests(SimpleTestCase):
    def test_pdf_normal_lolos(self):
        self.assertEqual(cari_objek_aktif(pdf_normal()), [])

    def test_kata_javascript_di_isi_halaman_bukan_temuan(self):
        """Teks/nama di dalam content stream (bukan dictionary) tidak dipindai → tanpa false positive."""
        self.assertIn(b"/JS", pdf_normal())
        self.assertEqual(cari_objek_aktif(pdf_normal()), [])

    def test_open_action_javascript_ditolak(self):
        katalog = b"<< /Type /Catalog /Pages 2 0 R /OpenAction << /S /JavaScript /JS (app.alert(1)) >> >>"
        temuan = cari_objek_aktif(pdf_normal(katalog=katalog))
        self.assertIn("/JavaScript", temuan)
        self.assertIn("/OpenAction", temuan)

    def test_open_action_tujuan_halaman_diizinkan(self):
        """Bentuk yang lazim dibuat Word/LibreOffice: tujuan halaman atau aksi GoTo."""
        for oa in (b"[3 0 R /Fit]", b"<< /S /GoTo /D [3 0 R /XYZ 0 792 0] >>", b"5 0 R"):
            with self.subTest(oa=oa):
                katalog = b"<< /Type /Catalog /Pages 2 0 R /OpenAction " + oa + b" >>"
                data = susun_pdf(katalog, HALAMAN, HAL, KONTEN, b"[3 0 R /FitH 792]")
                self.assertEqual(cari_objek_aktif(data), [])

    def test_open_action_referensi_ke_aksi_lain_ditolak(self):
        katalog = b"<< /Type /Catalog /Pages 2 0 R /OpenAction 5 0 R >>"
        data = susun_pdf(katalog, HALAMAN, HAL, KONTEN, b"<< /S /URI /URI (https://contoh.test) >>")
        self.assertEqual(cari_objek_aktif(data), ["/OpenAction"])

    def test_open_action_referensi_tak_ditemukan_ditolak(self):
        katalog = b"<< /Type /Catalog /Pages 2 0 R /OpenAction 99 0 R >>"
        self.assertEqual(cari_objek_aktif(pdf_normal(katalog=katalog)), ["/OpenAction"])

    def test_aa_ditolak(self):
        hal = b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R /AA << /O << /S /GoTo /D [3 0 R /Fit] >> >> >>"
        self.assertEqual(cari_objek_aktif(pdf_normal(hal=hal)), ["/AA"])

    def test_aksi_dan_objek_berbahaya_ditolak(self):
        kasus = {
            "/Launch": b"<< /Type /Annot /Subtype /Link /A << /S /Launch /F (cmd.exe) >> >>",
            "/EmbeddedFile": stream(b"<< /Type /EmbeddedFile /Length 3 >>", b"MZ\x90"),
            "/RichMedia": b"<< /Type /Annot /Subtype /RichMedia >>",
            "/XFA": b"<< /Fields [] /XFA 9 0 R >>",
            "/SubmitForm": b"<< /Type /Annot /Subtype /Widget /A << /S /SubmitForm /F (https://x.test) >> >>",
            "/ImportData": b"<< /S /ImportData /F (data.fdf) >>",
            "/GoToR": b"<< /S /GoToR /F (lain.pdf) /D [0 /Fit] >>",
        }
        for nama, objek in kasus.items():
            with self.subTest(nama=nama):
                self.assertIn(nama, cari_objek_aktif(susun_pdf(KATALOG, HALAMAN, HAL, KONTEN, objek)))

    def test_anotasi_tautan_uri_diizinkan(self):
        tautan = b"<< /Type /Annot /Subtype /Link /Rect [0 0 10 10] /A << /S /URI /URI (https://pu.go.id) >> >>"
        self.assertEqual(cari_objek_aktif(susun_pdf(KATALOG, HALAMAN, HAL, KONTEN, tautan)), [])

    def test_nama_escape_hex_dinormalisasi(self):
        objek = b"<< /S /J#61vaScript /J#53 (app.alert(1)) >>"
        temuan = cari_objek_aktif(susun_pdf(KATALOG, HALAMAN, HAL, KONTEN, objek))
        self.assertIn("/JavaScript", temuan)
        self.assertIn("/JS", temuan)

    def test_javascript_tersembunyi_di_object_stream_ditolak(self):
        data = susun_pdf(KATALOG, HALAMAN, HAL, KONTEN, objstm(b"<< /S /JavaScript /JS (x) >>"))
        self.assertIn("/JavaScript", cari_objek_aktif(data))

    def test_open_action_ke_objek_dalam_object_stream(self):
        katalog = b"<< /Type /Catalog /Pages 2 0 R /OpenAction 10 0 R >>"
        aman = susun_pdf(katalog, HALAMAN, HAL, KONTEN, objstm(b"[3 0 R /Fit]"))
        self.assertEqual(cari_objek_aktif(aman), [])
        bahaya = susun_pdf(katalog, HALAMAN, HAL, KONTEN, objstm(b"<< /S /Named /N /Print >>"))
        self.assertEqual(cari_objek_aktif(bahaya), ["/OpenAction"])

    def test_object_stream_normal_lolos(self):
        data = susun_pdf(KATALOG, HALAMAN, HAL, KONTEN, objstm(b"<< /Producer (Uji) >>", b"[1 2 3]"))
        self.assertEqual(cari_objek_aktif(data), [])

    def test_object_stream_tak_terbaca_ditolak(self):
        rusak = stream(b"<< /Type /ObjStm /N 1 /First 4 /Filter /FlateDecode /Length 6 >>", b"bukan!")
        lzw = stream(b"<< /Type /ObjStm /N 1 /First 4 /Filter /LZWDecode /Length 6 >>", b"abcdef")
        for objek in (rusak, lzw):
            with self.subTest(objek=objek[:50]):
                temuan = cari_objek_aktif(susun_pdf(KATALOG, HALAMAN, HAL, KONTEN, objek))
                self.assertEqual(temuan, [pdf_aman.TEMUAN_OBJSTM_TAK_TERBACA])

    def test_bom_dekompresi_ditolak_tanpa_kehabisan_memori(self):
        bom = zlib.compress(b"\0" * (pdf_aman.MAKS_DEKOMPRESI + 1024), 9)
        objek = stream(b"<< /Type /ObjStm /N 1 /First 4 /Filter /FlateDecode /Length %d >>" % len(bom), bom)
        temuan = cari_objek_aktif(susun_pdf(KATALOG, HALAMAN, HAL, KONTEN, objek))
        self.assertEqual(temuan, [pdf_aman.TEMUAN_BATAS_DEKOMPRESI])

    def test_pdf_terenkripsi_ditolak(self):
        data = susun_pdf(KATALOG, HALAMAN, HAL, KONTEN, trailer=b"<< /Root 1 0 R /Encrypt 9 0 R >>")
        self.assertEqual(cari_objek_aktif(data), [pdf_aman.TEMUAN_TERENKRIPSI])

    def test_galat_tak_terduga_dianggap_temuan(self):
        self.assertEqual(cari_objek_aktif(None), [pdf_aman.TEMUAN_GALAT])

    def test_pdf_buatan_weasyprint_lolos(self):
        """PDF nyata (generator yang dipakai aplikasi untuk ND) — uji false positive."""
        from weasyprint import HTML
        data = HTML(string="<h1>Nota Dinas</h1><p><a href='https://pu.go.id'>tautan</a></p>").write_pdf()
        self.assertEqual(cari_objek_aktif(data), [])


def unggahan(data, nama="dok.pdf", tipe="application/pdf"):
    return SimpleUploadedFile(nama, data, content_type=tipe)


class ValidatorKontenAktifTests(SimpleTestCase):
    def test_error_pdf_menolak_konten_aktif(self):
        katalog = b"<< /Type /Catalog /Pages 2 0 R /OpenAction << /S /JavaScript /JS (x) >> >>"
        with self.assertLogs("paspor.keamanan", "WARNING") as log:
            self.assertEqual(error_pdf(unggahan(pdf_normal(katalog=katalog))), PESAN_PDF_AKTIF)
        self.assertIn("/JavaScript", log.output[0])

    def test_validate_pdf_kode_pdf_aktif(self):
        katalog = b"<< /Type /Catalog /Pages 2 0 R /OpenAction << /S /JavaScript /JS (x) >> >>"
        with self.assertLogs("paspor.keamanan"), self.assertRaises(ValidationError) as cm:
            validate_pdf(unggahan(pdf_normal(katalog=katalog)))
        self.assertEqual(cm.exception.code, KODE_PDF_AKTIF)

    def test_pesan_khusus_pdf_terenkripsi(self):
        data = susun_pdf(KATALOG, HALAMAN, HAL, KONTEN, trailer=b"<< /Root 1 0 R /Encrypt 9 0 R >>")
        with self.assertLogs("paspor.keamanan"):
            self.assertEqual(error_pdf(unggahan(data)), PESAN_PDF_TERENKRIPSI)

    def test_pdf_normal_tetap_diterima_dan_posisi_baca_dikembalikan(self):
        berkas = unggahan(pdf_normal())
        self.assertIsNone(error_pdf(berkas))
        self.assertEqual(berkas.tell(), 0)  # siap disimpan storage tanpa terpotong

    def test_template_isi_harus_sesuai_ekstensi(self):
        with self.assertRaisesMessage(ValidationError, PESAN_ISI_TIDAK_SESUAI):
            validate_template(unggahan(b"<html>", "t.docx", "application/octet-stream"))
        with self.assertRaisesMessage(ValidationError, PESAN_ISI_TIDAK_SESUAI):
            validate_template(unggahan(b"PK\x03\x04isi", "t.pdf"))
        validate_template(unggahan(b"PK\x03\x04isi", "t.docx", "application/octet-stream"))
        validate_template(unggahan(pdf_normal(), "t.pdf"))

    def test_template_pdf_dengan_konten_aktif_ditolak(self):
        katalog = b"<< /Type /Catalog /Pages 2 0 R /OpenAction << /S /JavaScript /JS (x) >> >>"
        with self.assertLogs("paspor.keamanan"), self.assertRaisesMessage(ValidationError, PESAN_PDF_AKTIF):
            validate_template(unggahan(pdf_normal(katalog=katalog), "t.pdf"))


class AuditPdfAktifCommandTests(TestCase):
    @override_settings(STORAGES={**settings.STORAGES, "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"}})
    def test_melaporkan_tanpa_menghapus(self):
        from io import StringIO

        from django.core.files.base import ContentFile
        from django.core.files.storage import default_storage
        from django.core.management import call_command

        from fileupload.models import UploadedFile

        katalog = b"<< /Type /Catalog /Pages 2 0 R /OpenAction << /S /JavaScript /JS (x) >> >>"
        for nama, isi in (("aman.pdf", pdf_normal()), ("aktif.pdf", pdf_normal(katalog=katalog))):
            key = default_storage.save(f"public/{nama}", ContentFile(isi))
            UploadedFile.objects.create(original_filename=nama, object_name=key, content_type="application/pdf", size=len(isi))
        out = StringIO()
        call_command("audit_pdf_aktif", stdout=out)
        self.assertIn("AKTIF  fileupload.UploadedFile", out.getvalue())
        self.assertIn("aktif.pdf: /JS, /JavaScript, /OpenAction", out.getvalue())
        self.assertIn("Diperiksa 2, bermasalah 1", out.getvalue())
        self.assertTrue(default_storage.exists("public/aktif.pdf"))  # tidak dihapus
