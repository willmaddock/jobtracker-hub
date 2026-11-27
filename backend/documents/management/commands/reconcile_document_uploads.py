from django.core.management.base import BaseCommand
from documents.upload_service import reconcile_due_uploads


class Command(BaseCommand):
    help = 'Advance at most 20 due durable uploads and 20 retired attempt cleanups once.'

    def handle(self, **options):
        count = reconcile_due_uploads(limit=20)
        self.stdout.write(f'Inspected {count} due upload operations; use scoped metadata for outcomes.')
