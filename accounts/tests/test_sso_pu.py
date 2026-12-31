"""Login SSO PU (Tahap 3): adaptor `accounts/sso_pu.py` diuji ujung ke ujung melawan server SSO tiruan
(tools/sso_tiruan/) yang dinyalakan di port acak pada 127.0.0.1. Tanpa jaringan luar."""

import json
import logging
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from unittest import mock
from urllib.parse import parse_qsl, urlencode, urlsplit

from django.contrib.messages import get_messages
from django.contrib.sessions.models import Session
from django.core import serializers
from django.test import TestCase, override_settings
from django.urls import reverse

from logs.models import ActivityLog
from tools.sso_tiruan.server import Konfigurasi, ServerTiruan, muat_pegawai

from .. import sso_pu
from ..models import PegawaiProfile, ResponseSso, User

CLIENT_ID = "PasporUji"
SECRET = "rahasia-uji-adaptor-sso"
REDIRECT = "http://127.0.0.1:8023/auth/callback/sso"
LOGOUT = "http://127.0.0.1:8023/auth/callback/sso/logout"
NIP_DEWI, NIP_RUDI, NIP_CITRA, NIP_ADMIN = "900110000000000000", "900120000000000000", "199001012015031001", "900130000000000000"


class _TanpaRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


PEMBUKA = urllib.request.build_opener(_TanpaRedirect)


