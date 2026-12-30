"""Server SSO tiruan (tools/sso_tiruan/): perilaku keempat endpoint seperti Pedoman Teknis SSO PU v1.0.

Server dinyalakan di port acak pada 127.0.0.1; tidak ada jaringan luar."""

import base64
import hashlib
import json
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from django.test import SimpleTestCase

from tools.sso_tiruan.server import (
    HOST_IPV6, UMUR_CODE, Konfigurasi, KonfigurasiKurang, ServerTiruan, buat_pendamping_ipv6, muat_konfigurasi,
    muat_pegawai,
)

CLIENT_ID = "PasporUji"
SECRET = "rahasia-uji-sso-tiruan"
REDIRECT = "http://127.0.0.1:8023/auth/callback/sso"
LOGOUT = "http://127.0.0.1:8023/auth/callback/sso/logout"
SCOPE = "email profile roles offline_access"


class _TanpaRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


PEMBUKA = urllib.request.build_opener(_TanpaRedirect)


class _ServerBase(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        konfigurasi = Konfigurasi(
            client_id=CLIENT_ID, client_secret=SECRET, redirect_uris=(REDIRECT,), post_logout_uris=(LOGOUT,),
            pegawai=muat_pegawai(),
        )
        cls.server = ServerTiruan(konfigurasi, port=0, cetak_log=False)
        cls.basis = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.utas = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.utas.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        super().tearDownClass()

    def minta(self, metode, path, data=None, header=None):
        """(status, header, body) tanpa mengikuti redirect."""
        isi = urlencode(data).encode() if isinstance(data, dict) else data
        header = dict(header or {})
        if isinstance(data, dict):
            header.setdefault("Content-Type", "application/x-www-form-urlencoded")
        req = urllib.request.Request(self.basis + path, data=isi, headers=header, method=metode)
        try:
            with PEMBUKA.open(req, timeout=5) as resp:
                return resp.status, resp.headers, resp.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read().decode()

    def param(self, **ubah):
        dasar = {"client_id": CLIENT_ID, "redirect_uri": REDIRECT, "response_type": "code", "scope": SCOPE, "state": "s-123"}
        return {**dasar, **ubah}

    def lokasi(self, header):
        bagian = urlsplit(header["Location"])
        return f"{bagian.scheme}://{bagian.netloc}{bagian.path}", {k: v[0] for k, v in parse_qs(bagian.query).items()}

    def dapat_code(self, pegawai="99901", **ubah):
        status, header, _ = self.minta("POST", "/connect/authorize", {**self.param(**ubah), "pegawai": pegawai})
        self.assertEqual(status, 302)
        return self.lokasi(header)[1]["code"]

    def tukar(self, code, **ubah):
        data = {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                "client_id": CLIENT_ID, "client_secret": SECRET, **ubah}
        status, header, isi = self.minta("POST", "/connect/token", data)
        return status, header, json.loads(isi)


class AuthorizeTests(_ServerBase):
    def test_halaman_login_menampilkan_pita_tiruan_dan_kelima_pegawai_fiktif(self):
        status, _, isi = self.minta("GET", "/connect/authorize?" + urlencode(self.param()))
        self.assertEqual(status, 200)
        self.assertIn("SERVER SSO TIRUAN", isi)
        for nama in ("Dewi Kartika", "Rudi Hartono", "Citra Lestari", "Pegawai Contoh", "Tenaga Pendukung Contoh"):
            self.assertIn(nama, isi)

    def test_client_id_atau_redirect_uri_salah_ditolak_di_halaman_tanpa_redirect(self):
        for ubah in ({"client_id": "lain"}, {"redirect_uri": "http://jahat.invalid/cb"}, {"redirect_uri": REDIRECT + "x"}):
            with self.subTest(ubah=ubah):
                status, header, isi = self.minta("GET", "/connect/authorize?" + urlencode(self.param(**ubah)))
                self.assertEqual(status, 400)
                self.assertNotIn("Location", header)
                self.assertIn("ditolak", isi)

    def test_response_type_salah_dikembalikan_ke_aplikasi_dengan_state(self):
        status, header, _ = self.minta("GET", "/connect/authorize?" + urlencode(self.param(response_type="token")))
        self.assertEqual(status, 302)
        tujuan, q = self.lokasi(header)
        self.assertEqual(tujuan, REDIRECT)
        self.assertEqual((q["error"], q["state"]), ("unsupported_response_type", "s-123"))

    def test_memilih_pegawai_mengirim_code_dan_state_serta_membuat_sesi_sso(self):
        status, header, _ = self.minta("POST", "/connect/authorize", {**self.param(), "pegawai": "99901"})
        self.assertEqual(status, 302)
        tujuan, q = self.lokasi(header)
        self.assertEqual(tujuan, REDIRECT)
        self.assertEqual(q["state"], "s-123")
        self.assertGreaterEqual(len(q["code"]), 32)
        self.assertIn("sso_tiruan_sesi=", header["Set-Cookie"])
        self.assertIn("HttpOnly", header["Set-Cookie"])

    def test_batal_mengembalikan_access_denied(self):
        status, header, _ = self.minta("POST", "/connect/authorize", {**self.param(), "aksi": "batal"})
        self.assertEqual(status, 302)
        self.assertEqual(self.lokasi(header)[1]["error"], "access_denied")


class TokenTests(_ServerBase):
    def test_tukar_code_berhasil_dengan_bentuk_respons_sesuai_pedoman(self):
        status, header, data = self.tukar(self.dapat_code())
        self.assertEqual(status, 200)
        self.assertEqual(set(data), {"access_token", "token_type", "expires_in", "scope", "refresh_token"})
        self.assertEqual((data["token_type"], data["expires_in"], data["scope"]), ("Bearer", 3600, SCOPE))
        self.assertEqual(header["Cache-Control"], "no-store")

    def test_code_hanya_bisa_ditukar_sekali(self):
        code = self.dapat_code()
        self.assertEqual(self.tukar(code)[0], 200)
        status, _, data = self.tukar(code)
        self.assertEqual((status, data["error"]), (400, "invalid_grant"))
        self.assertIn("sudah pernah", data["error_description"])

    def test_secret_salah_ditolak_tanpa_menghabiskan_code(self):
        code = self.dapat_code()
        status, _, data = self.tukar(code, client_secret="salah")
        self.assertEqual((status, data["error"]), (401, "invalid_client"))
        self.assertEqual(self.tukar(code)[0], 200)

    def test_client_id_salah_ditolak(self):
        status, _, data = self.tukar(self.dapat_code(), client_id="lain")
        self.assertEqual((status, data["error"]), (401, "invalid_client"))

    def test_kredensial_lewat_http_basic_diterima(self):
        basic = base64.b64encode(f"{CLIENT_ID}:{SECRET}".encode()).decode()
        data = {"grant_type": "authorization_code", "code": self.dapat_code(), "redirect_uri": REDIRECT}
        status, _, _ = self.minta("POST", "/connect/token", data, {"Authorization": f"Basic {basic}"})
        self.assertEqual(status, 200)

    def test_redirect_uri_berbeda_dengan_saat_authorize_ditolak(self):
        status, _, data = self.tukar(self.dapat_code(), redirect_uri=REDIRECT + "lain/")
        self.assertEqual((status, data["error"]), (400, "invalid_grant"))

    def test_code_tidak_dikenal_dan_grant_type_salah(self):
        self.assertEqual(self.tukar("ngawur")[2]["error"], "invalid_grant")
        self.assertEqual(self.tukar(self.dapat_code(), grant_type="password")[2]["error"], "unsupported_grant_type")

    def test_code_kedaluwarsa_setelah_60_detik(self):
        code = self.dapat_code()
        asli = self.server.simpan.waktu
        self.server.simpan.waktu = lambda: asli() + UMUR_CODE + 1
        try:
            status, _, data = self.tukar(code)
        finally:
            self.server.simpan.waktu = asli
        self.assertEqual((status, data["error"]), (400, "invalid_grant"))
        self.assertIn("kedaluwarsa", data["error_description"])

    def test_body_bukan_form_ditolak(self):
        status, _, isi = self.minta("POST", "/connect/token", b"{}", {"Content-Type": "application/json"})
        self.assertEqual((status, json.loads(isi)["error"]), (400, "invalid_request"))

    def test_pkce_s256_diperiksa_bila_dikirim(self):
        verifier = "v" * 50
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        code = self.dapat_code(code_challenge=challenge, code_challenge_method="S256")
        self.assertEqual(self.tukar(code, code_verifier="salah" * 10)[2]["error"], "invalid_grant")
        code = self.dapat_code(code_challenge=challenge, code_challenge_method="S256")
        self.assertEqual(self.tukar(code, code_verifier=verifier)[0], 200)


class UserinfoTests(_ServerBase):
    def token(self, pegawai):
        return self.tukar(self.dapat_code(pegawai))[2]["access_token"]

    def test_userinfo_datar_lewat_get_dan_post(self):
        akses = self.token("99901")
        for metode in ("GET", "POST"):
            with self.subTest(metode=metode):
                status, _, isi = self.minta(metode, "/connect/userinfo", header={"Authorization": f"Bearer {akses}"})
                self.assertEqual(status, 200)
                data = json.loads(isi)
                self.assertEqual((data["id"], data["nip"], data["kdunit"]), (99901, "900110000000000000", "01130000"))
                self.assertFalse(any(k.startswith("_") for k in data))

    def test_email_null_dan_nip_null_dikirim_apa_adanya(self):
        data = json.loads(self.minta("GET", "/connect/userinfo", header={"Authorization": f"Bearer {self.token('99902')}"})[2])
        self.assertIsNone(data["email"])
        self.assertIsNone(data["email_pu"])
        data = json.loads(self.minta("GET", "/connect/userinfo", header={"Authorization": f"Bearer {self.token('99905')}"})[2])
        self.assertIsNone(data["nip"])

    def test_field_sensitif_palsu_ikut_dikirim_berpenanda_fiktif(self):
        data = json.loads(self.minta("GET", "/connect/userinfo", header={"Authorization": f"Bearer {self.token('99901')}"})[2])
        for field in ("noktp", "npwp", "agama", "scan_ktp", "password"):
            self.assertIn("FIKTIF-", data[field])

    def test_tanpa_token_atau_token_salah_ditolak(self):
        for header in ({}, {"Authorization": "Bearer ngawur"}, {"Authorization": "Basic abc"}):
            with self.subTest(header=header):
                status, h, isi = self.minta("GET", "/connect/userinfo", header=header)
                self.assertEqual((status, json.loads(isi)["error"]), (401, "invalid_token"))
                self.assertIn("Bearer", h["WWW-Authenticate"])


class PendampingIpv6Tests(_ServerBase):
    def test_pendamping_ipv6_hanya_loopback_dan_berbagi_code_dengan_server_utama(self):
        pendamping = buat_pendamping_ipv6(self.server, cetak_log=False)
        if pendamping is None:
            self.skipTest("IPv6 tidak tersedia di mesin ini")
        try:
            self.assertEqual(pendamping.server_address[0], HOST_IPV6)
            self.assertEqual(pendamping.server_address[1], self.server.server_address[1])
            self.assertIs(pendamping.simpan, self.server.simpan)
            code = self.dapat_code()  # diterbitkan lewat 127.0.0.1
            basis, self.basis = self.basis, f"http://[{HOST_IPV6}]:{pendamping.server_address[1]}"
            try:
                status, _, isi = self.tukar(code)  # ditukar lewat ::1
            finally:
                self.basis = basis
            self.assertEqual(status, 200)
            self.assertIn("access_token", isi)
        finally:
            pendamping.shutdown()
            pendamping.server_close()


class LogoutTests(_ServerBase):
    def test_uri_tidak_terdaftar_ditolak(self):
        for uri in ("", "http://jahat.invalid/", LOGOUT + "x"):
            with self.subTest(uri=uri):
                self.assertEqual(self.minta("GET", "/connect/logout?" + urlencode({"post_logout_redirect_uri": uri}))[0], 400)

    def test_konfirmasi_menghapus_sesi_dan_mengirim_postmessage_ke_origin_aplikasi(self):
        self.assertEqual(self.minta("GET", "/connect/logout?" + urlencode({"post_logout_redirect_uri": LOGOUT}))[0], 200)
        status, header, isi = self.minta("POST", "/connect/logout", {"post_logout_redirect_uri": LOGOUT})
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", header["Set-Cookie"])
        self.assertIn("postMessage('SSOWindowClose',asal)", isi)
        self.assertIn('asal="http://127.0.0.1:8023"', isi)
        self.assertIn("location.replace(tujuan)", isi)                          # cadangan bila bukan popup


class KonfigurasiTiruanTests(SimpleTestCase):
    LENGKAP = {"SSO_CLIENT_ID": "A", "SSO_CLIENT_SECRET": SECRET, "SSO_REDIRECT_URI": f"{REDIRECT}, http://x/cb",
               "SSO_POST_LOGOUT_REDIRECT_URI": LOGOUT}

    def test_variabel_kurang_disebut_namanya_tanpa_nilai_secret(self):
        with self.assertRaises(KonfigurasiKurang) as ctx:
            muat_konfigurasi(env={"SSO_CLIENT_SECRET": SECRET}, dotenv=None)
        pesan = str(ctx.exception)
        self.assertIn("SSO_CLIENT_ID", pesan)
        self.assertNotIn("SSO_CLIENT_SECRET", pesan)
        self.assertNotIn(SECRET, pesan)

    def test_environment_mendahului_env_dan_redirect_boleh_beberapa(self):
        with tempfile.TemporaryDirectory() as folder:
            berkas = Path(folder) / ".env"
            berkas.write_text("SSO_CLIENT_ID=dariBerkas\nDJANGO_SECRET_KEY=abaikan\n# SSO_CLIENT_SECRET=komentar\n", encoding="utf-8")
            k = muat_konfigurasi(env={**self.LENGKAP, "SSO_CLIENT_ID": ""}, dotenv=berkas)
            self.assertEqual(k.client_id, "dariBerkas")
            k = muat_konfigurasi(env=self.LENGKAP, dotenv=berkas)
            self.assertEqual(k.client_id, "A")
        self.assertEqual(k.redirect_uris, (REDIRECT, "http://x/cb"))

    def test_server_hanya_mendengarkan_localhost(self):
        server = ServerTiruan(muat_konfigurasi(env=self.LENGKAP, dotenv=None), port=0, cetak_log=False)
        try:
            self.assertEqual(server.server_address[0], "127.0.0.1")
            self.assertTrue(server.alamat.startswith("http://localhost:"))
        finally:
            server.server_close()

    def test_data_pegawai_fiktif_mencakup_lima_skenario(self):
        pegawai = muat_pegawai()
        self.assertEqual(sorted(pegawai), ["99901", "99902", "99903", "99904", "99905"])
        self.assertIsNone(pegawai["99902"]["email"])
        self.assertIsNone(pegawai["99905"]["nip"])
        self.assertEqual(len({p["nip"] for p in pegawai.values()}), 5)
