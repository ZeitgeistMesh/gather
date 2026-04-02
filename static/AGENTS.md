This is the Gather nginx-served static directory.

On `nx`, `/s/gather.zm.is.conf` serves this path directly with:
- `alias /code/xf/gather/static/;`

Important:
- Many files here are `collectstatic` output from `/code/xf/gather/core/static/`.
- If a file also exists under `core/static/`, edit `/code/xf/gather/core/static/` and rerun `collectstatic` instead of patching this copy.
- Only keep hand-edited files here if they intentionally do not live under `core/static/`.
