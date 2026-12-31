"""Task Celery akun: sinkronisasi e-HRM yang diminta pengguna dari halaman Profil
(MEKANISME_LOGIN.MD §3.5). Dijalankan worker pada antrean `default`."""

from celery import shared_task

from logs.models import ActivityLog
from logs.utils import record_activity
from paspor.integrasi import ehrm

from .ehrm_sync import sinkron_profil
from .models import PegawaiProfile, User

JEDA_ULANG = 30   # detik antar percobaan saat e-HRM terganggu


def _selesai(user_id, status):
    User.objects.filter(pk=user_id).update(ehrm_sinkron_status=status)


def _catat_gagal(user_id, alasan):
    _selesai(user_id, User.StatusSinkron.GAGAL)
    user = User.objects.filter(pk=user_id).first()
    if user is not None:
        record_activity(
            None, ActivityLog.Aktivitas.SINKRON_EHRM_GAGAL, f"Sinkron e-HRM {user.username} gagal: {alasan}",
            status=ActivityLog.Status.GAGAL, user=user, target_type="user", target_id=user.pk,
        )


@shared_task(bind=True, name="accounts.sinkron_ehrm_user", queue="default", ignore_result=True, max_retries=3)
def sinkron_ehrm_user(self, user_id):
    """Ambil data pegawai dari e-HRM lalu perbarui profil. Aman dijalankan berulang."""
    nip = PegawaiProfile.objects.filter(user_id=user_id).values_list("nip", flat=True).first()
    if not nip:
        _selesai(user_id, User.StatusSinkron.GAGAL)
        return
    if ehrm.memakai_stub():   # jangan menimpa data pegawai asli dengan data contoh
        _catat_gagal(user_id, "e-HRM belum dikonfigurasi")
        return
    try:
        data = ehrm.ambil_pegawai(nip, segarkan=True)
    except ehrm.EhrmTidakTersedia as exc:
        if self.request.retries < self.max_retries:
            raise self.retry(exc=exc, countdown=JEDA_ULANG)
        _catat_gagal(user_id, "e-HRM tidak dapat dihubungi")
        return
    if data is None:
        _catat_gagal(user_id, "NIP tidak ditemukan di e-HRM")
        return

    try:
        # User dibaca setelah panggilan jaringan agar perubahan selama menunggu tidak tertimpa.
        user = User.objects.get(pk=user_id)
        berubah = sinkron_profil(user, data)
    except Exception:
        _catat_gagal(user_id, "data tidak dapat disimpan")
        raise
    _selesai(user_id, User.StatusSinkron.BERHASIL)
    record_activity(
        None, ActivityLog.Aktivitas.SINKRON_EHRM, f"Sinkron e-HRM {user.username} dari Profil",
        user=user, target_type="user", target_id=user.pk, detail=", ".join(berubah),
    )
