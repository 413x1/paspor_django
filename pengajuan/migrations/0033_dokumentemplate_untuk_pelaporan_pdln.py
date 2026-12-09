from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("pengajuan", "0032_surat_tugas_data"),
    ]

    operations = [
        migrations.AddField(
            model_name="dokumentemplate",
            name="untuk_pelaporan_pdln",
            field=models.BooleanField(
                default=False,
                help_text="Tampil di halaman Pelaporan PDLN milik Pegawai. Matikan \"Tampilkan untuk Pegawai\" bila template ini hanya untuk Pelaporan PDLN, agar tidak ikut tampil di Unggah Dokumen.",
                verbose_name="Untuk Pelaporan PDLN",
            ),
        ),
    ]
