from django.core.management.base import BaseCommand

from core.mcp.server import run_stdio_server


class Command(BaseCommand):
    help = "Run Gather MCP stdio server with manticore/task/documentation tools."

    def handle(self, *args, **options):
        _ = args, options
        run_stdio_server()
