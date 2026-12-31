"""
Sinkronisasi data kepegawaian dari e-HRM ke PASPOR (AB-02, AB-18). Data yang sama juga dapat
berasal dari User Info SSO PU (`ehrm.petakan`) bila e-HRM belum/tidak tersedia.
Klien API ada di `paspor/integrasi/ehrm.py`.
"""

import logging
import re
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from clients.models import ResponseEhrm
from paspor.integrasi import ehrm
from paspor.integrasi.ehrm import DataPegawai
from paspor.models import UnitOrganisasi

from .models import PegawaiProfile, PeranUser, User
from .validators import normalisasi_no_hp

logger = logging.getLogger(__name__)

# Permintaan sinkron yang belum selesai setelah ini dianggap gagal (mis. worker mati) dan boleh diulang.
BATAS_ANTRE = timedelta(minutes=10)


def bisa_sinkron_mandiri(user):
    """Tombol sinkron e-HRM di Profil: akun tertaut SSO dan memiliki NIP."""
    profile = getattr(user, "profile", None)
    return bool(user.punya_sso() and profile and profile.nip)


def sinkron_berjalan(user):
    return bool(
        user.ehrm_sinkron_status == User.StatusSinkron.ANTRE
        and user.ehrm_sinkron_diminta_at
        and user.ehrm_sinkron_diminta_at > timezone.now() - BATAS_ANTRE
    )


def minta_sinkron(user):
    """Antrekan sinkronisasi e-HRM ke worker Celery. Mengembalikan "diantrekan", "berjalan"
    (permintaan sebelumnya belum selesai), "belum_tersedia" (e-HRM belum dikonfigurasi), atau
    "gagal" (broker tidak dapat dihubungi)."""
    from .tasks import sinkron_ehrm_user

    if ehrm.memakai_stub():
        return "belum_tersedia"
    sekarang = timezone.now()
    S = User.StatusSinkron
    # Satu UPDATE bersyarat: klik ganda tidak mengantrekan dua task.
    diambil = User.objects.filter(pk=user.pk).filter(
        ~Q(ehrm_sinkron_status=S.ANTRE) | Q(ehrm_sinkron_diminta_at__isnull=True)
        | Q(ehrm_sinkron_diminta_at__lte=sekarang - BATAS_ANTRE)
    ).update(ehrm_sinkron_status=S.ANTRE, ehrm_sinkron_diminta_at=sekarang)
    if not diambil:
        return "berjalan"
    try:
        # Gagal cepat bila broker mati, agar request web tidak tertahan.
        with sinkron_ehrm_user.app.connection_for_write() as koneksi:
            koneksi.ensure_connection(max_retries=0, timeout=3)
            sinkron_ehrm_user.apply_async(
                args=[user.pk], retry=False, expires=int(BATAS_ANTRE.total_seconds()), connection=koneksi,
            )
    except Exception:
        logger.exception("Gagal mengantrekan sinkronisasi e-HRM user %s", user.pk)
        User.objects.filter(pk=user.pk).update(ehrm_sinkron_status=S.GAGAL)
        return "gagal"
    return "diantrekan"


def _unit(kode):
    if not kode:
        return None
    unit = UnitOrganisasi.objects.filter(code=kode).first()
    if unit is None:
        logger.warning("Kode unit organisasi e-HRM %r tidak dikenal; unit lama dipertahankan.", kode)
    return unit


def _no_hp(data):
    try:
        return normalisasi_no_hp(data.no_hp)
    except ValidationError:
        logger.warning("Nomor HP e-HRM untuk NIP %s tidak valid; diabaikan.", data.nip)
        return ""


def _username_ehrm(data, user_id=None):
    """Username dari e-HRM/User Info bila dapat dipakai, selain itu ""."""
    username = data.username
    if not username:
        return ""
    try:
        User._meta.get_field("username").clean(username, None)   # karakter & panjang
    except ValidationError:
        logger.warning("Username e-HRM untuk NIP %s tidak valid; diabaikan.", data.nip)
        return ""
    # Jangan mengambil format NIP (18 digit) milik orang lain, sama seperti UbahUsernameForm.
    if re.fullmatch(r"\d{18}", username) and username != data.nip:
        logger.warning("Username e-HRM untuk NIP %s berupa NIP lain; diabaikan.", data.nip)
        return ""
    if User.objects.filter(username__iexact=username).exclude(pk=user_id).exists():
        logger.warning("Username e-HRM untuk NIP %s sudah dipakai akun lain; diabaikan.", data.nip)
        return ""
    return username


