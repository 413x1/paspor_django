"""Audit berkas PDF yang SUDAH tersimpan terhadap konten aktif (paspor.pdf_aman).
Hanya melaporkan — tidak mengubah atau menghapus apa pun. Lihat
wiki/instructions/UPLOAD_PDF_BUGFIX_PLAN.MD (Fase 7).

    python manage.py audit_pdf_aktif [--maks-mb 20]

Semua FileField pada model aplikasi PASPOR dipindai, juga objek `fileupload.UploadedFile`
(yang menyimpan key storage di CharField). PDF yang dibuat sistem (DokumenGenerateLog)
ikut dipindai sebagai pembanding.
"""

from django.apps import apps
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand
from django.db import models

from paspor.pdf_aman import cari_objek_aktif

APP_PASPOR = ("paspor", "accounts", "pengajuan", "notifications", "logs", "fileupload")


class Command(BaseCommand):
    help = "Pindai PDF tersimpan terhadap konten aktif (JavaScript, aksi otomatis, berkas tertanam, …)."

    def add_arguments(self, parser):
        parser.add_argument("--maks-mb", type=int, default=20, help="Lewati berkas lebih besar dari ini (MB).")

    def _sumber(self):
        """(label, storage, name) untuk setiap berkas PDF yang tercatat di database."""
        for model in apps.get_models():
            if model._meta.app_label not in APP_PASPOR:
                continue
            for field in model._meta.get_fields():
                if not isinstance(field, models.FileField):
                    continue
                qs = model.objects.exclude(**{field.name: ""}).filter(**{f"{field.name}__iendswith": ".pdf"})
                for obj in qs.iterator():
                    berkas = getattr(obj, field.name)
                    yield f"{model._meta.label}#{obj.pk}.{field.name}", berkas.storage, berkas.name
        UploadedFile = apps.get_model("fileupload", "UploadedFile")
        for obj in UploadedFile.objects.filter(object_name__iendswith=".pdf").iterator():
            yield f"fileupload.UploadedFile#{obj.pk}", default_storage, obj.object_name

    def handle(self, *args, maks_mb=20, **options):
        diperiksa = bermasalah = dilewati = 0
        for label, storage, name in self._sumber():
            try:
                if storage.size(name) > maks_mb * 1024 * 1024:
                    dilewati += 1
                    self.stdout.write(self.style.WARNING(f"LEWATI (> {maks_mb} MB)  {label}  {name}"))
                    continue
                with storage.open(name, "rb") as f:
                    temuan = cari_objek_aktif(f.read())
            except Exception as exc:  # noqa: BLE001 - lanjutkan audit berkas lain
                dilewati += 1
                self.stdout.write(self.style.WARNING(f"GAGAL BACA  {label}  {name}: {exc}"))
                continue
            diperiksa += 1
            if temuan:
                bermasalah += 1
                self.stdout.write(self.style.ERROR(f"AKTIF  {label}  {name}: {', '.join(temuan)}"))
        ringkas = f"Diperiksa {diperiksa}, bermasalah {bermasalah}, dilewati/gagal {dilewati}."
        self.stdout.write(self.style.SUCCESS(ringkas) if not bermasalah else self.style.ERROR(ringkas))
