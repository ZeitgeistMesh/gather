from core.clients.gateway import GatewayClient


class InstagramClient(GatewayClient):
    def __init__(self, ur, loop, service="instagram"):
        super().__init__(ur, loop, service)
