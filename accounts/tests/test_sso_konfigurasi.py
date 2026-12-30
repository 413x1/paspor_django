"""Konfigurasi login SSO PU (Tahap 1): pemeriksaan `manage.py check` dan contoh `.env.example`."""

from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from accounts.checks import cek_konfigurasi_sso

RAHASIA = "rahasia-uji-jangan-tampil"
LENGKAP = {
    "SSO_ENABLED": True,
    "SSO_BASE_URL": "http://127.0.0.1:9000",
    "SSO_CLIENT_ID": "PasporLokal",
    "SSO_CLIENT_SECRET": RAHASIA,
    "SSO_REDIRECT_URI": "http://127.0.0.1:8023/auth/callback/sso",
    "SSO_POST_LOGOUT_REDIRECT_URI": "http://127.0.0.1:8023/auth/callback/sso/logout",
}


def kode(pesan):
    return [p.id for p in pesan]


class PemeriksaanKonfigurasiSsoTests(SimpleTestCase):
    @override_settings(SSO_ENABLED=False, SSO_BASE_URL="", SSO_CLIENT_SECRET="")
    def test_sso_mati_tidak_diperiksa(self):
        self.assertEqual(cek_konfigurasi_sso(), [])

    @override_settings(**LENGKAP)
    def test_konfigurasi_lengkap_di_localhost_lolos(self):
        self.assertEqual(cek_konfigurasi_sso(), [])

    @override_settings(**{**LENGKAP, "SSO_CLIENT_SECRET": "", "SSO_REDIRECT_URI": ""})
    def test_variabel_wajib_kosong_disebut_namanya(self):
        pesan = cek_konfigurasi_sso()
        self.assertEqual(kode(pesan), ["accounts.E001"])
        self.assertIn("SSO_CLIENT_SECRET", pesan[0].msg)
        self.assertIn("SSO_REDIRECT_URI", pesan[0].msg)
        self.assertNotIn("SSO_CLIENT_ID", pesan[0].msg)

    @override_settings(**{**LENGKAP, "SSO_BASE_URL": "sso.pu.go.id"})
    def test_url_tanpa_skema_ditolak(self):
        self.assertEqual(kode(cek_konfigurasi_sso()), ["accounts.E002"])

    @override_settings(**{**LENGKAP, "SSO_BASE_URL": "http://sso.contoh.go.id"})
    def test_http_di_luar_localhost_diberi_peringatan(self):
        self.assertEqual(kode(cek_konfigurasi_sso()), ["accounts.W001"])

    @override_settings(**{**LENGKAP, "SSO_BASE_URL": "https://sso.contoh.go.id"})
    def test_https_lolos(self):
        self.assertEqual(cek_konfigurasi_sso(), [])

    @override_settings(**{**LENGKAP, "SSO_BASE_URL": "x", "SSO_CLIENT_ID": "", "SSO_REDIRECT_URI": "http://contoh.go.id/cb"})
    def test_pesan_tidak_pernah_memuat_nilai_secret(self):
        pesan = cek_konfigurasi_sso()
        self.assertTrue(pesan)
        for p in pesan:
            self.assertNotIn(RAHASIA, f"{p.msg} {p.hint}")


class ContohEnvSsoTests(SimpleTestCase):
    def setUp(self):
        self.isi = (Path(settings.BASE_DIR) / ".env.example").read_text(encoding="utf-8")

    def test_variabel_baru_tersedia_dan_secret_kosong(self):
        for nama in ("SSO_ENABLED=False", "SSO_BASE_URL=", "SSO_CLIENT_ID=", "SSO_REDIRECT_URI=",
                     "SSO_POST_LOGOUT_REDIRECT_URI=", "SSO_SCOPES=", "SSO_TIMEOUT=", "SSO_PKCE="):
            self.assertIn(nama, self.isi)
        self.assertRegex(self.isi, r"(?m)^SSO_CLIENT_SECRET=\s*$")

    def test_variabel_lama_dihapus_dan_tidak_menunjuk_sso_pu(self):
        for lama in ("SSO_PROTOCOL", "SSO_ISSUER_URL", "SSO_NIP_CLAIM"):
            self.assertNotIn(lama, self.isi)
        self.assertNotRegex(self.isi, r"(?m)^SSO_BASE_URL=.*sso\.pu\.go\.id")
