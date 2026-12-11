"""Write one ISP's data backup to disk; intended for cron or a manual run."""
from __future__ import annotations

import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder

from apps.tenants.backup import backup_filename, build_isp_backup
from apps.tenants.models import Isp


class Command(BaseCommand):
    help = "Write a JSON backup of one ISP (--slug) or every ISP (--all) to DATA_DIR/backups."

    def add_arguments(self, parser):
        parser.add_argument("--slug", default="", help="ISP slug to back up.")
        parser.add_argument("--all", action="store_true", help="Back up every ISP.")
        parser.add_argument("--out", default="", help="Directory to write into (defaults to DATA_DIR/backups).")
        parser.add_argument("--dry-run", action="store_true", help="Build the document without writing a file.")

    def handle(self, *args, **options):
        if not options["slug"] and not options["all"]:
            raise CommandError("Pass --slug <slug> or --all.")

        isps = Isp.objects.all().order_by("slug")
        if options["slug"]:
            isps = isps.filter(slug=options["slug"])
            if not isps.exists():
                raise CommandError(f"No ISP with slug {options['slug']!r}.")

        target_dir = Path(options["out"]) if options["out"] else Path(settings.DATA_DIR) / "backups"
        if not options["dry_run"]:
            target_dir.mkdir(parents=True, exist_ok=True)

        for isp in isps:
            payload = build_isp_backup(isp)
            counts = payload["meta"]["counts"]
            if options["dry_run"]:
                self.stdout.write(f"{isp.slug}: {counts}")
                continue
            path = target_dir / backup_filename(isp)
            path.write_text(
                json.dumps(payload, cls=DjangoJSONEncoder, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            self.stdout.write(self.style.SUCCESS(f"{isp.slug}: {path} ({counts})"))
