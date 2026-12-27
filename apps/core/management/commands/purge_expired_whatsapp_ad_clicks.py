from django.core.management.base import BaseCommand

from apps.core.whatsapp_ad_click import purge_expired


class Command(BaseCommand):
    help = "Remove expired encrypted WhatsApp ad-click evidence from the private site database."

    def handle(self, *args, **options):
        total = 0
        while batch := purge_expired():
            total += batch
        self.stdout.write(str(total))
