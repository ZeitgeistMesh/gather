QUADLET_MGR := ./scripts/quadlet/manage.sh

run:
	bash $(QUADLET_MGR) up

build:
	OPERATION=uwsgi podman build --build-arg OPERATION=uwsgi -t localhost/xf/gia:prod -f Dockerfile .

stop:
	bash $(QUADLET_MGR) down

log:
	bash $(QUADLET_MGR) logs

status:
	bash $(QUADLET_MGR) status

quadlet-install:
	bash $(QUADLET_MGR) install

compose-run:
	docker-compose --env-file=stack.env up -d

compose-stop:
	docker-compose --env-file=stack.env down

compose-log:
	docker-compose --env-file=stack.env logs -f --names

test:
	@if command -v docker-compose >/dev/null 2>&1; then \
		docker-compose --env-file=stack.env run --rm app sh -c ". /venv/bin/activate && python manage.py test $(MODULES) -v 2"; \
	else \
		podman exec gia sh -lc "cd /code && . /venv/bin/activate && python manage.py test $(MODULES) -v 2"; \
	fi

migrate:
	docker-compose --env-file=stack.env run --rm app sh -c ". /venv/bin/activate && python manage.py migrate"

makemigrations:
	docker-compose --env-file=stack.env run --rm app sh -c ". /venv/bin/activate && python manage.py makemigrations"

auth:
	docker-compose --env-file=stack.env run --rm app sh -c ". /venv/bin/activate && python manage.py createsuperuser"

token:
	docker-compose --env-file=stack.env run --rm app sh -c ". /venv/bin/activate && python manage.py addstatictoken m"
