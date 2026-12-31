"""Data User Info SSO (pemetaan & tabel response_sso) dan sinkron e-HRM dari Profil lewat Celery."""

from datetime import timedelta
from unittest import mock

from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from logs.models import ActivityLog
from paspor.integrasi import ehrm
from paspor.models import UnitOrganisasi

from ..ehrm_sync import BATAS_ANTRE
from ..models import PegawaiProfile, ResponseSso, User
from ..sso import SsoGagal, masuk_dari_sso
from ..tasks import sinkron_ehrm_user

NIP = "197912172005021001"
INFO = {   # bentuk contoh di pedoman, nilai fiktif
    "id": 12345, "nip": NIP, "username": "fiktif12", "nama": "Pegawai Fiktif, S.T.", "nama_lengkap": "Pegawai Fiktif", "email": None,
    "email_pu": None, "kdunor": "01", "unor": "Sekretariat Jenderal", "nama_unit": "Pusat Data", "unker": "Pusat Data, Setjen",
    "jabatan_lengkap": None, "jabatan": None, "deskripsi_gol": "Pembina Utama Muda", "telphp": None, "notelp": "021-0000000",
    "noktp": "FIKTIF-KTP", "password": "FIKTIF-HASH",
}
DATA_EHRM = ehrm.DataPegawai(nip=NIP, nama="Nama e-HRM", jabatan="Kepala", unit_kerja="Unit e-HRM")
S = User.StatusSinkron
API = override_settings(
    EHRM_ENABLED=True, EHRM_LOGIN_URL="https://ehrm.contoh.invalid/login", EHRM_EMAIL="a@contoh.invalid", EHRM_PASSWORD="x", EHRM_API_KEY="k",
    EHRM_PEGAWAI_API_URL="https://ehrm.contoh.invalid/pegawai")


class PemetaanUserInfoTests(TestCase):
    def setUp(self):
        for kode, nama in (("01", "Sekretariat Jenderal"), ("06", "Direktorat Jenderal Bina Marga")):
            UnitOrganisasi.objects.update_or_create(code=kode, defaults={"alias": kode, "name": nama})

    def petakan(self, **ubah):
        return ehrm.petakan(NIP, {**INFO, **ubah})

    def test_contoh_pedoman_dengan_banyak_null(self):
        self.assertEqual(self.petakan(), ehrm.DataPegawai(
            nip=NIP, nama="Pegawai Fiktif, S.T.", pangkat_golongan="Pembina Utama Muda", username="fiktif12", unit_kerja="Pusat Data",
            kode_unit_organisasi="01"))

    def test_urutan_cadangan(self):
        d = self.petakan(nama=None, jabatan="Staf", nama_unit="", email_pu="bukan-email", email="a@contoh.invalid", telphp="0812-0000-0001")
        self.assertEqual((d.nama, d.jabatan, d.unit_kerja, d.email, d.no_hp),
                         ("Pegawai Fiktif", "Staf", "Pusat Data, Setjen", "a@contoh.invalid", "0812-0000-0001"))
        self.assertEqual(self.petakan(jabatan_lengkap="Kepala X", jabatan="Kepala").jabatan, "Kepala X")

    def test_unit_dari_nama_lalu_kode(self):
        self.assertEqual(self.petakan(unor="Direktorat Jenderal Bina Marga").kode_unit_organisasi, "06")
        self.assertEqual(self.petakan(unor=None, kdunor=6).kode_unit_organisasi, "06")
        self.assertEqual(self.petakan(unor=None, kdunor=None).kode_unit_organisasi, "")

    def test_teks_panjang_dipotong(self):
        self.assertEqual(len(self.petakan(jabatan="x" * 500).jabatan), 150)
        self.assertEqual(self.petakan(jabatan_lengkap="x" * 185, jabatan="Kepala").jabatan, "Kepala")


@override_settings(EHRM_ENABLED=False)   # tidak mengikuti .env
class SumberDataLoginTests(TestCase):
    def masuk(self, nip=NIP, info=INFO):
        request = RequestFactory().get("/")
        request.session = self.client.session
        with mock.patch("accounts.sso.login"):
            return masuk_dari_sso(request, sub="12345", nip=nip, klaim=info)

    def test_ehrm_belum_ada_akun_dibuat_dari_userinfo_dan_respons_direkam(self):
        user = self.masuk()
        self.assertEqual((user.username, user.role, user.profile.nama), ("fiktif12", "pegawai", INFO["nama"]))
        self.assertFalse(user.has_usable_password())
        self.assertIsNone(user.ehrm_sinkron_at)
        respons = ResponseSso.objects.get(user=user)
        self.assertEqual((respons.sso_id, respons.nip), ("12345", NIP))
        self.assertEqual(respons.data, {k: v for k, v in INFO.items() if k != "password"})

    def test_login_berikutnya_memperbarui_baris_yang_sama(self):
        user = self.masuk()
        self.masuk(info={**INFO, "jabatan": "Baru", "nama": None, "nama_lengkap": None})
        self.assertEqual(ResponseSso.objects.get(user=user).data["jabatan"], "Baru")
        profil = PegawaiProfile.objects.get(user=user)
        self.assertEqual((profil.jabatan, profil.nama), ("Baru", INFO["nama"]))   # null tidak menimpa

    def test_data_stub_ehrm_tidak_dipakai_untuk_pengguna_sso(self):
        nip = "199001012015031001"   # ada di stub
        self.assertEqual(self.masuk(nip, {**INFO, "nip": nip}).profile.nama, INFO["nama"])

    @API
    def test_ehrm_tersedia_menjadi_sumber_utama(self):
        with mock.patch.object(ehrm, "ambil_pegawai", return_value=DATA_EHRM):
            user = self.masuk()
        self.assertEqual(user.profile.nama, "Nama e-HRM")
        self.assertIsNotNone(user.ehrm_sinkron_at)
        self.assertTrue(ResponseSso.objects.filter(user=user).exists())

    @API
    def test_ehrm_gangguan_atau_nip_tidak_ada_memakai_userinfo(self):
        for perilaku in ({"side_effect": ehrm.EhrmTidakTersedia("down")}, {"return_value": None}):
            with self.subTest(perilaku), mock.patch.object(ehrm, "ambil_pegawai", **perilaku):
                User.objects.all().delete()
                self.assertEqual(self.masuk().profile.nama, INFO["nama"])

    def test_nip_terlalu_panjang_ditolak(self):
        with self.assertRaises(SsoGagal):
            self.masuk("1" * 21)
        self.assertFalse(User.objects.exists())


