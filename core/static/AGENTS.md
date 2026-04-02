Source static files live here.

For Gather, `collectstatic` copies from `/code/xf/gather/core/static/` into `/code/xf/gather/static/`.
Nginx serves `/code/xf/gather/static/` directly on `nx` via `alias /code/xf/gather/static/;` in `/s/gather.zm.is.conf`.

Workflow:
- Edit files here first.
- Run `collectstatic`.
- Only edit `/code/xf/gather/static/` directly for assets that intentionally live only there.

If the same path exists in both `core/static/` and `static/`, the `core/static/` copy is the source of truth.
