"""
Adaptor login SSO Kementerian PU: OAuth 2.0 Authorization Code (Pedoman Teknis SSO PU v1.0).

    mulai(request)        -> URL /connect/authorize (state acak disimpan di sesi, sekali pakai)
    selesaikan(request)   -> cocokkan state, tukar code di /connect/token (dari server), ambil
                             /connect/userinfo, lalu serahkan ke alur inti
                             `sso.masuk_dari_sso` (cari/tautkan/buat akun, login, Log Sistem).
    logout_sso(request)   -> {"url", "origin"} halaman logout SSO bila sesi ini masuk lewat SSO PU.

Token hanya hidup di dalam fungsi ini: tidak disimpan di sesi, database, maupun log. Respons
userinfo direkam di tabel `response_sso` (kecuali hash password) dan tidak pernah ditulis ke sesi
atau log; `id` menjadi `User.sso_sub`. Semua kegagalan menjadi
`sso.SsoGagal` dengan pesan yang aman ditampilkan; detail teknis (tanpa token/isi respons) ke logger.
Lihat MEKANISME_LOGIN.MD §3.
"""

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode, urlsplit

from django.conf import settings

from .sso import SsoGagal, masuk_dari_sso

logger = logging.getLogger(__name__)

SESI_STATE = "sso_pu_state"        # {"state", "dibuat", "verifier", "popup"}; dihapus saat callback
SESI_LOGIN_SSO_PU = "sso_pu_login"  # True bila sesi ini masuk lewat SSO PU (dipakai logout SSO)
UMUR_STATE = 600                    # detik: batas waktu dari klik "Masuk dengan SSO" sampai callback
BATAS_RESPONS = 1024 * 1024

PESAN_STATE = "Sesi login SSO tidak valid atau sudah kedaluwarsa. Silakan klik \"Masuk dengan SSO\" lagi."
PESAN_DIBATALKAN = "Login SSO dibatalkan."
PESAN_DITOLAK_SSO = "SSO menolak permintaan login. Silakan coba lagi atau hubungi Admin Biro PAKLN."
PESAN_CODE = "Kode login SSO tidak valid, sudah kedaluwarsa, atau sudah dipakai. Silakan klik \"Masuk dengan SSO\" lagi."
PESAN_KLIEN = "Aplikasi PASPOR ditolak oleh SSO (konfigurasi client tidak cocok). Hubungi Admin Biro PAKLN."
PESAN_TIDAK_TERHUBUNG = "Server SSO tidak dapat dihubungi. Coba lagi beberapa saat lagi."
PESAN_RESPONS = "Respons SSO tidak valid. Coba lagi atau hubungi Admin Biro PAKLN."
PESAN_TANPA_NIP = (
    "Akun SSO Anda tidak memuat NIP, sehingga tidak dapat masuk lewat SSO. "
    "Silakan masuk dengan username dan password, atau hubungi Admin Biro PAKLN."
)


def _url(path):
    return f"{settings.SSO_BASE_URL}{path}"


def logout_sso(request):
    """Data logout SSO untuk sesi yang masuk lewat SSO PU, selain itu None.

    `url`   : /connect/logout?post_logout_redirect_uri=... (dibuka di popup, atau dialihkan langsung)
    `origin`: asal server SSO; pesan hasil logout ("LogoutSSO") hanya diterima dari asal ini.
    """
    if not (settings.SSO_ENABLED and request.session.get(SESI_LOGIN_SSO_PU)):
        return None
    bagian = urlsplit(settings.SSO_BASE_URL)
    parameter = urlencode({"post_logout_redirect_uri": settings.SSO_POST_LOGOUT_REDIRECT_URI})
    return {"url": f"{_url('/connect/logout')}?{parameter}", "origin": f"{bagian.scheme}://{bagian.netloc}"}