def sinkron_profil(user, data: DataPegawai, *, dari_sso=False) -> list[str]:
    """Perbarui PegawaiProfile + User dari data e-HRM (atau User Info SSO bila `dari_sso`;
    waktu "terakhir sinkron e-HRM" tidak diubah). Kembalikan daftar field
    yang berubah (untuk log). Email/no_hp dilewati bila `*_dikunci`; nilai
    e-HRM yang kosong/tidak valid tidak menimpa nilai lama. Username hanya
    diisi bila belum ditetapkan (masih NIP bawaan) dan akun belum memiliki
    password, agar login password yang sudah dipakai tidak terputus."""
    berubah = []
    unit = _unit(data.kode_unit_organisasi)

    with transaction.atomic():
        profile = PegawaiProfile.objects.filter(user=user).first()
        if profile is None:
            profile = PegawaiProfile(user=user, nip=data.nip)
            berubah.append("profil")
        nilai_profil = {
            "nip": data.nip,
            "nama": data.nama,
            "jabatan": data.jabatan,
            "pangkat_golongan": data.pangkat_golongan,
            "unit_kerja": data.unit_kerja,
        }
        for field, nilai in nilai_profil.items():
            if nilai and getattr(profile, field) != nilai:
                setattr(profile, field, nilai)
                berubah.append(field)
        if unit and profile.unit_organisasi_id != unit.pk:
            profile.unit_organisasi = unit
            berubah.append("unit_organisasi")
        profile.save()

        depan, _, belakang = data.nama.partition(" ")
        if data.nama and (user.first_name, user.last_name) != (depan[:150], belakang[:150]):
            user.first_name, user.last_name = depan[:150], belakang[:150]
        if data.unit_kerja:
            user.unit_kerja = data.unit_kerja
        if unit:
            user.unit_organisasi = unit
        if data.email and not user.email_dikunci and user.email != data.email:
            if User.objects.filter(email__iexact=data.email).exclude(pk=user.pk).exists():
                logger.warning("Email e-HRM %s sudah dipakai akun lain; diabaikan.", data.email)
            else:
                user.email = data.email
                berubah.append("email")
        if user.username_bawaan() and not user.has_usable_password():
            username = _username_ehrm(data, user.pk)
            if username and user.username != username:
                user.username = username
                berubah.append("username")
        no_hp = _no_hp(data)
        if no_hp and not user.no_hp_dikunci and user.no_hp != no_hp:
            user.no_hp = no_hp
            berubah.append("no_hp")
        if not dari_sso:
            user.ehrm_sinkron_at = data.diambil_at or timezone.now()
        user.save()
        if not dari_sso:
            ResponseEhrm.tautkan(user, data.nip)

        # AB-08: setiap pegawai e-HRM memiliki role Pegawai.
        peran, dibuat = PeranUser.objects.get_or_create(user=user, role=User.Role.PEGAWAI)
        if not dibuat and not peran.is_active:
            peran.is_active = True
            peran.save(update_fields=["is_active"])
        user.reset_cache_peran()
    return berubah


def _username_tersedia(dasar):
    username, n = dasar, 0
    while User.objects.filter(username__iexact=username).exists():
        n += 1
        username = f"{dasar}-{n}"
    return username


def buat_user_dari_ehrm(data: DataPegawai, *, sso_sub=None, dari_sso=False) -> User:
    """User(sumber_akun=SSO, password unusable) + PegawaiProfile + PeranUser(pegawai).
    Username dari e-HRM/User Info; NIP bila kosong, tidak valid, atau sudah dipakai. `sso_sub` kosong = pra-daftar (ditautkan saat login
    SSO pertama berdasarkan NIP)."""
    with transaction.atomic():
        user = User(
            username=_username_ehrm(data) or _username_tersedia(data.nip),
            role=User.Role.PEGAWAI,
            sso_sub=sso_sub or None,
            sumber_akun=User.SumberAkun.SSO,
        )
        user.set_unusable_password()
        user.save()
        sinkron_profil(user, data, dari_sso=dari_sso)
    return user
