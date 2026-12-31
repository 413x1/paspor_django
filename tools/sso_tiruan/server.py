"""
Server SSO tiruan untuk menguji login SSO Kementerian PU di komputer lokal.

Meniru empat endpoint Pedoman Teknis SSO PU v1.0 dengan path yang sama:

    GET  /connect/authorize   pilih pegawai fiktif, lalu redirect ke redirect_uri?code=...&state=...
    POST /connect/token       tukar code (sekali pakai, berlaku 60 detik) menjadi access_token
    GET  /connect/userinfo    profil pegawai fiktif (header Authorization: Bearer <access_token>)
    GET  /connect/logout      konfirmasi keluar, lalu postMessage("SSOWindowClose") ke jendela pembuka

HANYA untuk localhost dan data fiktif (pegawai_fiktif.json). Bukan server SSO sungguhan dan tidak
pernah menghubungi sso.pu.go.id. Hanya memakai pustaka standar Python.

Jalankan dari folder proyek:  python tools/sso_tiruan/server.py
Klien terdaftar dibaca dari environment variable, lalu dari .env proyek (lihat README.md).
"""

import argparse
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

FOLDER = Path(__file__).resolve().parent
PROYEK = FOLDER.parents[1]
HOST = "127.0.0.1"
HOST_IPV6 = "::1"        # loopback IPv6: Windows mencoba ::1 lebih dulu untuk "localhost"
PORT_BAWAAN = 9000
UMUR_CODE = 60            # detik
UMUR_TOKEN = 3600         # detik, sama dengan contoh expires_in di pedoman
BATAS_BODY = 64 * 1024
COOKIE_SESI = "sso_tiruan_sesi"
VARIABEL = ("SSO_CLIENT_ID", "SSO_CLIENT_SECRET", "SSO_REDIRECT_URI", "SSO_POST_LOGOUT_REDIRECT_URI")


class KonfigurasiKurang(Exception):
    pass


# --------------------------------------------------------------------------- konfigurasi


def baca_dotenv(path):
    """Ambil hanya variabel klien SSO dari berkas .env (format KUNCI=nilai)."""
    hasil = {}
    if not path or not Path(path).is_file():
        return hasil
    for baris in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        baris = baris.strip()
        if not baris or baris.startswith("#") or "=" not in baris:
            continue
        kunci, _, nilai = baris.partition("=")
        kunci = kunci.strip()
        if kunci in VARIABEL:
            hasil[kunci] = nilai.strip().strip('"').strip("'")
    return hasil


def _daftar(nilai):
    return tuple(bagian.strip() for bagian in nilai.split(",") if bagian.strip())


@dataclass
class Konfigurasi:
    client_id: str
    client_secret: str
    redirect_uris: tuple
    post_logout_uris: tuple
    pegawai: dict  # id (str) -> data userinfo


def muat_pegawai(path=FOLDER / "pegawai_fiktif.json"):
    return {str(p["id"]): p for p in json.loads(Path(path).read_text(encoding="utf-8"))}


def muat_konfigurasi(env=None, dotenv=PROYEK / ".env", data=FOLDER / "pegawai_fiktif.json"):
    """Environment variable didahulukan; .env proyek sebagai cadangan."""
    env = os.environ if env is None else env
    dari_berkas = baca_dotenv(dotenv)
    nilai = {kunci: (env.get(kunci) or dari_berkas.get(kunci, "")).strip() for kunci in VARIABEL}
    kosong = [kunci for kunci, isi in nilai.items() if not isi]
    if kosong:
        raise KonfigurasiKurang(f"Variabel belum diisi: {', '.join(kosong)} (environment atau .env proyek).")
    return Konfigurasi(
        client_id=nilai["SSO_CLIENT_ID"],
        client_secret=nilai["SSO_CLIENT_SECRET"],
        redirect_uris=_daftar(nilai["SSO_REDIRECT_URI"]),
        post_logout_uris=_daftar(nilai["SSO_POST_LOGOUT_REDIRECT_URI"]),
        pegawai=muat_pegawai(data),
    )


# --------------------------------------------------------------------------- penyimpanan (memori)


