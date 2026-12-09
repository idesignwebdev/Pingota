"""Print or apply the MikroTik hotspot walled-garden entries needed for support chat."""
from __future__ import annotations

from urllib.parse import urlparse

from django.conf import settings
from django.core.management.base import BaseCommand

from apps.network import mikrotik
from apps.tenants.models import Router


class Command(BaseCommand):
    help = "Show or apply MikroTik hotspot walled-garden entries for the Pingota portal/chat host."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Push walled-garden entry to connected routers via API.")
        parser.add_argument("--router-id", type=str, default="", help="Optional single router UUID to update.")

    def handle(self, *args, **options):
        host = urlparse(settings.PUBLIC_BASE_URL).hostname or ""
        if not host:
            self.stderr.write("PUBLIC_BASE_URL has no hostname.")
            return

        self.stdout.write("Required MikroTik walled-garden entry:")
        self.stdout.write(f'  /ip hotspot walled-garden add dst-host="{host}" action=allow comment="pingota-chat"')

        if not options["apply"]:
            return

        qs = Router.objects.filter(enabled=True, status="connected")
        if options["router_id"]:
            qs = qs.filter(pk=options["router_id"])

        for router in qs:
            try:
                res = mikrotik.add_walled_garden_host(router, host)
                self.stdout.write(self.style.SUCCESS(f"{router.name}: {res.message}"))
            except Exception as exc:  # noqa: BLE001
                self.stderr.write(self.style.ERROR(f"{router.name}: {exc}"))
