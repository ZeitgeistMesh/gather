import time
from urllib.parse import urlencode

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core import signing
from django.shortcuts import render
from django.views import View

from core.realtime.live_state_ws import LIVE_STATE_WS_TOKEN_SALT


class LiveStatePage(LoginRequiredMixin, View):
    def get(self, request):
        token = signing.dumps(
            {
                "u": request.user.id,
                "exp": int(time.time()) + 60 * 60 * 12,
            },
            salt=LIVE_STATE_WS_TOKEN_SALT,
        )
        ws_url = "/ws/live-state/?" + urlencode({"token": token})
        return render(request, "pages/live-state.html", {"ws_url": ws_url})