@dataclass
class Penyimpanan:
    """Code, token, dan sesi SSO di memori; hilang saat server dimatikan."""

    waktu: object = time.monotonic
    kunci: threading.Lock = field(default_factory=threading.Lock)
    code: dict = field(default_factory=dict)
    code_terpakai: set = field(default_factory=set)
    token: dict = field(default_factory=dict)
    sesi: dict = field(default_factory=dict)

    def buat_code(self, **data):
        code = secrets.token_urlsafe(32)
        with self.kunci:
            self.code[code] = {**data, "kedaluwarsa": self.waktu() + UMUR_CODE}
        return code

    def ambil_code(self, code):
        """Code hanya bisa diambil sekali. Mengembalikan (data, alasan_gagal)."""
        with self.kunci:
            if code in self.code_terpakai:
                return None, "code sudah pernah ditukar"
            data = self.code.pop(code, None)
            if data is None:
                return None, "code tidak dikenal"
            self.code_terpakai.add(code)
        if data["kedaluwarsa"] < self.waktu():
            return None, "code sudah kedaluwarsa"
        return data, ""

    def buat_token(self, pegawai_id, scope):
        akses = secrets.token_urlsafe(32)
        with self.kunci:
            self.token[akses] = {"pegawai_id": pegawai_id, "scope": scope, "kedaluwarsa": self.waktu() + UMUR_TOKEN}
        return akses, secrets.token_urlsafe(32)

    def pegawai_dari_token(self, akses):
        with self.kunci:
            data = self.token.get(akses)
        if not data or data["kedaluwarsa"] < self.waktu():
            return None
        return data["pegawai_id"]


# --------------------------------------------------------------------------- tampilan


GAYA = """
body{font-family:system-ui,Segoe UI,Arial,sans-serif;background:#f3f4f6;margin:0;color:#1f2937}
.pita{background:#b45309;color:#fff;text-align:center;padding:8px 12px;font-weight:700;font-size:14px}
main{max-width:560px;margin:32px auto;padding:0 16px}
.kartu{background:#fff;border:1px solid #e5e7eb;border-radius:12px;padding:24px}
h1{font-size:20px;margin:0 0 6px} p{line-height:1.5} .kecil{font-size:13px;color:#6b7280}
form{margin:0} .pegawai{display:block;width:100%;text-align:left;margin:8px 0;padding:12px 14px;border:1px solid #d1d5db;
border-radius:10px;background:#fff;cursor:pointer;font:inherit} .pegawai:hover,.pegawai:focus{border-color:#2563eb;outline:none}
.pegawai strong{display:block} .aktif{border-color:#059669;background:#ecfdf5}
.tombol{padding:10px 16px;border-radius:8px;border:1px solid #d1d5db;background:#fff;cursor:pointer;font:inherit}
.utama{background:#2563eb;border-color:#2563eb;color:#fff} .galat{color:#b91c1c}
code{background:#f3f4f6;padding:1px 4px;border-radius:4px;word-break:break-all}
"""


def halaman(judul, isi):
    return (
        "<!DOCTYPE html><html lang='id'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{html.escape(judul)} | SSO Tiruan</title><style>{GAYA}</style></head><body>"
        "<div class='pita'>SERVER SSO TIRUAN: DATA FIKTIF, HANYA UNTUK PENGUJIAN LOKAL</div>"
        f"<main><div class='kartu'>{isi}</div></main></body></html>"
    )


def e(nilai):
    return html.escape("" if nilai is None else str(nilai), quote=True)


def json_untuk_script(nilai):
    return json.dumps(nilai).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def tambah_query(url, **parameter):
    bagian = urlsplit(url)
    lama = parse_qsl(bagian.query, keep_blank_values=True)
    baru = [(k, v) for k, v in parameter.items() if v not in (None, "")]
    return urlunsplit(bagian._replace(query=urlencode(lama + baru)))


def sensitif_fiktif(pegawai_id):
    """Field sensitif yang juga ada di respons asli. Nilainya berpenanda FIKTIF- agar mudah dicari:
    aplikasi hanya boleh menyimpannya di tabel `response_sso` (tanpa password), tidak di log atau sesi."""
    return {
        "noktp": f"FIKTIF-KTP-{pegawai_id}",
        "npwp": f"FIKTIF-NPWP-{pegawai_id}",
        "agama": "FIKTIF-AGAMA",
        "scan_ktp": f"https://contoh.invalid/FIKTIF-SCAN-KTP-{pegawai_id}.jpg",
        "password": f"FIKTIF-PASSWORD-{pegawai_id}",
    }


