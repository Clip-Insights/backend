"""Create Paddle products/prices for every purchasable plan and store the ids
in PaddlePlanMap. The plan catalog itself is owned by the `plans` app (seeded
by its migrations, tuned in the admin) — this command only wires Paddle.

Idempotent: existing Paddle ids are kept; only missing objects are created.
Annual prices are sold at 10x monthly (two months free).

Stored ids are checked against the configured Paddle account first. Sandbox and
live are separate accounts, so after switching PADDLE_ENV the stored ids do not
exist there. The command then stops, and `--new-account` replaces them.

    uv run python manage.py setup_billing [--new-account]
"""
from django.core.management.base import BaseCommand, CommandError

from billing.models import PaddlePlanMap, Subscription
from integrations.registry import get_payment
from plans.models import Plan

ANNUAL_MONTHS = 10


def _belongs_to_account(payment, plan, mapping) -> bool:
    """Whether the account has every stored price. Raises when one charges another amount than the plan."""
    monthly = int(plan.monthly_price_usd * 100)
    for price_id, expected in (
        (mapping.paddle_price_id_monthly, monthly),
        (mapping.paddle_price_id_annual, monthly * ANNUAL_MONTHS),
    ):
        if not price_id:
            continue
        charged = payment.price_amount_cents(price_id)
        if charged is None:
            return False
        if charged != expected:
            raise CommandError(
                f"Paddle charges ${charged / 100:.2f} for {plan.slug} ({price_id}), but the plan says "
                f"${expected / 100:.2f}. Nothing was changed. Restore the plan price: a replaced price id "
                "would stop renewals of current subscribers from being recognised."
            )
    return True


class Command(BaseCommand):
    help = "Sync purchasable plans to Paddle (products + monthly/annual prices)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--new-account", action="store_true",
            help="Replace stored ids that the configured Paddle account does not have (sandbox to live).",
        )

    def handle(self, *args, **options):
        payment = get_payment()
        purchasable = Plan.objects.filter(is_active=True, monthly_price_usd__gt=0)
        if not purchasable.exists():
            self.stdout.write(self.style.WARNING("No purchasable plans found (run plans migrations first)."))
            return

        mappings = [PaddlePlanMap.objects.get_or_create(plan=plan)[0] for plan in purchasable]
        foreign = [m for m in mappings if not _belongs_to_account(payment, m.plan, m)]
        if foreign and not options["new_account"]:
            raise CommandError(
                f"The {payment.environment} Paddle account does not have the stored prices of "
                f"{', '.join(m.plan.slug for m in foreign)}. Nothing was changed. If this database is moving to "
                "that account, rerun with --new-account."
            )
        if foreign:
            old = Subscription.objects.exclude(status="canceled").count()
            if old:
                self.stdout.write(self.style.WARNING(
                    f"{old} subscription(s) recorded before this switch still grant access and block a new "
                    "checkout. Review them; see docs/PADDLE_BILLING.md."
                ))
        for mapping in foreign:
            mapping.paddle_product_id = mapping.paddle_price_id_monthly = mapping.paddle_price_id_annual = ""

        for mapping in mappings:
            plan = mapping.plan
            annual_usd = plan.monthly_price_usd * ANNUAL_MONTHS
            if not mapping.paddle_product_id:
                mapping.paddle_product_id = payment.create_product(
                    name=f"Clip Insights {plan.name}",
                    description=plan.description or f"Clip Insights {plan.name} subscription",
                )
                self.stdout.write(f"  Paddle product for {plan.slug}: {mapping.paddle_product_id}")
            if not mapping.paddle_price_id_monthly:
                mapping.paddle_price_id_monthly = payment.create_price(
                    mapping.paddle_product_id,
                    int(plan.monthly_price_usd * 100),
                    "month",
                    f"{plan.name} monthly",
                )
                self.stdout.write(f"  Monthly price for {plan.slug}: {mapping.paddle_price_id_monthly}")
            if not mapping.paddle_price_id_annual:
                mapping.paddle_price_id_annual = payment.create_price(
                    mapping.paddle_product_id,
                    int(annual_usd * 100),
                    "year",
                    f"{plan.name} annual",
                )
                self.stdout.write(f"  Annual price for {plan.slug}: {mapping.paddle_price_id_annual}")
            mapping.annual_price_usd = annual_usd
            mapping.save()

        self.stdout.write(self.style.SUCCESS("Paddle catalog synced."))
