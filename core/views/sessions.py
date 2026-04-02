from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import Http404

from core.forms import SessionForm
from core.models import ChatSession
from core.util import logs
from mixins.views import ObjectCreate, ObjectDelete, ObjectList, ObjectUpdate

log = logs.get_logger(__name__)


class SessionPageGuardMixin:
    disabled_type = "page"

    def dispatch(self, request, *args, **kwargs):
        if str(kwargs.get("type") or "").strip().lower() == self.disabled_type:
            raise Http404()
        return super().dispatch(request, *args, **kwargs)


class SessionList(SessionPageGuardMixin, LoginRequiredMixin, ObjectList):
    list_template = "partials/session-list.html"
    model = ChatSession
    page_title = "Chat Sessions"
    # page_subtitle = "Add times here in order to permit trading."

    list_url_name = "sessions"
    list_url_args = ["type"]

    submit_url_name = "session_create"


class SessionCreate(SessionPageGuardMixin, LoginRequiredMixin, ObjectCreate):
    model = ChatSession
    form_class = SessionForm

    submit_url_name = "session_create"


class SessionUpdate(SessionPageGuardMixin, LoginRequiredMixin, ObjectUpdate):
    model = ChatSession
    form_class = SessionForm

    submit_url_name = "session_update"


class SessionDelete(SessionPageGuardMixin, LoginRequiredMixin, ObjectDelete):
    model = ChatSession
