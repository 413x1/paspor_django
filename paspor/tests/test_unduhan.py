"""URL pratinjau vs unduh (paspor.unduhan) — wiki/instructions/UPLOAD_PDF_BUGFIX_PLAN.MD §7.3."""

from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.core.files.storage import InMemoryStorage
from django.template import Context, Template
from django.test import SimpleTestCase

from paspor.unduhan import content_disposition, nama_aman, tebak_tipe, url_pratinjau, url_unduh


class _StorageS3Palsu(InMemoryStorage):
    """Meniru `S3Storage.url(name, parameters=...)`: parameter dicatat ke query string."""

    def url(self, name, parameters=None):
        from urllib.parse import urlencode
        return f"https://s3.contoh.test/bucket/{name}?" + urlencode(parameters or {})


def berkas(nama, storage=None):
    ff = mock.Mock()
    ff.name = nama
    ff.storage = storage or _StorageS3Palsu()
    return ff


def parameter(url):
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


class UnduhanTests(SimpleTestCase):
    def test_url_unduh_attachment_dan_content_type(self):
        p = parameter(url_unduh(berkas("dokumen/pegawai/ktp.pdf")))
        self.assertEqual(p["ResponseContentType"], "application/pdf")
        self.assertTrue(p["ResponseContentDisposition"].startswith('attachment; filename="ktp.pdf"'))

    def test_url_pratinjau_inline(self):
        p = parameter(url_pratinjau(berkas("dokumen/pegawai/ktp.pdf")))
        self.assertEqual(p["ResponseContentType"], "application/pdf")
        self.assertTrue(p["ResponseContentDisposition"].startswith("inline;"))

    def test_nama_unduhan_kustom_mendapat_ekstensi(self):
        p = parameter(url_unduh(berkas("template/abc123.docx"), "Formulir Izin"))
        self.assertIn('filename="Formulir Izin.docx"', p["ResponseContentDisposition"])
        self.assertEqual(p["ResponseContentType"], tebak_tipe("x.docx"))

    def test_content_type_whitelist(self):
        self.assertEqual(tebak_tipe("a.PDF"), "application/pdf")
        for nama in ("a.html", "a.svg", "a", "a.pdf.html"):
            self.assertEqual(tebak_tipe(nama), "application/octet-stream")

    def test_nama_berkas_disanitasi(self):
        nilai = content_disposition('lap"oran\r\nSet-Cookie: x=1;.pdf')
        self.assertNotIn("\r", nilai)
        self.assertNotIn("\n", nilai)
        self.assertEqual(nilai.count('"'), 2)  # hanya kutip pembungkus filename
        self.assertEqual(nama_aman("../../etc/passwd"), "passwd")
        self.assertEqual(nama_aman("  "), "dokumen")

    def test_nama_non_ascii(self):
        nilai = content_disposition("Surat Tugas – Zürich.pdf")
        self.assertIn('filename="Surat Tugas Zurich.pdf"', nilai)
        self.assertIn("filename*=UTF-8''Surat%20Tugas%20%E2%80%93%20Z%C3%BCrich.pdf", nilai)

    def test_tanpa_berkas_string_kosong(self):
        self.assertEqual(url_unduh(None), "")
        ff = mock.Mock()
        ff.name = ""
        self.assertEqual(url_pratinjau(ff), "")

    def test_storage_tanpa_parameter_tetap_jalan(self):
        storage = InMemoryStorage(base_url="/media/")
        self.assertEqual(url_unduh(berkas("a/b.pdf", storage)), "/media/a/b.pdf")

    def test_filter_template(self):
        html = Template(
            '{% load dokumen %}<a href="{{ f|url_unduh:"Laporan" }}"></a><i data-x="{{ f|url_pratinjau }}"></i>'
        ).render(Context({"f": berkas("lap/x.pdf")}))
        self.assertIn("attachment", html)
        self.assertIn("Laporan.pdf", html)
        self.assertIn("inline", html)