class _PegawaiSso(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("peg", password="x", role="pegawai", sso_sub="12345")
        PegawaiProfile.objects.create(user=self.user, nip=NIP, nama="Lama", jabatan="Staf", pangkat_golongan="III-a", unit_kerja="A")
        self.client.force_login(self.user)

    def status(self):
        self.user.refresh_from_db()
        return self.user.ehrm_sinkron_status


@override_settings(EHRM_ENABLED=False)   # tidak mengikuti .env
class TombolProfilTests(_PegawaiSso):
    TOMBOL = "Sinkronkan dengan e-HRM"

    def minta(self, **kw):
        with mock.patch.object(sinkron_ehrm_user.app, "connection_for_write"), \
                mock.patch.object(sinkron_ehrm_user, "apply_async", **kw) as kirim:
            resp = self.client.post(reverse("profil"), {"aksi": "sinkron_ehrm"}, follow=True)
        return resp, kirim

    def test_tombol_nonaktif_bila_ehrm_belum_tersedia(self):
        resp = self.client.get(reverse("profil"))
        self.assertContains(resp, self.TOMBOL)
        self.assertContains(resp, "Sinkronisasi e-HRM belum tersedia.")
        resp, kirim = self.minta()
        kirim.assert_not_called()
        self.assertEqual(self.status(), "")

    @API
    def test_bukan_akun_sso_tidak_bisa(self):
        User.objects.filter(pk=self.user.pk).update(sso_sub=None)
        self.assertNotContains(self.client.get(reverse("profil")), self.TOMBOL)
        resp, kirim = self.minta()
        kirim.assert_not_called()
        self.assertContains(resp, "hanya untuk akun SSO")

    @API
    def test_tanpa_nip_tidak_bisa(self):
        self.user.profile.delete()
        self.assertNotContains(self.client.get(reverse("profil")), self.TOMBOL)

    @API
    def test_diantrekan_sekali_walau_diklik_dua_kali(self):
        resp, kirim = self.minta()
        self.assertEqual(kirim.call_args.kwargs["args"], [self.user.pk])
        self.assertContains(resp, "sedang diproses")
        self.assertEqual(self.status(), S.ANTRE)
        resp, kirim = self.minta()
        kirim.assert_not_called()
        self.assertContains(resp, "masih diproses")

    @API
    def test_antrean_macet_boleh_diulang(self):
        User.objects.filter(pk=self.user.pk).update(
            ehrm_sinkron_status=S.ANTRE, ehrm_sinkron_diminta_at=timezone.now() - BATAS_ANTRE - timedelta(seconds=1))
        self.minta()[1].assert_called_once()

    @API
    def test_broker_mati_ditandai_gagal(self):
        with self.assertLogs("accounts.ehrm_sync", "ERROR"):
            resp, _ = self.minta(side_effect=ConnectionError("redis mati"))
        self.assertContains(resp, "tidak dapat dijalankan")
        self.assertEqual(self.status(), S.GAGAL)


@API
class TaskSinkronTests(_PegawaiSso):
    def test_berhasil(self):
        with mock.patch.object(ehrm, "ambil_pegawai", return_value=DATA_EHRM):
            sinkron_ehrm_user.apply(args=[self.user.pk]).get()
        self.assertEqual(self.status(), S.BERHASIL)
        self.assertEqual(self.user.profile.nama, "Nama e-HRM")
        self.assertIsNotNone(self.user.ehrm_sinkron_at)
        self.assertTrue(ActivityLog.objects.filter(aktivitas=ActivityLog.Aktivitas.SINKRON_EHRM, user=self.user).exists())

    def test_nip_tidak_ditemukan(self):
        with mock.patch.object(ehrm, "ambil_pegawai", return_value=None):
            sinkron_ehrm_user.apply(args=[self.user.pk]).get()
        self.assertEqual(self.status(), S.GAGAL)

    def test_gangguan_diulang_lalu_gagal(self):
        with mock.patch.object(ehrm, "ambil_pegawai", side_effect=ehrm.EhrmTidakTersedia("down")) as ambil:
            sinkron_ehrm_user.apply(args=[self.user.pk])
        self.assertEqual(ambil.call_count, 4)
        self.assertEqual(self.status(), S.GAGAL)
        self.assertEqual(ActivityLog.objects.filter(aktivitas=ActivityLog.Aktivitas.SINKRON_EHRM_GAGAL).count(), 1)

    @override_settings(EHRM_API_KEY="")
    def test_data_stub_tidak_menimpa(self):
        sinkron_ehrm_user.apply(args=[self.user.pk]).get()
        self.assertEqual(self.status(), S.GAGAL)
        self.assertEqual(self.user.profile.nama, "Lama")
