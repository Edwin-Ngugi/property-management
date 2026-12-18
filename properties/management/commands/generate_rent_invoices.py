
from datetime import datetime

from django.core.management.base import BaseCommand, CommandError

from properties.services.invoice_generation import (
    generate_monthly_invoices,
)


class Command(BaseCommand):
    help = "Generate monthly rent invoices for active leases."

    def add_arguments(self, parser):
        parser.add_argument(
            "--month",
            type=str,
            help="Billing month in YYYY-MM format. Defaults to current month."
        )

    def handle(self, *args, **options):

        month = options.get("month")

        billing_month = None

        if month:
            try:
                billing_month = datetime.strptime(
                    month,
                    "%Y-%m"
                ).date().replace(day=1)

            except ValueError:
                raise CommandError(
                    "Invalid month. Use the format YYYY-MM, e.g. 2026-12."
                )

        try:
            result = generate_monthly_invoices(billing_month)

        except Exception as error:
            raise CommandError(
                f"Invoice generation failed: {error}"
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"Invoice generation completed for "
                f"{result['billing_month']:%B %Y}"
            )
        )

        self.stdout.write(
            f"Eligible leases: {result['total_eligible_leases']}"
        )

        self.stdout.write(
            f"New invoices created: {result['created']}"
        )

        self.stdout.write(
            f"Existing invoices skipped: {result['existing']}"
        )
