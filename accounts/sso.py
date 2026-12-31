"""
Login SSO — alur inti yang TIDAK bergantung pada protokol
(IMPROVEMENT_PLAN_19102026.MD §4 & §9.1). Adaptor protokol SSO PU (`accounts/sso_pu.py`,
OAuth 2.0 Authorization Code) dan stub pengembangan memvalidasi identitas lalu memanggil
`masuk_dari_sso(request, sub=..., nip=..., klaim=...)`. Lihat MEKANISME_LOGIN.MD §3.
"""

import logging

from django.contrib.auth import login
from django.contrib.auth.backends import BaseBackend
from django.db import transaction

from logs.models import ActivityLog
from logs.utils import record_activity
from paspor.integrasi import ehrm

from .ehrm_sync import buat_user_dari_ehrm, sinkron_profil
from .models import PegawaiProfile, ResponseSso, User

logger = logging.getLogger(__name__)

BACKEND = "accounts.sso.SsoBackend"


class SsoGagal(Exception):
    """Login SSO ditolak. Pesannya aman untuk ditampilkan ke pengguna. `dicatat=True` bila
    kegagalan sudah ditulis ke Log Sistem (pemanggil tidak perlu mencatat ulang)."""

    def __init__(self, pesan, *, dicatat=False):
        super().__init__(pesan)
        self.dicatat = dicatat


class SsoBackend(BaseBackend):
    """Backend minimal agar sesi user yang masuk lewat SSO dikenali.
    `authenticate` selalu None: identitas sudah divalidasi adaptor protokol."""

    def authenticate(self, request, **kwargs):
        return None

    def get_user(self, user_id):
        return User.objects.filter(pk=user_id, is_active=True).first()


def _data_pegawai(nip, klaim):
    """`(data, dari_sso, gangguan)`. e-HRM adalah sumber utama; User Info SSO (`klaim`) dipakai bila
    e-HRM belum dikonfigurasi, terganggu, atau tidak memuat NIP. Data stub e-HRM hanya dipakai stub
    login (tanpa klaim), tidak pernah untuk pengguna SSO sungguhan."""
    if klaim and ehrm.memakai_stub():
        return ehrm.petakan(nip, klaim), True, False
    gangguan = False
    try:
        data = ehrm.ambil_pegawai(nip)
    except ehrm.EhrmTidakTersedia:
        data, gangguan = None, True
    if data is None and klaim:
        return ehrm.petakan(nip, klaim), True, gangguan
    return data, False, gangguan


def _cari_atau_buat(sub, nip, klaim):
    """Langkah 1–3: cari user by `sso_sub`, tautkan user lama by NIP, atau buat
    user baru dari e-HRM/User Info. Mengembalikan `(user, baru)`."""
    user = User.objects.filter(sso_sub=sub).first()
    if user:
        return user, False

    if nip:
        user = User.objects.filter(profile__nip=nip).first()
        if user:
            if user.sso_sub and user.sso_sub != sub:
                raise SsoGagal("Akun dengan NIP ini sudah tertaut ke identitas SSO lain. Hubungi Admin Biro PAKLN.")
            # Tautkan akun lama; password lama (bila ada) tetap berlaku.
            user.sso_sub = sub
            user.sumber_akun = User.SumberAkun.SSO
            user.save(update_fields=["sso_sub", "sumber_akun"])
            return user, False

    if not nip:
        raise SsoGagal("Identitas SSO tidak memuat NIP. Hubungi Admin Biro PAKLN.")
    data, dari_sso, gangguan = _data_pegawai(nip, klaim)
    if data is None:
        if gangguan:
            raise SsoGagal("Data kepegawaian tidak dapat diambil, coba lagi nanti.")
        raise SsoGagal("NIP Anda tidak ditemukan di e-HRM. Hubungi Admin Biro PAKLN.")
    return buat_user_dari_ehrm(data, sso_sub=sub, dari_sso=dari_sso), True


def masuk_dari_sso(request, *, sub: str, nip: str, klaim: dict) -> User:
    """
    1. User by sso_sub → ada: lanjut ke 4.
    2. User by profile__nip=nip → ada: tautkan (sso_sub=sub, sumber_akun=SSO).
    3. Tidak ada: buat user dari e-HRM, atau dari `klaim` (User Info SSO) bila e-HRM tidak
       dapat memberikannya. Tanpa keduanya → SsoGagal.
    4. user.is_active False → SsoGagal("Akun dinonaktifkan"). Akun admin Django (is_staff/
       is_superuser) → SsoGagal; penautan langkah 2 dibatalkan (Pedoman SSO PU: SSO tidak
       mencakup login admin/superuser).
    5. User lama: perbarui profil dari sumber yang sama (gangguan e-HRM → log, lanjut).
       `klaim` direkam di tabel `response_sso`.
    6. login(request, user, backend=SsoBackend); log auth.login_sso.
    """
    sub = (sub or "").strip()
    nip = (nip or "").strip()
    if not sub:
        raise SsoGagal("Respons SSO tidak valid.")
    if len(nip) > PegawaiProfile._meta.get_field("nip").max_length:
        raise SsoGagal("NIP dari SSO tidak valid. Hubungi Admin Biro PAKLN.")

    with transaction.atomic():
        user, baru = _cari_atau_buat(sub, nip, klaim)
        akun_admin = user.is_staff or user.is_superuser
        if akun_admin:
            transaction.set_rollback(True)  # jangan tautkan akun admin ke identitas SSO

    if akun_admin:
        record_activity(
            request, ActivityLog.Aktivitas.LOGIN_GAGAL, "Login SSO ditolak: akun admin/superuser",
            status=ActivityLog.Status.GAGAL, username=user.username,
        )
        raise SsoGagal(
            "Akun admin tidak dapat masuk lewat SSO. Silakan masuk dengan username dan password.", dicatat=True,
        )

    if not user.is_active:
        record_activity(
            request, ActivityLog.Aktivitas.LOGIN_GAGAL, "Login SSO ditolak: akun nonaktif",
            status=ActivityLog.Status.GAGAL, username=user.username,
        )
        raise SsoGagal("Akun Anda dinonaktifkan. Hubungi Admin Biro PAKLN.", dicatat=True)

    if not baru:
        nip_sinkron = nip or getattr(getattr(user, "profile", None), "nip", "")
        data, dari_sso, gangguan = _data_pegawai(nip_sinkron, klaim) if nip_sinkron else (None, False, False)
        if gangguan:
            record_activity(
                request, ActivityLog.Aktivitas.SINKRON_EHRM_GAGAL,
                "Sinkronisasi e-HRM saat login SSO gagal; memakai data SSO atau data terakhir",
                status=ActivityLog.Status.GAGAL, user=user, target_type="user", target_id=user.pk,
            )
        if data is not None:
            sinkron_profil(user, data, dari_sso=dari_sso)

    if klaim:
        ResponseSso.simpan(user, sso_id=sub, nip=nip, userinfo=klaim)

    login(request, user, backend=BACKEND)
    record_activity(request, ActivityLog.Aktivitas.LOGIN_SSO, "Login lewat SSO", user=user)
    return user