def userinfo(pegawai):
    data = {k: v for k, v in pegawai.items() if not k.startswith("_")}
    return {**data, **sensitif_fiktif(pegawai["id"])}


# --------------------------------------------------------------------------- penangan HTTP


PARAM_AUTHORIZE = ("client_id", "redirect_uri", "response_type", "scope", "state", "code_challenge", "code_challenge_method")


class Penangan(BaseHTTPRequestHandler):
    server_version = "SsoTiruan/1.0"

    # ---- utilitas

    @property
    def k(self):
        return self.server.konfigurasi

    @property
    def simpan(self):
        return self.server.simpan

    def log_message(self, fmt, *args):  # tanpa query string (state, code, URI) di log
        if not self.server.cetak_log:
            return
        sys.stderr.write(f"[sso-tiruan] {self.command} {urlsplit(self.path).path} {args[1] if len(args) > 1 else ''}\n")

    def kirim(self, status, isi, tipe="text/html; charset=utf-8", header=()):
        data = isi.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", tipe)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Pragma", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        for nama, nilai in header:
            self.send_header(nama, nilai)
        self.end_headers()
        self.wfile.write(data)

    def kirim_json(self, status, data, header=()):
        self.kirim(status, json.dumps(data, ensure_ascii=False), "application/json; charset=utf-8", header)

    def galat_oauth(self, status, kode, keterangan, header=()):
        self.kirim_json(status, {"error": kode, "error_description": keterangan}, header)

    def alihkan(self, url, header=()):
        self.send_response(302)
        self.send_header("Location", url)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        for nama, nilai in header:
            self.send_header(nama, nilai)
        self.end_headers()

    def query(self):
        return dict(parse_qsl(urlsplit(self.path).query, keep_blank_values=True))

    def body(self):
        panjang = int(self.headers.get("Content-Length") or 0)
        if panjang > BATAS_BODY:
            return None
        return self.rfile.read(panjang).decode("utf-8", errors="replace") if panjang else ""

    def form(self):
        tipe = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if tipe != "application/x-www-form-urlencoded":
            return None
        isi = self.body()
        return None if isi is None else dict(parse_qsl(isi, keep_blank_values=True))

    def sesi_aktif(self):
        cookie = SimpleCookie(self.headers.get("Cookie") or "")
        if COOKIE_SESI not in cookie:
            return None, None
        sesi_id = cookie[COOKIE_SESI].value
        with self.simpan.kunci:
            pegawai_id = self.simpan.sesi.get(sesi_id)
        return sesi_id, self.k.pegawai.get(pegawai_id) if pegawai_id else None

    # ---- routing

    def do_GET(self):
        rute = {
            "/": self.beranda,
            "/connect/authorize": self.authorize_tampil,
            "/connect/userinfo": self.userinfo,
            "/connect/logout": self.logout_tampil,
        }.get(urlsplit(self.path).path)
        (rute or self.tidak_ada)()

    def do_POST(self):
        rute = {
            "/connect/authorize": self.authorize_pilih,
            "/connect/token": self.token,
            "/connect/userinfo": self.userinfo,  # pedoman menyebut GET dan POST; keduanya dilayani
            "/connect/logout": self.logout_konfirmasi,
        }.get(urlsplit(self.path).path)
        (rute or self.tidak_ada)()

    def tidak_ada(self):
        self.kirim(404, halaman("Tidak ditemukan", "<h1>404</h1><p>Path tidak dikenal oleh server SSO tiruan.</p>"))

    def beranda(self):
        _, aktif = self.sesi_aktif()
        daftar = "".join(f"<li>{e(p['nama'])} <span class='kecil'>(id {e(p['id'])}, NIP {e(p['nip'] or '-')})</span></li>"
                         for p in self.k.pegawai.values())
        self.kirim(200, halaman("Status", (
            "<h1>Server SSO tiruan berjalan</h1>"
            f"<p class='kecil'>client_id: <code>{e(self.k.client_id)}</code><br>"
            f"redirect_uri: {', '.join(f'<code>{e(u)}</code>' for u in self.k.redirect_uris)}<br>"
            f"post_logout_redirect_uri: {', '.join(f'<code>{e(u)}</code>' for u in self.k.post_logout_uris)}<br>"
            f"Sesi SSO di browser ini: {e(aktif['nama']) if aktif else 'belum ada'}</p>"
            f"<p>Pegawai fiktif:</p><ul>{daftar}</ul>"
        )))

    # ---- /connect/authorize

    def periksa_klien(self, param):
        """Galat client_id/redirect_uri ditampilkan di halaman, TIDAK dikirim ke redirect_uri (RFC 6749 §4.1.2.1)."""
        if param.get("client_id") != self.k.client_id:
            return "client_id tidak dikenal."
        if param.get("redirect_uri") not in self.k.redirect_uris:
            return f"redirect_uri tidak terdaftar: {param.get('redirect_uri') or '(kosong)'}"
        return ""

    def galat_ke_aplikasi(self, param, kode, keterangan):
        self.alihkan(tambah_query(param["redirect_uri"], error=kode, error_description=keterangan, state=param.get("state")))

    def periksa_permintaan(self, param):
        """Mengembalikan True bila permintaan sah; bila tidak, respons galat sudah dikirim."""
        alasan = self.periksa_klien(param)
        if alasan:
            self.kirim(400, halaman("Permintaan ditolak", f"<h1 class='galat'>Permintaan login ditolak</h1><p>{e(alasan)}</p>"))
            return False
        if param.get("response_type") != "code":
            self.galat_ke_aplikasi(param, "unsupported_response_type", "response_type harus code")
            return False
        if param.get("code_challenge") and param.get("code_challenge_method", "plain") != "S256":
            self.galat_ke_aplikasi(param, "invalid_request", "code_challenge_method harus S256")
            return False
        return True

    def authorize_tampil(self):
        param = self.query()
        if not self.periksa_permintaan(param):
            return
        _, aktif = self.sesi_aktif()
        tersembunyi = "".join(
            f"<input type='hidden' name='{n}' value='{e(param.get(n, ''))}'>" for n in PARAM_AUTHORIZE if param.get(n)
        )
        tombol = "".join(
            f"<button class='pegawai{' aktif' if aktif and aktif['id'] == p['id'] else ''}' name='pegawai' value='{e(p['id'])}'>"
            f"<strong>{e(p['nama'])}</strong><span class='kecil'>NIP {e(p['nip'] or '(tidak ada)')} · "
            f"{e(p.get('_skenario', ''))}</span></button>"
            for p in self.k.pegawai.values()
        )
        info_sesi = (f"<p class='kecil'>Sesi SSO aktif sebagai <strong>{e(aktif['nama'])}</strong> (ditandai hijau).</p>"
                     if aktif else "<p class='kecil'>Belum ada sesi SSO di browser ini.</p>")
        self.kirim(200, halaman("Masuk", (
            "<h1>Masuk ke SSO tiruan</h1>"
            f"<p class='kecil'>Aplikasi <code>{e(param['client_id'])}</code> meminta scope "
            f"<code>{e(param.get('scope', ''))}</code>. Pilih pegawai fiktif:</p>{info_sesi}"
            f"<form method='post' action='/connect/authorize'>{tersembunyi}{tombol}"
            "<p><button class='tombol' name='aksi' value='batal'>Batal</button></p></form>"
        )))

    def authorize_pilih(self):
        param = self.form()
        if param is None:
            self.kirim(400, halaman("Permintaan ditolak", "<h1 class='galat'>Form tidak valid</h1>"))
            return
        if not self.periksa_permintaan(param):
            return
        if param.get("aksi") == "batal":
            self.galat_ke_aplikasi(param, "access_denied", "Pengguna membatalkan login")
            return
        pegawai = self.k.pegawai.get(param.get("pegawai", ""))
        if pegawai is None:
            self.kirim(400, halaman("Permintaan ditolak", "<h1 class='galat'>Pegawai fiktif tidak dikenal</h1>"))
            return
        code = self.simpan.buat_code(
            client_id=param["client_id"], redirect_uri=param["redirect_uri"], pegawai_id=str(pegawai["id"]),
            scope=param.get("scope", ""), challenge=param.get("code_challenge", ""),
        )
        sesi_id = secrets.token_urlsafe(24)
        with self.simpan.kunci:
            self.simpan.sesi[sesi_id] = str(pegawai["id"])
        cookie = f"{COOKIE_SESI}={sesi_id}; Path=/; HttpOnly; SameSite=Lax"
        self.alihkan(tambah_query(param["redirect_uri"], code=code, state=param.get("state")), [("Set-Cookie", cookie)])

    # ---- /connect/token

    def kredensial_klien(self, param):
        otorisasi = self.headers.get("Authorization") or ""
        if otorisasi.lower().startswith("basic "):
            try:
                client_id, _, secret = base64.b64decode(otorisasi[6:]).decode("utf-8").partition(":")
            except Exception:  # noqa: BLE001
                return "", "", True
            return client_id, secret, True
        return param.get("client_id", ""), param.get("client_secret", ""), False

    def token(self):
        param = self.form()
        if param is None:
            self.galat_oauth(400, "invalid_request", "Content-Type harus application/x-www-form-urlencoded")
            return
        client_id, secret, basic = self.kredensial_klien(param)
        if client_id != self.k.client_id or not hmac.compare_digest(secret.encode(), self.k.client_secret.encode()):
            header = [("WWW-Authenticate", 'Basic realm="sso-tiruan"')] if basic else []
            self.galat_oauth(401, "invalid_client", "client_id atau client_secret salah", header)
            return
        if param.get("grant_type") != "authorization_code":
            self.galat_oauth(400, "unsupported_grant_type", "grant_type harus authorization_code")
            return
        data, alasan = self.simpan.ambil_code(param.get("code", ""))
        if data is None:
            self.galat_oauth(400, "invalid_grant", alasan)
            return
        if data["client_id"] != client_id or data["redirect_uri"] != param.get("redirect_uri"):
            self.galat_oauth(400, "invalid_grant", "redirect_uri tidak sama dengan saat authorize")
            return
        if data["challenge"]:
            verifier = param.get("code_verifier", "")
            hitung = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if not verifier or not hmac.compare_digest(hitung, data["challenge"]):
                self.galat_oauth(400, "invalid_grant", "code_verifier tidak cocok")
                return
        akses, refresh = self.simpan.buat_token(data["pegawai_id"], data["scope"])
        self.kirim_json(200, {
            "access_token": akses, "token_type": "Bearer", "expires_in": UMUR_TOKEN,
            "scope": data["scope"], "refresh_token": refresh,
        })

    # ---- /connect/userinfo

    def userinfo(self):
        otorisasi = self.headers.get("Authorization") or ""
        akses = otorisasi[7:].strip() if otorisasi.lower().startswith("bearer ") else ""
        pegawai_id = self.simpan.pegawai_dari_token(akses) if akses else None
        if pegawai_id is None:
            self.galat_oauth(401, "invalid_token", "access_token tidak valid atau kedaluwarsa",
                             [("WWW-Authenticate", 'Bearer error="invalid_token"')])
            return
        self.kirim_json(200, userinfo(self.k.pegawai[pegawai_id]))

    # ---- /connect/logout

    def periksa_logout(self, uri):
        if uri in self.k.post_logout_uris:
            return True
        self.kirim(400, halaman("Permintaan ditolak", (
            "<h1 class='galat'>Logout ditolak</h1>"
            f"<p>post_logout_redirect_uri tidak terdaftar: {e(uri or '(kosong)')}</p>"
        )))
        return False

    def logout_tampil(self):
        uri = self.query().get("post_logout_redirect_uri", "")
        if not self.periksa_logout(uri):
            return
        _, aktif = self.sesi_aktif()
        self.kirim(200, halaman("Keluar", (
            "<h1>Keluar dari SSO tiruan?</h1>"
            f"<p class='kecil'>{'Sesi aktif: <strong>' + e(aktif['nama']) + '</strong>.' if aktif else 'Tidak ada sesi SSO aktif.'}</p>"
            "<form method='post' action='/connect/logout'>"
            f"<input type='hidden' name='post_logout_redirect_uri' value='{e(uri)}'>"
            "<button class='tombol utama'>Keluar</button> "
            "<button type='button' class='tombol' onclick='window.opener ? window.close() : history.back()'>Batal</button>"
            "</form>"
        )))

    def logout_konfirmasi(self):
        param = self.form() or {}
        uri = param.get("post_logout_redirect_uri", "")
        if not self.periksa_logout(uri):
            return
        sesi_id, _ = self.sesi_aktif()
        if sesi_id:
            with self.simpan.kunci:
                self.simpan.sesi.pop(sesi_id, None)
        asal = "{0.scheme}://{0.netloc}".format(urlsplit(uri))
        skrip = (
            f"var tujuan={json_untuk_script(uri)},asal={json_untuk_script(asal)};"
            "if(window.opener&&!window.opener.closed){window.opener.postMessage('SSOWindowClose',asal);window.close();}"
            "else{location.replace(tujuan);}"
        )
        hapus = f"{COOKIE_SESI}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
        self.kirim(200, halaman("Keluar", f"<h1>Anda sudah keluar dari SSO tiruan</h1><script>{skrip}</script>"),
                   header=[("Set-Cookie", hapus)])


