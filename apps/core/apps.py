from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.core"
    verbose_name = _("Core")

    def ready(self) -> None:
        from . import (
            booking_register_signals,  # noqa: F401
            checks,  # noqa: F401
        )
