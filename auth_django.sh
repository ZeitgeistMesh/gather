#!/bin/sh
podman exec -i gia sh -c "cd /code && . /venv/bin/activate && python auth_django.py"
#cd /code
#. /code/xf/GIA/genv/bin/activate
#exec python /code/xf/GIA/auth_django.py


set -e
podman exec -i gia sh -c '
  cd /code &&
  . /venv/bin/activate &&
  exec python auth_django.py
'