class ServerTiruan(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, konfigurasi, port=PORT_BAWAAN, cetak_log=True):
        super().__init__((HOST, port), Penangan)
        self.konfigurasi = konfigurasi
        self.simpan = Penyimpanan()
        self.cetak_log = cetak_log

    @property
    def alamat(self):
        return f"http://localhost:{self.server_address[1]}"  # nama host yang dipakai browser & aplikasi


class ServerTiruanIpv6(ServerTiruan):
    """Pendamping di ::1 dengan port dan penyimpanan yang sama. Tanpa ini, klien Python di Windows
    menunggu sekitar 2 detik per permintaan ke "localhost" (mencoba ::1 dulu, lalu 127.0.0.1)."""

    address_family = socket.AF_INET6

    def __init__(self, utama, cetak_log=True):
        ThreadingHTTPServer.__init__(self, (HOST_IPV6, utama.server_address[1]), Penangan)
        self.konfigurasi = utama.konfigurasi
        self.simpan = utama.simpan
        self.cetak_log = cetak_log


def buat_pendamping_ipv6(utama, cetak_log=True):
    """ServerTiruanIpv6 yang sudah berjalan di utas terpisah, atau None bila IPv6 tidak tersedia."""
    try:
        pendamping = ServerTiruanIpv6(utama, cetak_log)
    except OSError:
        return None
    threading.Thread(target=pendamping.serve_forever, daemon=True).start()
    return pendamping


