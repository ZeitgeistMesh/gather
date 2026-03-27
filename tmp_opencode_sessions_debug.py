from django.contrib.auth import get_user_model
from asgiref.sync import async_to_sync
from core.models import OpenCodeServer
from core.gateway import opencode_adapter
import json
import traceback

User = get_user_model()
u = User.objects.get(username="m")
s = OpenCodeServer.objects.get(user=u, name="NX")
print({"server": s.name, "base_url": s.base_url, "username": s.username})
try:
    rows = async_to_sync(opencode_adapter.list_sessions)(
        config={
            "base_url": s.base_url,
            "username": s.username,
            "password": s.password,
        }
    )
    print(type(rows).__name__, len(rows))
    print(json.dumps(rows[:5], indent=2)[:4000])
except Exception:
    traceback.print_exc()
