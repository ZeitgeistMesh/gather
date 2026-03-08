from app.settings import *  # noqa


CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "gia-test-cache",
    }
}

CACHALOT_ENABLED = False
