import json
from django.core.management.base import BaseCommand
from api.integrations.services import ingest_drop_folder


class Command(BaseCommand):
    help = "Ingest CSV/XML clearance hold files from drop_folder/incoming/"

    def handle(self, *args, **options):
        result = ingest_drop_folder()
        self.stdout.write(self.style.SUCCESS(json.dumps(result, indent=2)))