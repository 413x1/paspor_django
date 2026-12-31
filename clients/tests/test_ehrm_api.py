"""Klien e-HRM melawan server HTTP tiruan di 127.0.0.1, dan penyimpanan `response_ehrm`."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from accounts.models import PegawaiProfile, User
from accounts.sso import masuk_dari_sso
from accounts.tasks import sinkron_ehrm_user
from paspor.integrasi import ehrm

from ..checks import cek_konfigurasi_ehrm
from ..models import ResponseEhrm

NIP = "199912312025011001"


class Server(HTTPServer):
    def atur(self):
        self.permintaan, self.token_sah, self.nomor = [], None, 0
        self.status, self.tolak_token = 200, False
        self.pegawai = {
            "nip": NIP, "nipbaru": NIP, "nama": "Pegawai Fiktif", "jabatan_lengkap": "x" * 185, "jabatan": "Pranata",
            "deskripsi_gol": "Penata Muda", "unor": "Sekretariat Jenderal", "kdunor": "01", "nama_unit": "Pusat Fiktif",
            "email_pu": "fiktif@contoh.invalid", "telphp": "081200000001", "noktp": "FIKTIF-KTP", "password": "FIKTIF-HASH",
        }

    def jumlah(self, metode):
        return sum(1 for m, *_ in self.permintaan if m == metode)


class Penangan(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def kirim(self, status, isi):
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(isi).encode())

    def do_POST(self):
        s = self.server
        badan = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        s.permintaan.append(("POST", self.path, badan))
        if badan["password"] != "RAHASIA-UJI":
            return self.kirim(401, {})
        s.nomor += 1
        s.token_sah = f"TOKEN-{s.nomor}"
        self.kirim(200, {"session_token": s.token_sah})

    def do_GET(self):
        s = self.server
        s.permintaan.append(("GET", self.path))
        if s.tolak_token or self.headers["X-DreamFactory-Session-Token"] != s.token_sah or self.headers["X-DreamFactory-Api-Key"] != "KUNCI-UJI":
            return self.kirim(401, {})
        self.kirim(s.status, s.pegawai)


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "uji-ehrm"}})
class _Basis(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = Server(("127.0.0.1", 0), Penangan)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        basis = f"http://127.0.0.1:{cls.server.server_port}"
        cls._atur = override_settings(
            EHRM_ENABLED=True, EHRM_LOGIN_URL=f"{basis}/user/login", EHRM_EMAIL="uji@contoh.invalid", EHRM_PASSWORD="RAHASIA-UJI",
            EHRM_API_KEY="KUNCI-UJI", EHRM_PEGAWAI_API_URL=f"{basis}/v1/ehrm/pegawai", EHRM_TIMEOUT=5)
        cls._atur.enable()

    @classmethod
    def tearDownClass(cls):
        cls._atur.disable()
        cls.server.shutdown()
        cls.server.server_close()
        super().tearDownClass()

    def setUp(self):
        self.server.atur()
        cache.clear()


class KlienTests(_Basis):
    def test_login_lalu_ambil_dan_simpan_tanpa_password(self):
        data = ehrm.ambil_pegawai(NIP)
        self.assertEqual((data.nama, data.jabatan, data.unit_kerja, data.kode_unit_organisasi, data.email),
                         ("Pegawai Fiktif", "Pranata", "Pusat Fiktif", "01", "fiktif@contoh.invalid"))
        self.assertEqual(self.server.permintaan, [
            ("POST", "/user/login", {"email": "uji@contoh.invalid", "password": "RAHASIA-UJI", "remember_me": False}),
            ("GET", f"/v1/ehrm/pegawai/{NIP}")])
        baris = ResponseEhrm.objects.get(nip=NIP)
        self.assertEqual(baris.data, {k: v for k, v in self.server.pegawai.items() if k != "password"})
        self.assertIsNone(baris.user)

    def test_data_tersimpan_tidak_diminta_lagi_kecuali_segarkan(self):
        ehrm.ambil_pegawai(NIP)
        self.server.pegawai["nama"] = "Nama Baru"
        self.assertEqual(ehrm.ambil_pegawai(NIP).nama, "Pegawai Fiktif")
        self.assertEqual(self.server.jumlah("GET"), 1)
        self.assertEqual(ehrm.ambil_pegawai(NIP, segarkan=True).nama, "Nama Baru")
        self.assertEqual((self.server.jumlah("GET"), self.server.jumlah("POST")), (2, 1))   # token dipakai ulang
        self.assertEqual(ResponseEhrm.objects.count(), 1)

    def test_token_kedaluwarsa_login_ulang_sekali(self):
        ehrm.ambil_pegawai(NIP)
        self.server.token_sah = "SUDAH-DIGANTI"
        self.assertIsNotNone(ehrm.ambil_pegawai(NIP, segarkan=True))
        self.server.tolak_token = True
        self.server.permintaan.clear()
        with self.assertRaises(ehrm.EhrmTidakTersedia):
            ehrm.ambil_pegawai(NIP, segarkan=True)
        self.assertEqual((self.server.jumlah("GET"), self.server.jumlah("POST")), (2, 1))

    def test_gagal_menyegarkan_mempertahankan_data_lama(self):
        ehrm.ambil_pegawai(NIP)
        self.server.status = 500
        with self.assertRaises(ehrm.EhrmTidakTersedia):
            ehrm.ambil_pegawai(NIP, segarkan=True)
        self.assertEqual(ehrm.ambil_pegawai(NIP).nama, "Pegawai Fiktif")

    def test_tidak_ditemukan_dan_nip_tidak_lengkap(self):
        for status, isi in ((404, {}), (200, {}), (200, [])):
            self.server.status, self.server.pegawai = status, isi
            self.assertIsNone(ehrm.ambil_pegawai(NIP))
        self.server.permintaan.clear()
        self.assertIsNone(ehrm.ambil_pegawai("1999"))
        self.assertEqual(self.server.permintaan, [])

    def test_data_orang_lain_atau_daftar_ditolak(self):
        for isi in ({**self.server.pegawai, "nip": "1" * 18, "nipbaru": None}, [self.server.pegawai]):
            self.server.pegawai = isi
            with self.assertRaises(ehrm.EhrmTidakTersedia):
                ehrm.ambil_pegawai(NIP)
        self.assertFalse(ResponseEhrm.objects.exists())

    def test_kredensial_salah_dan_log_tanpa_rahasia(self):
        with override_settings(EHRM_PASSWORD="SALAH-UJI"), self.assertLogs("paspor.integrasi.ehrm", "WARNING") as log:
            with self.assertRaises(ehrm.EhrmTidakTersedia):
                ehrm.ambil_pegawai(NIP)
        self.assertNotIn("SALAH-UJI", "".join(log.output))


class AlurTests(_Basis):
    def sso(self):
        request = RequestFactory().get("/")
        with mock.patch("accounts.sso.login"):
            return masuk_dari_sso(request, sub="1", nip=NIP, klaim={"id": 1, "nip": NIP, "nama": "Dari SSO"})

    def test_login_sso_meminta_sekali_dan_berelasi_ke_user(self):
        user = self.sso()
        self.assertEqual(user.profile.nama, "Pegawai Fiktif")
        self.assertEqual(user.response_ehrm.nip, NIP)
        self.assertEqual(user.ehrm_sinkron_at, user.response_ehrm.diambil_at)
        self.sso()
        self.assertEqual(self.server.jumlah("GET"), 1)
        user.refresh_from_db()
        self.assertEqual(user.ehrm_sinkron_at, ResponseEhrm.objects.get().diambil_at)   # bukan waktu login

    def test_tombol_user_dan_admin_meminta_ulang(self):
        user = self.sso()
        self.server.pegawai["jabatan"] = "Baru"
        sinkron_ehrm_user.apply(args=[user.pk]).get()
        self.assertEqual(PegawaiProfile.objects.get(user=user).jabatan, "Baru")
        self.server.pegawai["jabatan"] = "Lebih Baru"
        self.client.force_login(User.objects.create_user("pakln", role="admin_pakln", no_hp="6281100000099"))
        self.client.post(reverse("pakln:edit_user", args=[user.pk]), {"aksi": "sinkron_ehrm"})
        self.assertEqual(PegawaiProfile.objects.get(user=user).jabatan, "Lebih Baru")
        self.assertEqual(self.server.jumlah("GET"), 3)

    def test_pra_daftar_cek_lalu_simpan_satu_permintaan(self):
        self.client.force_login(User.objects.create_user("pakln", role="admin_pakln", no_hp="6281100000099"))
        for aksi in ("pra_daftar_cek", "pra_daftar_simpan"):
            self.client.post(reverse("pakln:kelola_user"), {"aksi": aksi, "nip": NIP})
        self.assertEqual(self.server.jumlah("GET"), 1)
        self.assertEqual(ResponseEhrm.objects.get().user, User.objects.get(profile__nip=NIP))

    def test_command_hanya_meminta_ulang_dengan_segarkan(self):
        self.sso()
        call_command("sinkron_ehrm", stdout=StringIO())
        self.assertEqual(self.server.jumlah("GET"), 1)
        call_command("sinkron_ehrm", "--segarkan", stdout=StringIO())
        self.assertEqual(self.server.jumlah("GET"), 2)

    def test_pemeriksaan_konfigurasi(self):
        self.assertEqual([w.id for w in cek_konfigurasi_ehrm()], ["clients.W002", "clients.W002"])
        with override_settings(EHRM_API_KEY=""):
            self.assertIn("clients.W001", [w.id for w in cek_konfigurasi_ehrm()])
            self.assertTrue(ehrm.memakai_stub())

    @override_settings(EHRM_ENABLED=False)
    def test_dimatikan_tidak_menghubungi_ehrm(self):
        """Konfigurasi lengkap, tetapi EHRM_ENABLED=False: tidak ada permintaan sama sekali."""
        self.assertTrue(ehrm.memakai_stub())
        self.assertIsNone(ehrm.ambil_pegawai(NIP, segarkan=True))
        self.assertEqual(self.server.permintaan, [])
        self.assertFalse(ResponseEhrm.objects.exists())
        self.assertEqual(cek_konfigurasi_ehrm(), [])
