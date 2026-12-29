from django.apps import AppConfig


class AccountsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "accounts"
    verbose_name = "Akun & Profil Pegawai"

    def ready(self):
        from . import checks, signals  # noqa: F401  (pemeriksaan konfigurasi SSO; signal kompatibilitas PeranUser)
