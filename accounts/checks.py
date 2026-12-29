"""
Pemeriksaan konfigurasi login SSO PU, dijalankan `manage.py check` dan saat server dinyalakan.
Hanya aktif bila `SSO_ENABLED=True`. Pesan hanya menyebut nama variabel, tidak pernah nilainya.
"""

from urllib.parse import urlsplit

from django.conf import settings
from django.core.checks import Error, Tags, Warning, register

WAJIB = ("SSO_BASE_URL", "SSO_CLIENT_ID", "SSO_CLIENT_SECRET", "SSO_REDIRECT_URI", "SSO_POST_LOGOUT_REDIRECT_URI")
URL = ("SSO_BASE_URL", "SSO_REDIRECT_URI", "SSO_POST_LOGOUT_REDIRECT_URI")
HOST_LOKAL = {"localhost", "127.0.0.1"}


@register(Tags.security)
def cek_konfigurasi_sso(app_configs=None, **kwargs):
    if not getattr(settings, "SSO_ENABLED", False):
        return []
    hasil = []
    kosong = [nama for nama in WAJIB if not getattr(settings, nama, "")]
    if kosong:
        hasil.append(Error(
            f"SSO_ENABLED=True tetapi {', '.join(kosong)} belum diisi.",
            hint="Isi lewat environment variable atau .env (lihat .env.example).",
            id="accounts.E001",
        ))
    for nama in URL:
        nilai = getattr(settings, nama, "")
        if not nilai:
            continue
        bagian = urlsplit(nilai)
        if bagian.scheme not in ("http", "https") or not bagian.hostname:
            hasil.append(Error(f"{nama} bukan URL lengkap (contoh: https://sso.pu.go.id).", id="accounts.E002"))
        elif bagian.scheme == "http" and bagian.hostname not in HOST_LOKAL:
            hasil.append(Warning(
                f"{nama} memakai http di luar localhost; kode login dan token dapat terbaca di jaringan.",
                hint="Pakai https untuk server selain localhost.",
                id="accounts.W001",
            ))
    return hasil
