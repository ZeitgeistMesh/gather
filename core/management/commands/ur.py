import asyncio

from django.core.management.base import BaseCommand

from core.gateway import data_entry as data_entry_gateway
from core.modules.router import UnifiedRouter
from core.util import logs

log = logs.get_logger("UR")


class Command(BaseCommand):
    def handle(self, *args, **options):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        data_entry_gateway.ensure_opencode_relay(loop)
        instance = UnifiedRouter(loop)

        # instance.start()

        instance.run()
