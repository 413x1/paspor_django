"""
Integrasi e-HRM — sumber data kepegawaian (nama, NIP, jabatan, pangkat, unit,
email, nomor HP). Lihat wiki/instructions/MEKANISME_LOGIN.MD §3.5.

PASPOR hanya membaca. Selama `EHRM_ENABLED=False` atau konfigurasi `EHRM_*` belum
lengkap, e-HRM tidak dihubungi dan dipakai data stub lokal (pegawai seed) di balik
antarmuka yang sama — pola `pintar.py`.

API Gateway PU (DreamFactory):
    POST {EHRM_LOGIN_URL} {"email","password","remember_me"} -> {"session_token"} (berlaku 24 jam)
    GET  {EHRM_PEGAWAI_API_URL}/{nip 18 digit}
         X-DreamFactory-Session-Token, X-DreamFactory-Api-Key -> objek JSON pegawai

Respons disimpan di tabel `response_ehrm` (clients.ResponseEhrm). NIP yang sudah tersimpan tidak
diminta lagi, kecuali `segarkan=True` (tombol sinkron).
"""

import json
import logging
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

logger = logging.getLogger(__name__)

KUNCI_TOKEN = "ehrm_session_token"
UMUR_TOKEN = 23 * 3600            # detik; token e-HRM berlaku 24 jam
BATAS_RESPONS = 1024 * 1024


@dataclass(frozen=True)
class DataPegawai:
    nip: str
    nama: str
    jabatan: str = ""
    pangkat_golongan: str = ""
    unit_kerja: str = ""
    kode_unit_organisasi: str = ""
    email: str = ""
    no_hp: str = ""
    username: str = ""
    # Kapan data diambil dari e-HRM (kosong untuk data stub dan User Info SSO).
    diambil_at: datetime | None = field(default=None, compare=False)


class EhrmTidakTersedia(Exception):
    """Gangguan jaringan/server e-HRM (berbeda dengan NIP tidak ditemukan)."""


def memakai_stub():
    """True selama e-HRM dimatikan (`EHRM_ENABLED=False`) atau belum dikonfigurasi lengkap."""
    return not all((
        settings.EHRM_ENABLED,
        settings.EHRM_LOGIN_URL, settings.EHRM_EMAIL, settings.EHRM_PASSWORD,
        settings.EHRM_API_KEY, settings.EHRM_PEGAWAI_API_URL,
    ))


def _stub():
    """Data stub: pegawai demo + pegawai seed per unit organisasi
    (seed_demo_data & seed_pegawai_org_units), ditambah satu pegawai yang
    belum ada di PASPOR untuk mencoba provisioning SSO pertama."""
    from accounts.management.commands.seed_demo_data import ORG_UNITS
    from accounts.management.commands.seed_pegawai_org_units import NAMA_PEGAWAI, PANGKAT_GOLONGAN

    data = {
        "198703142011011007": DataPegawai(
            nip="198703142011011007", nama="Andra Wibisono, S.T.",
            jabatan="Kepala Seksi Perencanaan Teknis", pangkat_golongan="Penata Tk. I / III-d",
            unit_kerja="Direktorat Bina Teknik Sumber Daya Air", kode_unit_organisasi="03",
            email="andra.wibisono@pu.go.id", no_hp="6281100000001",
        ),
        "199001012015031001": DataPegawai(
            nip="199001012015031001", nama="Citra Lestari, S.T., M.T.",
            jabatan="Analis Kebijakan Ahli Muda", pangkat_golongan="Penata / III-c",
            unit_kerja="Direktorat Jenderal Bina Marga", kode_unit_organisasi="06",
            email="citra.lestari@pu.go.id", no_hp="6281100000002",
        ),
    }
    nama_iter = iter(NAMA_PEGAWAI)
    for code, alias, name in ORG_UNITS:
        for n in range(1, 4):
            nama = next(nama_iter, f"Pegawai {alias} {n}")
            nip = f"90{code}{n}" + "0" * 13
            data[nip] = DataPegawai(
                nip=nip, nama=nama, jabatan="Staf Pelaksana", pangkat_golongan=PANGKAT_GOLONGAN[n - 1],
                unit_kerja=name, kode_unit_organisasi=code,
                email=f"pegawai.{alias.lower()}{n}@pu.go.id", no_hp=f"628110{code}{n:05d}",
            )
    return data


def daftar_stub():
    """[(nip, nama)] untuk halaman stub SSO (DEBUG)."""
    return [(d.nip, d.nama) for d in _stub().values()]


def petakan(nip, info: dict, *, diambil_at=None) -> DataPegawai:
    """Petakan respons e-HRM atau User Info SSO PU (nama field-nya sama) ke DataPegawai. Banyak
    field dapat bernilai null; nilai kosong tidak menimpa data lama di `sinkron_profil`."""
    from paspor.models import UnitOrganisasi

    def teks(*nama, maks=150):
        """Nilai pertama yang terisi dan muat; bila semua terlalu panjang, yang pertama dipotong."""
        terisi = [
            str(info[n]).strip() for n in nama
            if isinstance(info.get(n), (str, int)) and not isinstance(info[n], bool) and str(info[n]).strip()
        ]
        return next((t for t in terisi if len(t) <= maks), terisi[0][:maks].strip() if terisi else "")

    email = ""
    for nama in ("email_pu", "email"):
        calon = teks(nama, maks=255)
        try:
            validate_email(calon)
        except ValidationError:
            continue
        if len(calon) <= 254:
            email = calon
            break

    # Nama unit organisasi yang cocok lebih pasti daripada kode `kdunor`.
    unor, kdunor = teks("unor"), teks("kdunor")
    unit = UnitOrganisasi.objects.filter(name__iexact=unor).first() if unor else None
    return DataPegawai(
        nip=nip,
        nama=teks("nama", "nama_lengkap"),
        jabatan=teks("jabatan_lengkap", "jabatan"),   # jabatan_lengkap dapat melebihi 150 karakter
        pangkat_golongan=teks("deskripsi_gol", maks=100),
        unit_kerja=teks("nama_unit", "unker"),
        kode_unit_organisasi=unit.code if unit else kdunor.zfill(2) if kdunor else "",
        email=email,
        no_hp=teks("telphp"),   # `notelp` adalah telepon kantor
        username=teks("username", maks=1000),   # diperiksa di accounts.ehrm_sync (tidak dipotong)
        diambil_at=diambil_at,
    )


