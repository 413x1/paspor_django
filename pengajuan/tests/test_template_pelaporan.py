"""Template Dokumen pada halaman Pelaporan PDLN (Pegawai).

Admin Biro PAKLN menandai template lewat centang "Tampilkan di Pelaporan PDLN" di Manajemen Template. Kotak
"Template Dokumen Tersedia" tampil di atas formulir Pelaporan PDLN selama laporan masih dapat diisi."""

from django.test import TestCase
from django.urls import reverse

from paspor.models import KategoriPerjalanan

from ..forms import DokumenTemplateForm
from ..models import DokumenTemplate, LaporanPdln, Pengajuan
from ..tahap import templates_pelaporan
from .test_laporan_form import LaporanFormBase

KOTAK = 'id="templatePelaporan"'


def template(nama="Format Laporan PDLN", untuk_pelaporan_pdln=True, untuk_pegawai=False, **kolom):
    return DokumenTemplate.objects.create(
        nama=nama, file=f"template_dokumen/{nama}.docx", untuk_pelaporan_pdln=untuk_pelaporan_pdln,
        untuk_pegawai=untuk_pegawai, untuk_admin_unor=False, **kolom,
    )


class PemilihanTemplatePelaporanTests(LaporanFormBase):
    def nama(self):
        return [t.nama for t in templates_pelaporan(self.pegawai, self.p)]

    def test_hanya_template_aktif_bercentang_pelaporan(self):
        template("Laporan")
        template("Laporan Disembunyikan", aktif=False)
        template("Unggah Dokumen Saja", untuk_pelaporan_pdln=False, untuk_pegawai=True)
        self.assertEqual(self.nama(), ["Laporan"])

    def test_tidak_bergantung_pada_centang_untuk_pegawai(self):
        template("Laporan A", untuk_pegawai=False)
        template("Laporan B", untuk_pegawai=True)
        self.assertEqual(self.nama(), ["Laporan A", "Laporan B"])

    def test_batasan_unit_organisasi_tetap_berlaku(self):
        template("Unit Sendiri").unit_organisasi.add(self.unor)
        template("Unit Lain").unit_organisasi.add(self.unor_lain)
        self.assertEqual(self.nama(), ["Unit Sendiri"])

    def test_batasan_jenis_perjalanan_dan_kategori_tetap_berlaku(self):
        kategori, kategori_lain = KategoriPerjalanan.objects.all()[:2]
        Pengajuan.objects.filter(pk=self.p.pk).update(kategori=kategori)
        self.p.refresh_from_db()
        template("Semua Jenis")
        template("Khusus PDLN", jenis_perjalanan="pdln")
        template("Khusus Non-Dinas", jenis_perjalanan="nondinas")
        template("Kategori Sama", kategori=kategori)
        template("Kategori Lain", kategori=kategori_lain)
        self.assertEqual(self.nama(), ["Kategori Sama", "Khusus PDLN", "Semua Jenis"])


class KotakTemplatePelaporanTests(LaporanFormBase):
    def halaman(self):
        return self.client.get(self.url).content.decode()

    def test_kotak_tampil_di_atas_formulir_dengan_nama_keterangan_dan_unduh(self):
        template("Format Laporan PDLN", keterangan="Isi lalu unggah sebagai PDF")
        html = self.halaman()
        self.assertIn(KOTAK, html)
        self.assertLess(html.index(KOTAK), html.index('id="laporanForm"'))
        kotak = html[html.index(KOTAK):html.index('id="laporanForm"')]
        self.assertIn("Template Dokumen Tersedia", kotak)
        self.assertIn("Format Laporan PDLN</h4>", kotak)
        self.assertIn("<p>Isi lalu unggah sebagai PDF</p>", kotak)
        self.assertIn("Format%20Laporan%20PDLN.docx", kotak)                  # tautan unduh berkas template
        self.assertIn("Unduh</a>", kotak)

    def test_tanpa_template_pelaporan_kotak_tidak_tampil(self):
        template("Unggah Dokumen Saja", untuk_pelaporan_pdln=False, untuk_pegawai=True)
        self.assertNotIn(KOTAK, self.halaman())

    def test_kotak_tampil_saat_draft_dan_dikembalikan(self):
        template()
        for status in (LaporanPdln.Status.DRAFT, LaporanPdln.Status.DIKEMBALIKAN):
            with self.subTest(status=status):
                LaporanPdln.objects.update_or_create(pengajuan=self.p, defaults={"status": status})
                self.assertIn(KOTAK, self.halaman())

    def test_kotak_disembunyikan_saat_laporan_hanya_dapat_dilihat(self):
        template()
        for status in (LaporanPdln.Status.MENUNGGU, LaporanPdln.Status.DISETUJUI):
            with self.subTest(status=status):
                LaporanPdln.objects.update_or_create(pengajuan=self.p, defaults={"status": status})
                self.assertNotIn(KOTAK, self.halaman())

    def test_template_khusus_pelaporan_tidak_tampil_di_unggah_dokumen_pegawai(self):
        template("Khusus Pelaporan", untuk_pegawai=False)
        template("Untuk Unggah Dokumen", untuk_pelaporan_pdln=False, untuk_pegawai=True)
        draft = Pengajuan.objects.create(pegawai=self.pegawai, unit_organisasi=self.unor, form_saved=True)
        html = self.client.get(reverse("pegawai:upload_dokumen", args=[draft.kode])).content.decode()
        self.assertIn("Untuk Unggah Dokumen</h4>", html)                        # pembanding: kotak memang tampil
        self.assertNotIn("Khusus Pelaporan", html)


class ManajemenTemplatePelaporanTests(LaporanFormBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin_pakln)

    def form(self, **centang):
        existing = template("Template Uji")
        data = {"nama": "Template Uji", **{k: "on" for k, v in centang.items() if v}}
        return DokumenTemplateForm(data, instance=existing)

    def test_centang_pelaporan_saja_sudah_cukup_sebagai_target(self):
        self.assertTrue(self.form(untuk_pelaporan_pdln=True).is_valid())

    def test_tanpa_target_sama_sekali_ditolak_dengan_pesan_menyebut_pelaporan(self):
        form = self.form()
        self.assertFalse(form.is_valid())
        self.assertIn("Pelaporan PDLN", form.non_field_errors()[0])

    def test_centang_tampil_di_halaman_tambah_dan_edit_template(self):
        t = template("Template Uji")
        for url in (reverse("pakln:kelola_template"), reverse("pakln:edit_template", args=[t.pk])):
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                self.assertIn('name="untuk_pelaporan_pdln"', html)
                self.assertIn("Tampilkan di Pelaporan PDLN (Pegawai)", html)
                self.assertIn("hanya untuk Pelaporan PDLN", html)                 # teks bantuan

    def test_kolom_target_daftar_template_menampilkan_pelaporan_pdln(self):
        template("Template Uji")
        data = self.client.get(reverse("pakln:templates_data"), {"draw": 1, "start": 0, "length": 10}).json()["data"]
        self.assertIn("Pelaporan PDLN", data[0][1])
        self.assertNotIn(">Pegawai<", data[0][1])

    def test_template_lama_default_tidak_tampil_di_pelaporan(self):
        t = DokumenTemplate.objects.create(nama="Template Lama", file="template_dokumen/lama.pdf")
        self.assertFalse(t.untuk_pelaporan_pdln)