def main(argv=None):
    parser = argparse.ArgumentParser(description="Server SSO tiruan (lokal, data fiktif).")
    parser.add_argument("--port", type=int, default=int(os.environ.get("SSO_TIRUAN_PORT", PORT_BAWAAN)))
    args = parser.parse_args(argv)
    try:
        konfigurasi = muat_konfigurasi()
    except KonfigurasiKurang as exc:
        print(f"Server SSO tiruan tidak dijalankan. {exc}", file=sys.stderr)
        return 2
    server = ServerTiruan(konfigurasi, port=args.port)
    pendamping = buat_pendamping_ipv6(server)
    sys.stdout.reconfigure(line_buffering=True)  # pesan langsung tampil walau output dialihkan ke berkas
    print(f"Server SSO tiruan berjalan di {server.alamat} (Ctrl+C untuk berhenti)")
    print(f"  mendengarkan   : {HOST}{' dan [' + HOST_IPV6 + ']' if pendamping else ''} (hanya loopback)")
    print(f"  client_id      : {konfigurasi.client_id}")
    print("  client_secret  : terisi (tidak ditampilkan)")
    print(f"  redirect_uri   : {', '.join(konfigurasi.redirect_uris)}")
    print(f"  post_logout    : {', '.join(konfigurasi.post_logout_uris)}")
    print(f"  pegawai fiktif : {len(konfigurasi.pegawai)}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServer SSO tiruan dihentikan.")
    finally:
        if pendamping:
            pendamping.shutdown()
            pendamping.server_close()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