def _challenge(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


# --------------------------------------------------------------------------- langkah 1: authorize


def lewat_popup(request):
    """True bila login yang sedang berjalan dimulai di popup."""
    data = request.session.get(SESI_STATE)
    return isinstance(data, dict) and data.get("popup") is True


def mulai(request, *, popup=False):
    """URL halaman login SSO. `state` (dan `code_verifier` bila SSO_PKCE) disimpan di sesi."""
    state = secrets.token_urlsafe(32)
    data = {"state": state, "dibuat": time.time(), "verifier": "", "popup": popup}
    parameter = {
        "client_id": settings.SSO_CLIENT_ID,
        "redirect_uri": settings.SSO_REDIRECT_URI,
        "response_type": "code",
        "scope": settings.SSO_SCOPES,
        "state": state,
    }
    if settings.SSO_PKCE:
        data["verifier"] = secrets.token_urlsafe(48)
        parameter.update(code_challenge=_challenge(data["verifier"]), code_challenge_method="S256")
    request.session[SESI_STATE] = data
    return f"{_url('/connect/authorize')}?{urlencode(parameter)}"


# --------------------------------------------------------------------------- HTTP ke server SSO


def _baca_json(resp):
    isi = resp.read(BATAS_RESPONS + 1)
    if len(isi) > BATAS_RESPONS:
        raise ValueError("respons terlalu besar")
    return json.loads(isi.decode("utf-8"))


def _kode_galat(exc):
    """Kode `error` OAuth dari respons galat (tanpa membaca/menyimpan isi lainnya)."""
    try:
        data = _baca_json(exc)
    except Exception:  # noqa: BLE001
        return ""
    return str(data.get("error", ""))[:50] if isinstance(data, dict) else ""


def _minta(req, langkah):
    try:
        with urllib.request.urlopen(req, timeout=settings.SSO_TIMEOUT) as resp:
            data = _baca_json(resp)
    except urllib.error.HTTPError as exc:
        kode = _kode_galat(exc)
        logger.warning("SSO PU %s ditolak: HTTP %s %s", langkah, exc.code, kode)
        raise _galat_http(langkah, exc.code, kode) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning("SSO PU %s gagal terhubung: %s", langkah, type(exc).__name__)
        raise SsoGagal(PESAN_TIDAK_TERHUBUNG) from None
    except ValueError:
        logger.warning("SSO PU %s mengembalikan respons yang bukan JSON valid", langkah)
        raise SsoGagal(PESAN_RESPONS) from None
    if not isinstance(data, dict):
        logger.warning("SSO PU %s mengembalikan JSON yang bukan objek", langkah)
        raise SsoGagal(PESAN_RESPONS)
    return data


def _galat_http(langkah, status, kode):
    if kode == "invalid_client" or (langkah == "token" and status == 401):
        return SsoGagal(PESAN_KLIEN)
    if kode == "invalid_grant":
        return SsoGagal(PESAN_CODE)
    if langkah == "userinfo" and status == 401:
        return SsoGagal(PESAN_RESPONS)
    return SsoGagal(PESAN_DITOLAK_SSO)


def tukar_code(code, verifier=""):
    """POST /connect/token (application/x-www-form-urlencoded) -> access_token."""
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": settings.SSO_REDIRECT_URI,
        "client_id": settings.SSO_CLIENT_ID,
        "client_secret": settings.SSO_CLIENT_SECRET,
    }
    if verifier:
        form["code_verifier"] = verifier
    req = urllib.request.Request(
        _url("/connect/token"), data=urlencode(form).encode("ascii"), method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
    )
    data = _minta(req, "token")
    akses = data.get("access_token")
    if not isinstance(akses, str) or not akses or str(data.get("token_type", "")).lower() != "bearer":
        logger.warning("SSO PU token: respons tanpa access_token Bearer")
        raise SsoGagal(PESAN_RESPONS)
    return akses


def ambil_userinfo(akses):
    """GET /connect/userinfo dengan Authorization: Bearer."""
    req = urllib.request.Request(
        _url("/connect/userinfo"), method="GET",
        headers={"Authorization": f"Bearer {akses}", "Accept": "application/json"},
    )
    return _minta(req, "userinfo")


def identitas(userinfo):
    """(`sub`, `nip`) dari userinfo."""
    sub = userinfo.get("id")
    if sub is None or isinstance(sub, (dict, list, bool)) or not str(sub).strip():
        logger.warning("SSO PU userinfo tanpa id")
        raise SsoGagal(PESAN_RESPONS)
    nip = userinfo.get("nip")
    nip = str(nip).strip() if isinstance(nip, (str, int)) and not isinstance(nip, bool) else ""
    if not nip:
        raise SsoGagal(PESAN_TANPA_NIP)
    return str(sub).strip(), nip


# --------------------------------------------------------------------------- langkah 2: callback


def _periksa_state(request):
    tersimpan = request.session.pop(SESI_STATE, None)  # sekali pakai, apa pun hasilnya
    diterima = request.GET.get("state", "")
    if not isinstance(tersimpan, dict) or not diterima:
        raise SsoGagal(PESAN_STATE)
    if time.time() - float(tersimpan.get("dibuat", 0)) > UMUR_STATE:
        raise SsoGagal(PESAN_STATE)
    if not hmac.compare_digest(str(tersimpan.get("state", "")), diterima):
        raise SsoGagal(PESAN_STATE)
    return tersimpan.get("verifier", "")


def selesaikan(request):
    """Tangani callback SSO. Mengembalikan User yang sudah login; gagal -> SsoGagal."""
    galat = request.GET.get("error", "")
    if galat:
        request.session.pop(SESI_STATE, None)
        logger.info("SSO PU mengembalikan error=%s", galat[:50])
        raise SsoGagal(PESAN_DIBATALKAN if galat == "access_denied" else PESAN_DITOLAK_SSO)

    verifier = _periksa_state(request)
    code = request.GET.get("code", "")
    if not code:
        raise SsoGagal(PESAN_RESPONS)

    userinfo = ambil_userinfo(tukar_code(code, verifier))
    sub, nip = identitas(userinfo)
    user = masuk_dari_sso(request, sub=sub, nip=nip, klaim=userinfo)
    request.session[SESI_LOGIN_SSO_PU] = True
    return user
