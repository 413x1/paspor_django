"""Pemeriksaan konfigurasi API e-HRM (`manage.py check`). Hanya menyebut nama variabel, bukan nilainya."""

from django.conf import settings
from django.core.checks import Tags, Warning, register

VARIABEL_EHRM = ("EHRM_LOGIN_URL", "EHRM_EMAIL", "EHRM_PASSWORD", "EHRM_API_KEY", "EHRM_PEGAWAI_API_URL")


@register(Tags.security)
def cek_konfigurasi_ehrm(app_configs=None, **kwargs):
    kosong = [n for n in VARIABEL_EHRM if not getattr(settings, n, "")]
    if len(kosong) == len(VARIABEL_EHRM):
        return []
    hasil = []
    if kosong:
        hasil.append(Warning(
            f"Konfigurasi e-HRM belum lengkap ({', '.join(kosong)} kosong); e-HRM dianggap belum tersedia.",
            id="clients.W001",
        ))
    for nama in ("EHRM_LOGIN_URL", "EHRM_PEGAWAI_API_URL"):
        if getattr(settings, nama, "").startswith("http://"):
            hasil.append(Warning(
                f"{nama} memakai http; kredensial dan data pegawai dapat terbaca di jaringan.",
                hint="Pakai https bila didukung server.", id="clients.W002",
            ))
    return hasil
