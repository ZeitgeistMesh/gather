import json

from asgiref.sync import async_to_sync
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import JsonResponse
from django.views import View

from core.forms import AIForm
from core.messaging import ai as ai_runner
from core.models import AI
from core.util import logs
from mixins.views import ObjectCreate, ObjectDelete, ObjectList, ObjectUpdate

log = logs.get_logger(__name__)


def _normalize_available_models_payload(
    raw_value, *, selected_model: str = ""
) -> list[dict]:
    payload = raw_value
    if isinstance(raw_value, str):
        text = str(raw_value or "").strip()
        if not text:
            payload = []
        else:
            try:
                payload = json.loads(text)
            except Exception:
                payload = []
    rows = []
    seen = set()
    for item in payload or []:
        if isinstance(item, str):
            name = str(item or "").strip()
            provider_model = name
        elif isinstance(item, dict):
            name = str(item.get("name") or item.get("provider_model") or "").strip()
            provider_model = str(
                item.get("provider_model") or item.get("model") or name
            ).strip()
        else:
            continue
        if not provider_model:
            continue
        if not name:
            name = provider_model
        key = (name.lower(), provider_model.lower())
        if key in seen:
            continue
        seen.add(key)
        rows.append({"name": name, "provider_model": provider_model})
    current_model = str(selected_model or "").strip()
    if current_model:
        current_key = (current_model.lower(), current_model.lower())
        current_by_provider = {
            str(row.get("provider_model") or "").lower() for row in rows
        }
        if current_model.lower() not in current_by_provider and current_key not in seen:
            rows.append({"name": current_model, "provider_model": current_model})
    return rows


class AIProviderModelStorageMixin:
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title_singular"] = "Provider"
        form = context.get("form")
        if form is not None:
            raw_value = (
                self.request.POST.get("available_models_json") if self.request else ""
            )
            if raw_value is None or raw_value == "":
                raw_value = getattr(
                    getattr(form, "instance", None), "available_models", []
                )
            selected_model = str(form["model"].value() or "").strip()
            context["available_models_json"] = json.dumps(
                _normalize_available_models_payload(
                    raw_value,
                    selected_model=selected_model,
                )
            )
        return context

    def post_save(self, obj):
        raw_value = (
            self.request.POST.get("available_models_json") if self.request else ""
        )
        normalized = _normalize_available_models_payload(
            raw_value,
            selected_model=str(getattr(obj, "model", "") or "").strip(),
        )
        if list(getattr(obj, "available_models", []) or []) != normalized:
            obj.available_models = normalized
            obj.save(update_fields=["available_models"])


class AIList(LoginRequiredMixin, ObjectList):
    list_template = "partials/ai-list.html"
    model = AI
    page_title = "AI Providers"
    # page_subtitle = "Add times here in order to permit trading."

    list_url_name = "ais"
    list_url_args = ["type"]

    submit_url_name = "ai_create"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title_singular"] = "Provider"
        return context


class AICreate(AIProviderModelStorageMixin, LoginRequiredMixin, ObjectCreate):
    model = AI
    form_class = AIForm
    window_content = "partials/ai-form.html"

    submit_url_name = "ai_create"


class AIUpdate(AIProviderModelStorageMixin, LoginRequiredMixin, ObjectUpdate):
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

        try:
            models = async_to_sync(ai_runner.fetch_provider_models)(base_url, api_key)
        except Exception as exc:
            return JsonResponse({"error": str(exc)}, status=502)
        return JsonResponse({"models": models})
