from __future__ import annotations

from django.core.management.base import BaseCommand

from core.models import CommandChannelBinding


class Command(BaseCommand):
    help = (
        "List WhatsApp CommandChannelBinding objects with direction='ingress' and "
        "enabled=True. Use --disable to turn them all off (or --user-id to scope)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--user-id",
            default="",
            help="Restrict to a specific user ID (optional).",
        )
        parser.add_argument(
            "--disable",
            action="store_true",
            default=False,
            help="Disable every listed binding (sets enabled=False). Dry-run by default.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=False,
            help="Print what would be disabled without making changes (implied when --disable is not set).",
        )

    def handle(self, *args, **options):
        user_id = str(options.get("user_id") or "").strip()
        disable = bool(options.get("disable"))
        dry_run = bool(options.get("dry_run")) or not disable

        qs = CommandChannelBinding.objects.filter(
            direction="ingress",
            service="whatsapp",
            enabled=True,
        ).select_related("profile__user")

        if user_id:
            qs = qs.filter(profile__user__id=user_id)

        bindings = list(qs.order_by("profile__user__id", "channel_identifier"))

        if not bindings:
            self.stdout.write("No matching bindings found.")
            return

        self.stdout.write(
            f"Found {len(bindings)} WhatsApp ingress binding(s) with enabled=True:\n"
        )
        self.stdout.write(
            f"  {'ID':>6}  {'User ID':>6}  {'Username':<24}  {'Profile slug':<16}  Channel identifier"
        )
        self.stdout.write("  " + "-" * 90)

        for b in bindings:
            user = b.profile.user
            self.stdout.write(
                f"  {b.pk:>6}  {user.pk:>6}  {user.username:<24}  {b.profile.slug:<16}  {b.channel_identifier}"
            )

        if disable and not dry_run:
            ids = [b.pk for b in bindings]
            updated = CommandChannelBinding.objects.filter(pk__in=ids).update(
                enabled=False
            )
            self.stdout.write(f"\nDisabled {updated} binding(s).")
        else:
            self.stdout.write(
                "\n(dry-run — pass --disable to actually set enabled=False)"
            )
