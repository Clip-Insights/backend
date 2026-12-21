from pathlib import Path

from django.core.management.base import BaseCommand

from core.openapi import build_schema, render


class Command(BaseCommand):
    help = "Write the OpenAPI document (see core/openapi.py) to the given path."

    def add_arguments(self, parser):
        parser.add_argument("output", type=Path)

    def handle(self, *args, output: Path, **options):
        output.write_text(render(build_schema()), encoding="utf-8")
        self.stdout.write(f"Wrote {output}")
