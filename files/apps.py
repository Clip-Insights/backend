from django.apps import AppConfig


class FilesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "files"
    label = "userspace"

    def ready(self):
        from . import signals  # noqa: F401  (removes a deleted user's files and folders)
