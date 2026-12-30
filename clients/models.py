from django.conf import settings
from django.db import models
from django.utils import timezone


class ResponseEhrm(models.Model):
    """Respons API e-HRM per NIP. Selama barisnya ada, e-HRM tidak diminta lagi; baris hanya
    diperbarui bila pengguna atau Admin Biro PAKLN menekan tombol sinkron
    (`paspor.integrasi.ehrm.ambil_pegawai(..., segarkan=True)`).

    Berisi data pribadi (NIK, NPWP, alamat, dll.): jangan ditampilkan atau ditulis ke log."""

    # Hash password akun e-HRM: tidak dibutuhkan PASPOR dan berbahaya bila database bocor.
    FIELD_TIDAK_DISIMPAN = frozenset({"password"})

    # Kosong bila data sudah diambil tetapi akunnya belum dibuat (mis. pratinjau Pra-daftar).
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True, related_name="response_ehrm",
    )
    nip = models.CharField("NIP", max_length=20, unique=True)
    data = models.JSONField("Respons e-HRM")
    diambil_at = models.DateTimeField("Diambil dari e-HRM")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "response_ehrm"
        verbose_name = "Respons e-HRM"
        verbose_name_plural = "Respons e-HRM"

    def __str__(self):
        return f"Respons e-HRM {self.nip}"

    @classmethod
    def simpan(cls, nip, respons):
        data = {k: v for k, v in respons.items() if k.lower() not in cls.FIELD_TIDAK_DISIMPAN}
        return cls.objects.update_or_create(nip=nip, defaults={"data": data, "diambil_at": timezone.now()})[0]

    @classmethod
    def tautkan(cls, user, nip):
        """Relasikan baris `nip` ke akunnya (satu user satu baris)."""
        cls.objects.filter(user=user).exclude(nip=nip).update(user=None)
        cls.objects.filter(nip=nip).update(user=user)