# --------------------------------------------------------------------------- HTTP ke e-HRM


class _TokenDitolak(Exception):
    pass


def _json(req):
    with urllib.request.urlopen(req, timeout=settings.EHRM_TIMEOUT) as resp:
        isi = resp.read(BATAS_RESPONS + 1)
    if len(isi) > BATAS_RESPONS:
        raise ValueError("respons terlalu besar")
    return json.loads(isi.decode("utf-8")) if isi.strip() else None


def _login():
    """Session token baru. Isi permintaan dan respons login tidak pernah ditulis ke log."""
    badan = json.dumps({
        "email": settings.EHRM_EMAIL, "password": settings.EHRM_PASSWORD, "remember_me": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        settings.EHRM_LOGIN_URL, data=badan, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        data = _json(req)
    except urllib.error.HTTPError as exc:
        logger.warning("Login e-HRM ditolak: HTTP %s", exc.code)
        raise EhrmTidakTersedia(f"login e-HRM merespons HTTP {exc.code}") from None
    except Exception as exc:  # noqa: BLE001 — timeout/jaringan/JSON rusak
        logger.warning("Login e-HRM gagal: %s", type(exc).__name__)
        raise EhrmTidakTersedia("e-HRM tidak dapat dihubungi") from None
    token = data.get("session_token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        logger.warning("Login e-HRM: respons tanpa session_token")
        raise EhrmTidakTersedia("respons login e-HRM tidak valid")
    return token


def _token(baru=False):
    """Session token dari cache, atau login bila belum ada. Cache mati -> tetap login."""
    try:
        token = None if baru else cache.get(KUNCI_TOKEN)
    except Exception:  # noqa: BLE001
        logger.warning("Cache token e-HRM tidak dapat dibaca")
        token = None
    if token:
        return token
    token = _login()
    try:
        cache.set(KUNCI_TOKEN, token, UMUR_TOKEN)
    except Exception:  # noqa: BLE001
        logger.warning("Cache token e-HRM tidak dapat ditulis")
    return token


def _get_pegawai(nip, token):
    req = urllib.request.Request(f"{settings.EHRM_PEGAWAI_API_URL.rstrip('/')}/{nip}", headers={
        "Accept": "application/json",
        "X-DreamFactory-Session-Token": token,
        "X-DreamFactory-Api-Key": settings.EHRM_API_KEY,
    })
    try:
        item = _json(req)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise _TokenDitolak from None
        if exc.code == 404:
            return None
        logger.warning("e-HRM merespons HTTP %s", exc.code)
        raise EhrmTidakTersedia(f"e-HRM merespons HTTP {exc.code}") from None
    except Exception as exc:  # noqa: BLE001 — timeout/jaringan/JSON rusak
        logger.warning("Gagal menghubungi e-HRM: %s", type(exc).__name__)
        raise EhrmTidakTersedia("e-HRM tidak dapat dihubungi") from None
    if not item:
        return None
    if not isinstance(item, dict):
        logger.warning("e-HRM mengembalikan JSON yang bukan objek")
        raise EhrmTidakTersedia("respons e-HRM tidak valid")
    diterima = {str(item.get(k) or "").strip() for k in ("nip", "nipbaru")} - {""}
    if not diterima:
        return None
    if nip not in diterima:   # jangan pernah menyimpan data orang lain
        logger.warning("e-HRM mengembalikan data dengan NIP yang berbeda")
        raise EhrmTidakTersedia("respons e-HRM tidak valid")
    return item


def _minta(nip):
    try:
        return _get_pegawai(nip, _token())
    except _TokenDitolak:   # token kedaluwarsa lebih awal: login ulang sekali
        try:
            return _get_pegawai(nip, _token(baru=True))
        except _TokenDitolak:
            logger.warning("e-HRM menolak session token/API key: HTTP 401")
            raise EhrmTidakTersedia("e-HRM menolak kredensial PASPOR") from None


def ambil_pegawai(nip: str, *, segarkan: bool = False) -> DataPegawai | None:
    """Data pegawai `nip`. None = NIP tidak ditemukan. EhrmTidakTersedia = gangguan
    jaringan/server (pemanggil memutuskan).

    Data yang sudah ada di `response_ehrm` dipakai tanpa menghubungi e-HRM; `segarkan=True`
    (tombol sinkron) selalu meminta ulang. Bila permintaan ulang gagal, data lama tetap ada."""
    nip = (nip or "").strip()
    if not nip:
        return None
    if memakai_stub():
        return _stub().get(nip)
    if not re.fullmatch(r"[0-9]{18}", nip):   # API hanya benar untuk NIP lengkap
        return None

    from clients.models import ResponseEhrm

    baris = None if segarkan else ResponseEhrm.objects.filter(nip=nip).first()
    if baris is None:
        item = _minta(nip)
        if item is None:
            return None
        baris = ResponseEhrm.simpan(nip, item)
    return petakan(nip, baris.data, diambil_at=baris.diambil_at)