def port_kosong():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Penampung(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.isi = []

    def emit(self, record):
        self.isi.append(f"{record.name} {record.getMessage()} {record.exc_text or ''}")


class _SsoPuBase(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        pegawai = muat_pegawai()
        pegawai["99906"] = {
            "id": 99906, "nip": NIP_ADMIN, "nama": "Admin Fiktif", "nama_lengkap": "Admin Fiktif", "username": "admin.fiktif",
            "email": None, "email_pu": None, "nmstatus_pegawai": "PNS", "kdunit": "01130000",
            "nama_unit": "Unit Fiktif", "unor": "Sekretariat Jenderal", "jabatan": None,
        }
        konfigurasi = Konfigurasi(CLIENT_ID, SECRET, (REDIRECT,), (LOGOUT,), pegawai)
        cls.server = ServerTiruan(konfigurasi, port=0, cetak_log=False)
        cls.basis = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls._sso = override_settings(
            EHRM_ENABLED=False, SSO_ENABLED=True, SSO_BASE_URL=cls.basis, SSO_CLIENT_ID=CLIENT_ID, SSO_CLIENT_SECRET=SECRET,
            SSO_REDIRECT_URI=REDIRECT, SSO_POST_LOGOUT_REDIRECT_URI=LOGOUT, SSO_TIMEOUT=5, SSO_PKCE=False,
        )
        cls._sso.enable()

    @classmethod
    def tearDownClass(cls):
        cls._sso.disable()
        cls.server.shutdown()
        cls.server.server_close()
        super().tearDownClass()

    def setUp(self):
        self.dewi = self.pegawai("pegawai.setjen1", NIP_DEWI, "Dewi Kartika")
        self.rudi = self.pegawai("pegawai.setjen2", NIP_RUDI, "Rudi Hartono")

    def pegawai(self, username, nip, nama, **kolom):
        user = User.objects.create_user(username, password="Lama-Rahasia#1", role="pegawai", **kolom)
        PegawaiProfile.objects.create(user=user, nip=nip, nama=nama, jabatan="Staf", pangkat_golongan="III-a", unit_kerja="Biro")
        return user

    # ---- langkah alur

    def mulai(self):
        resp = self.client.get(reverse("sso_login"))
        self.assertEqual(resp.status_code, 302)
        url = resp["Location"]
        self.assertTrue(url.startswith(f"{self.basis}/connect/authorize?"), url)
        return dict(parse_qsl(urlsplit(url).query))

    def pilih_di_sso(self, param, pegawai):
        """Meniru browser memilih pegawai di halaman SSO tiruan; mengembalikan query callback."""
        req = urllib.request.Request(
            f"{self.basis}/connect/authorize", data=urlencode({**param, "pegawai": pegawai}).encode(), method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            PEMBUKA.open(req, timeout=5)
        except urllib.error.HTTPError as exc:
            lokasi = urlsplit(exc.headers["Location"])
        self.assertEqual(f"{lokasi.scheme}://{lokasi.netloc}{lokasi.path}", REDIRECT)
        return dict(parse_qsl(lokasi.query))

    def callback(self, query):
        return self.client.get(reverse("sso_callback"), query)

    def login_sso(self, pegawai, **ubah):
        query = {**self.pilih_di_sso(self.mulai(), pegawai), **ubah}
        return self.callback(query), query

    def pesan(self, resp):
        return [str(m) for m in get_messages(resp.wsgi_request)]

    def assertDitolak(self, resp, pesan):
        self.assertRedirects(resp, reverse("login"), fetch_redirect_response=False)
        self.assertIn(pesan, " ".join(self.pesan(resp)))
        self.assertNotIn("_auth_user_id", self.client.session)

    def assertMasukSebagai(self, resp, user):
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)
        self.assertIs(self.client.session[sso_pu.SESI_LOGIN_SSO_PU], True)


class MulaiLoginTests(_SsoPuBase):
    def test_tombol_sso_mengarah_ke_authorize_dengan_parameter_pedoman(self):
        param = self.mulai()
        self.assertEqual(
            {k: param[k] for k in ("client_id", "redirect_uri", "response_type", "scope")},
            {"client_id": CLIENT_ID, "redirect_uri": REDIRECT, "response_type": "code", "scope": "email profile roles offline_access"},
        )
        self.assertGreaterEqual(len(param["state"]), 32)
        self.assertNotIn("code_challenge", param)
        self.assertEqual(self.client.session[sso_pu.SESI_STATE]["state"], param["state"])

    def test_state_berbeda_setiap_kali(self):
        self.assertNotEqual(self.mulai()["state"], self.mulai()["state"])

    def test_pengguna_yang_sudah_login_diarahkan_ke_beranda(self):
        self.client.force_login(self.dewi)
        self.assertRedirects(self.client.get(reverse("sso_login")), reverse("home"), fetch_redirect_response=False)

    @override_settings(SSO_BASE_URL="")
    def test_konfigurasi_belum_lengkap_kembali_ke_login_dengan_pesan(self):
        self.assertDitolak(self.client.get(reverse("sso_login")), "belum dikonfigurasi")

    @override_settings(SSO_ENABLED=False, DEBUG=False)
    def test_callback_404_saat_sso_mati(self):
        self.assertEqual(self.callback({"code": "x", "state": "y"}).status_code, 404)


class LoginBerhasilTests(_SsoPuBase):
    def test_pegawai_terdaftar_masuk_dan_akunnya_ditautkan(self):
        resp, _ = self.login_sso("99901")
        self.assertMasukSebagai(resp, self.dewi)
        self.dewi.refresh_from_db()
        self.assertEqual(self.dewi.sso_sub, "99901")
        self.assertTrue(self.dewi.check_password("Lama-Rahasia#1"))                 # login lama tetap berlaku
        self.assertTrue(ActivityLog.objects.filter(aktivitas=ActivityLog.Aktivitas.LOGIN_SSO, user=self.dewi).exists())
        self.assertNotIn(sso_pu.SESI_STATE, self.client.session)

    def test_login_kedua_dikenali_lewat_id_sso(self):
        self.login_sso("99901")
        self.client.post(reverse("logout"))
        PegawaiProfile.objects.filter(user=self.dewi).update(nip="900110000000000099")  # NIP berubah pun tetap dikenali
        jumlah = User.objects.count()
        resp, _ = self.login_sso("99901")
        self.assertMasukSebagai(resp, self.dewi)
        self.assertEqual(User.objects.count(), jumlah)

    def test_email_null_tidak_menyebabkan_error(self):
        resp, _ = self.login_sso("99902")
        self.assertMasukSebagai(resp, self.rudi)

    def test_pegawai_di_ehrm_tanpa_akun_dibuatkan_akun_pegawai(self):
        resp, _ = self.login_sso("99903")
        user = User.objects.get(profile__nip=NIP_CITRA)
        self.assertMasukSebagai(resp, user)
        self.assertEqual((user.role, user.sso_sub, user.sumber_akun), ("pegawai", "99903", User.SumberAkun.SSO))
        self.assertFalse(user.has_usable_password())

    def test_pegawai_di_luar_ehrm_dibuatkan_akun_dari_userinfo(self):
        resp, _ = self.login_sso("99904")
        user = User.objects.get(sso_sub="99904")
        self.assertMasukSebagai(resp, user)
        self.assertEqual((user.profile.nama, user.profile.pangkat_golongan, user.no_hp),
                         ("Pegawai Contoh, S.T.", "Pembina Utama Muda", "6281200000001"))
        self.assertEqual(user.response_sso.data["notelp"], "021-0000000")

    @override_settings(SSO_PKCE=True)
    def test_pkce_s256_dikirim_dan_diterima(self):
        param = self.mulai()
        self.assertEqual(param["code_challenge_method"], "S256")
        self.assertMasukSebagai(self.callback(self.pilih_di_sso(param, "99901")), self.dewi)

    def test_login_username_password_tetap_berfungsi(self):
        resp = self.client.post(reverse("login"), {"username": "pegawai.setjen1", "password": "Lama-Rahasia#1"})
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        self.assertNotIn(sso_pu.SESI_LOGIN_SSO_PU, self.client.session)


class LoginPopupTests(_SsoPuBase):
    def mulai(self):
        resp = self.client.get(reverse("sso_login"), {"popup": "1"})
        return dict(parse_qsl(urlsplit(resp["Location"]).query))

    def assertPopup(self, resp, hasil):
        self.assertTemplateUsed(resp, "registration/sso_popup_selesai.html")
        self.assertContains(resp, f'data-hasil="{hasil}"')
        self.assertEqual(resp["Cross-Origin-Opener-Policy"], "unsafe-none")

    def test_berhasil_memberi_tahu_halaman_login(self):
        resp, _ = self.login_sso("99901")
        self.assertPopup(resp, "berhasil")
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.dewi.pk)

    def test_gagal_pesannya_tampil_di_halaman_login(self):
        self.mulai()
        self.assertPopup(self.callback({"error": "access_denied"}), "gagal")
        self.assertContains(self.client.get(reverse("login")), sso_pu.PESAN_DIBATALKAN)

    def test_sudah_login_langsung_selesai(self):
        self.client.force_login(self.dewi)
        self.assertPopup(self.client.get(reverse("sso_login"), {"popup": "1"}), "berhasil")

    def test_popup_hanya_untuk_sso_pu(self):
        self.assertContains(self.client.get(reverse("login")), "data-sso-popup class")
        with override_settings(SSO_ENABLED=False, DEBUG=True):
            self.assertNotContains(self.client.get(reverse("login")), "data-sso-popup class")


class LoginDitolakTests(_SsoPuBase):
    def test_tanpa_nip_ditolak_dan_tidak_dibuatkan_akun(self):
        jumlah = User.objects.count()
        self.assertDitolak(self.login_sso("99905")[0], sso_pu.PESAN_TANPA_NIP)
        self.assertEqual(User.objects.count(), jumlah)
        self.assertFalse(ResponseSso.objects.exists())
        self.assertTrue(ActivityLog.objects.filter(
            aktivitas=ActivityLog.Aktivitas.LOGIN_GAGAL, deskripsi__startswith="Login SSO gagal").exists())

    def test_akun_admin_ditolak_tanpa_ditautkan_dan_dicatat_sekali(self):
        admin = self.pegawai("admin.fiktif", NIP_ADMIN, "Admin Fiktif", is_staff=True)
        self.assertDitolak(self.login_sso("99906")[0], "Akun admin tidak dapat masuk lewat SSO")
        admin.refresh_from_db()
        self.assertIsNone(admin.sso_sub)
        self.assertEqual(ActivityLog.objects.filter(aktivitas=ActivityLog.Aktivitas.LOGIN_GAGAL).count(), 1)

    def test_akun_nonaktif_ditolak(self):
        User.objects.filter(pk=self.dewi.pk).update(is_active=False)
        self.assertDitolak(self.login_sso("99901")[0], "dinonaktifkan")

    def test_state_salah_ditolak(self):
        self.assertDitolak(self.login_sso("99901", state="state-palsu")[0], sso_pu.PESAN_STATE)

    def test_callback_tanpa_memulai_login_ditolak(self):
        query = self.pilih_di_sso(self.mulai(), "99901")
        self.client.cookies.clear()                                                  # browser lain / sesi baru
        self.assertDitolak(self.callback(query), sso_pu.PESAN_STATE)

    def test_state_kedaluwarsa_ditolak(self):
        query = self.pilih_di_sso(self.mulai(), "99901")
        with mock.patch("accounts.sso_pu.time.time", return_value=time.time() + sso_pu.UMUR_STATE + 1):
            self.assertDitolak(self.callback(query), sso_pu.PESAN_STATE)

    def test_callback_yang_sama_diulang_ditolak(self):
        resp, query = self.login_sso("99901")
        self.assertMasukSebagai(resp, self.dewi)
        self.client.post(reverse("logout"))
        self.assertDitolak(self.callback(query), sso_pu.PESAN_STATE)

    def test_code_dipakai_ulang_ditolak(self):
        _, lama = self.login_sso("99901")
        self.client.post(reverse("logout"))
        state_baru = self.mulai()["state"]
        self.assertDitolak(self.callback({"code": lama["code"], "state": state_baru}), sso_pu.PESAN_CODE)

    def test_secret_salah_ditolak(self):
        with override_settings(SSO_CLIENT_SECRET="secret-salah"):
            self.assertDitolak(self.login_sso("99901")[0], sso_pu.PESAN_KLIEN)

    def test_server_sso_tidak_dapat_dihubungi(self):
        with override_settings(SSO_BASE_URL=f"http://127.0.0.1:{port_kosong()}"):
            resp = self.client.get(reverse("sso_login"))
            state = dict(parse_qsl(urlsplit(resp["Location"]).query))["state"]
            self.assertDitolak(self.callback({"code": "apa-saja", "state": state}), sso_pu.PESAN_TIDAK_TERHUBUNG)

    def test_dibatalkan_di_sso_dan_galat_lain(self):
        state = self.mulai()["state"]
        self.assertDitolak(self.callback({"error": "access_denied", "state": state}), sso_pu.PESAN_DIBATALKAN)
        state = self.mulai()["state"]
        self.assertDitolak(self.callback({"error": "server_error", "state": state}), sso_pu.PESAN_DITOLAK_SSO)


class LogoutSsoTests(_SsoPuBase):
    def url_logout_sso(self):
        return f"{self.basis}/connect/logout?{urlencode({'post_logout_redirect_uri': LOGOUT})}"

    def data_halaman(self):
        """Isi <script id="data-logout-sso"> di halaman beranda, atau None."""
        resp = self.client.get(reverse("home"), follow=True)
        self.assertEqual(resp.status_code, 200)
        cocok = re.search(r'<script id="data-logout-sso" type="application/json">(.*?)</script>', resp.content.decode())
        return json.loads(cocok.group(1)) if cocok else None

    def test_halaman_memuat_alamat_logout_sso_untuk_sesi_sso(self):
        self.login_sso("99901")
        self.assertEqual(self.data_halaman(), {"url": self.url_logout_sso(), "origin": self.basis})

    def test_sesi_login_password_tidak_memuat_logout_sso(self):
        self.client.post(reverse("login"), {"username": "pegawai.setjen1", "password": "Lama-Rahasia#1"})
        self.assertIsNone(self.data_halaman())
        self.assertRedirects(self.client.post(reverse("logout")), reverse("login"), fetch_redirect_response=False)

    def test_tanpa_popup_sesi_berakhir_lalu_dialihkan_ke_logout_sso(self):
        self.login_sso("99901")
        resp = self.client.post(reverse("logout"))
        self.assertRedirects(resp, self.url_logout_sso(), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertTrue(ActivityLog.objects.filter(aktivitas=ActivityLog.Aktivitas.LOGOUT, user=self.dewi).exists())
        with PEMBUKA.open(resp["Location"], timeout=5) as halaman:  # post_logout_redirect_uri diterima SSO
            self.assertEqual(halaman.status, 200)

    def test_setelah_popup_sso_selesai_kembali_ke_login(self):
        self.login_sso("99901")
        resp = self.client.post(reverse("logout"), {"sso_selesai": "1"})
        self.assertRedirects(resp, reverse("login"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_rute_sama_persis_dengan_uri_terdaftar(self):
        self.assertEqual(reverse("sso_callback"), urlsplit(REDIRECT).path)
        self.assertEqual(reverse("sso_logout_callback"), urlsplit(LOGOUT).path)

    def test_kembali_dari_logout_sso_ke_halaman_login(self):
        self.assertRedirects(self.client.get(urlsplit(LOGOUT).path), reverse("login"))

    def test_kembali_dari_logout_sso_mengakhiri_sesi_sso_yang_tersisa(self):
        self.login_sso("99901")
        self.assertRedirects(self.client.get(urlsplit(LOGOUT).path), reverse("login"))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_kembali_dari_logout_sso_tidak_mengakhiri_sesi_password(self):
        self.client.post(reverse("login"), {"username": "pegawai.setjen1", "password": "Lama-Rahasia#1"})
        self.client.get(urlsplit(LOGOUT).path)
        self.assertIn("_auth_user_id", self.client.session)

    def test_logout_saat_sso_dimatikan_tidak_ke_sso(self):
        self.login_sso("99901")
        with override_settings(SSO_ENABLED=False):
            resp = self.client.post(reverse("logout"))
        self.assertRedirects(resp, reverse("login"), fetch_redirect_response=False)


class DataSensitifTests(_SsoPuBase):
    def test_token_dan_field_sensitif_tidak_tersimpan_maupun_tercatat(self):
        penampung = _Penampung()
        akar = logging.getLogger()
        level_lama = akar.level
        akar.addHandler(penampung)
        akar.setLevel(logging.DEBUG)
        try:
            _, q1 = self.login_sso("99901")
            self.client.post(reverse("logout"))
            _, q2 = self.login_sso("99903")
            self.client.post(reverse("logout"))
            self.login_sso("99904")
            self.client.post(reverse("logout"))
            self.login_sso("99901", state="palsu")
            self.callback({"code": q1["code"], "state": self.mulai()["state"]})   # code dipakai ulang -> log teknis
        finally:
            akar.removeHandler(penampung)
            akar.setLevel(level_lama)

        log = "\n".join(penampung.isi)
        self.assertIn("SSO PU token ditolak: HTTP 400 invalid_grant", log)   # penampung log memang bekerja
        self.assertNotIn("FIKTIF-", log)
        for rahasia in (SECRET, q1["code"], q2["code"]):
            self.assertNotIn(rahasia, log)

        tersimpan = serializers.serialize("json", [
            *User.objects.all(), *PegawaiProfile.objects.all(), *ActivityLog.objects.all(),
        ])
        tersimpan += "".join(str(s.get_decoded()) for s in Session.objects.all())
        self.assertNotIn("FIKTIF-", tersimpan)
        for kata in ("access_token", "refresh_token", "noktp", "npwp", SECRET, q1["code"]):
            self.assertNotIn(kata, tersimpan)

        # Data pribadi hanya ada di tabel response_sso, dan hash password tidak disimpan sama sekali.
        respons = ResponseSso.objects.get(user=self.dewi).data
        self.assertEqual(respons["noktp"], "FIKTIF-KTP-99901")
        self.assertNotIn("password", respons)
