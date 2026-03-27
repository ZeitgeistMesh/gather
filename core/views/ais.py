import json

import httpx
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import JsonResponse
from django.views import View

from core.forms import AIForm
from core.models import AI
from core.util import logs
from mixins.views import ObjectCreate, ObjectDelete, ObjectList, ObjectUpdate

log = logs.get_logger(__name__)


class AIList(LoginRequiredMixin, ObjectList):
    list_template = "partials/ai-list.html"
    model = AI
    page_title = "AI Models"
    # page_subtitle = "Add times here in order to permit trading."

    list_url_name = "ais"
    list_url_args = ["type"]

    submit_url_name = "ai_create"


class AICreate(LoginRequiredMixin, ObjectCreate):
    model = AI
    form_class = AIForm
    window_content = "partials/ai-form.html"

    submit_url_name = "ai_create"


class AIUpdate(LoginRequiredMixin, ObjectUpdate):
    model = AI
    form_class = AIForm
    window_content = "partials/ai-form.html"

    submit_url_name = "ai_update"


class AIDelete(LoginRequiredMixin, ObjectDelete):
    model = AI


class AIFetchModels(LoginRequiredMixin, View):
    """Proxy endpoint: fetch model list from an OpenAI-compatible provider."""

    def post(self, request):
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
        except Exception:
            return JsonResponse({"error": "Invalid JSON"}, status=400)

        base_url = str(body.get("base_url") or "").strip().rstrip("/")
        api_key = str(body.get("api_key") or "").strip()

        if not base_url:
            return JsonResponse({"error": "base_url is required"}, status=400)

        models_url = f"{base_url}/models"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        try:
            with httpx.Client(timeout=10) as client:
                resp = client.get(models_url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        except httpx.HTTPStatusError as exc:
            return JsonResponse(
                {"error": f"Provider returned {exc.response.status_code}"},
                status=502,
            )
        except Exception as exc:
            return JsonResponse({"error": str(exc)}, status=502)

        models = [
            item["id"]
            for item in (data.get("data") or [])
            if isinstance(item, dict) and item.get("id")
        ]
        return JsonResponse({"models": models})
