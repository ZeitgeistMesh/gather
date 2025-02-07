import os

# import stripe
from django.conf import settings

os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"
# from redis import StrictRedis

# r = StrictRedis(unix_socket_path="/var/run/redis/redis.sock", db=0)

# if settings.STRIPE_TEST:
#     stripe.api_key = settings.STRIPE_API_KEY_TEST
# else:
#     stripe.api_key = settings.STRIPE_API_KEY_PROD
