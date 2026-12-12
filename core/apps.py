from django.apps import AppConfig


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "core"
    verbose_name = "CollabDocs"

    def ready(self):
        # Importing the module registers the @receiver-decorated handlers.
        from . import signals  # noqa: F401
