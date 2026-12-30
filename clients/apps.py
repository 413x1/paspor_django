from django.apps import AppConfig


class ClientsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "clients"
    verbose_name = "Klien API Eksternal"

    def ready(self):
        from . import checks  # noqa: F401
