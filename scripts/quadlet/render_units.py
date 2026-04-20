#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import shutil
from pathlib import Path


def parse_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def abs_from(base: Path, raw: str, fallback: str) -> Path:
    candidate = (raw or fallback).strip()
    if not candidate:
        candidate = fallback
    p = Path(candidate).expanduser()
    if not p.is_absolute():
        p = (base / p).resolve()
    return p


def write_unit(path: Path, content: str) -> None:
    path.write_text(content.strip() + "\n")


def env_truthy(value: str | None, default: bool = False) -> bool:
    raw = str(value or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stack-env", default="stack.env")
    parser.add_argument(
        "--output-dir", default=str(Path.home() / ".config/containers/systemd")
    )
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[2]
    stack_env_path = abs_from(repo_root, args.stack_env, "stack.env")
    env = parse_env(stack_env_path)
    stack_id = str(env.get("GIA_STACK_ID") or env.get("STACK_ID") or "").strip()
    stack_id = "".join(
        ch if (ch.isalnum() or ch in "._-") else "-" for ch in stack_id
    ).strip("-")

    def with_stack(base: str) -> str:
        return f"{base}_{stack_id}" if stack_id else base

    unit_prefix = f"gather-{stack_id}" if stack_id else "gather"
    pod_ref = f"{unit_prefix}.pod"
    target_ref = f"{unit_prefix}.target"
    stack_offset_raw = str(env.get("GIA_STACK_PORT_OFFSET") or "").strip()
    if stack_offset_raw:
        try:
            stack_port_offset = max(0, int(stack_offset_raw))
        except Exception:
            stack_port_offset = 0
    elif stack_id:
        stack_port_offset = (sum(ord(ch) for ch in stack_id) % 500) + 1
    else:
        stack_port_offset = 0
    signal_public_port = int(
        env.get("SIGNAL_PUBLIC_PORT") or (8080 + stack_port_offset)
    )
    signal_enabled = env_truthy(env.get("SIGNAL_ENABLED"), default=True)
    signal_image = str(
        env.get("SIGNAL_IMAGE") or "docker.io/bbernhard/signal-cli-rest-api:0.98"
    ).strip()
    signal_mode = str(env.get("SIGNAL_MODE") or "json-rpc").strip() or "json-rpc"
    signal_receive_webhook_url = str(
        env.get("SIGNAL_RECEIVE_WEBHOOK_URL") or "http://127.0.0.1:8766/signal/webhook"
    ).strip()

    repo_dir = abs_from(repo_root, env.get("REPO_DIR", "."), ".")
    host_uid = int(os.getuid())
    host_gid = int(os.getgid())
    app_db_file = abs_from(
        repo_root, env.get("APP_DATABASE_FILE", "./db.sqlite3"), "./db.sqlite3"
    )
    app_db_basename = app_db_file.name
    sqlite_data_dir = abs_from(
        repo_root,
        env.get("QUADLET_SQLITE_DATA_DIR", "./.podman/gia_sqlite_data"),
        "./.podman/gia_sqlite_data",
    )
    host_db_file = (sqlite_data_dir / app_db_basename).resolve()
    app_db_path_in_container = f"/conf/{app_db_basename}"

    redis_data_dir = abs_from(
        repo_root,
        env.get("QUADLET_REDIS_DATA_DIR", "./.podman/gia_redis_data"),
        "./.podman/gia_redis_data",
    )
    manticore_data_dir = abs_from(
        repo_root,
        env.get("QUADLET_MANTICORE_DATA_DIR", "./.podman/gia_manticore_data"),
        "./.podman/gia_manticore_data",
    )
    manticore_run_dir = abs_from(
        repo_root,
        env.get("QUADLET_MANTICORE_RUN_DIR", "./.podman/gia_manticore_run"),
        "./.podman/gia_manticore_run",
    )
    whatsapp_data_dir = abs_from(
        repo_root,
        env.get("QUADLET_WHATSAPP_DATA_DIR", "./.podman/gia_whatsapp_data"),
        "./.podman/gia_whatsapp_data",
    )

    vrun_dir = Path("/code/run") / stack_id if stack_id else Path("/code/run")
    signal_cli_dir = (repo_dir / "signal-cli-config").resolve()
    redis_conf = (repo_dir / "docker" / "redis.conf").resolve()

    for p in (
        redis_data_dir,
        manticore_data_dir,
        manticore_run_dir,
        whatsapp_data_dir,
        sqlite_data_dir,
        vrun_dir,
        signal_cli_dir,
    ):
        p.mkdir(parents=True, exist_ok=True)
    for p in (
        sqlite_data_dir,
        redis_data_dir,
        manticore_data_dir,
        manticore_run_dir,
        whatsapp_data_dir,
    ):
        p.chmod(0o777)
    vrun_dir.chmod(0o770)
    if (
        app_db_file.resolve() != host_db_file
        and app_db_file.exists()
        and not host_db_file.exists()
    ):
        shutil.copy2(app_db_file, host_db_file)
    host_db_file.touch(exist_ok=True)
    host_db_file.chmod(0o666)

    out_dir = Path(args.output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    env_file = stack_env_path

    pod_lines = [
        "[Unit]",
        "Description=Gather Pod",
        "",
        "[Pod]",
        f"PodName={with_stack('gather')}",
        "UserNS=keep-id",
    ]
    if signal_enabled:
        pod_lines.append(f"PublishPort={signal_public_port}:8080")
    pod_lines.extend(["", "[Install]", "WantedBy=default.target"])
    pod_unit = "\n".join(pod_lines)

    target_wants = [
        f"{unit_prefix}-redis.service",
        f"{unit_prefix}-migration.service",
        f"{unit_prefix}-collectstatic.service",
        f"{unit_prefix}-app.service",
        f"{unit_prefix}-ur.service",
        f"{unit_prefix}-scheduling.service",
    ]
    target_after = [
        f"{unit_prefix}-redis.service",
        f"{unit_prefix}-migration.service",
        f"{unit_prefix}-collectstatic.service",
    ]
    if signal_enabled:
        target_wants.insert(1, f"{unit_prefix}-signal.service")
        target_after.insert(1, f"{unit_prefix}-signal.service")

    target_unit = f"""
[Unit]
Description=Gather Stack Target
Wants={" ".join(target_wants)}
After={" ".join(target_after)}

[Install]
WantedBy=default.target
"""

    redis_unit = f"""
[Unit]
Description=Gather Redis
PartOf={target_ref}
After=network-online.target
Wants=network-online.target

[Container]
Image=docker.io/library/redis:latest
        ContainerName={with_stack("redis-gather")}
Pod={pod_ref}
Volume={redis_conf}:/etc/redis.conf:ro
Volume={redis_data_dir}:/data
Volume={vrun_dir}:/var/run
Exec=redis-server /etc/redis.conf

[Service]
Restart=always
RestartSec=2

[Install]
WantedBy={target_ref}
"""

    signal_unit = f"""
[Unit]
Description=Gather Signal API
PartOf={target_ref}
After=network-online.target {unit_prefix}-ur.service
Wants=network-online.target

[Container]
Image={signal_image}
ContainerName={with_stack("signal-gather")}
Pod={pod_ref}
User=0:0
Volume={signal_cli_dir}:/home/.local/share/signal-cli
Environment=MODE={signal_mode}
Environment=RECEIVE_WEBHOOK_URL={signal_receive_webhook_url}
Environment=SIGNAL_CLI_UID={host_uid}
Environment=SIGNAL_CLI_GID={host_gid}
Environment=SIGNAL_CLI_CHOWN_ON_STARTUP=false

[Service]
Restart=always
RestartSec=2

[Install]
WantedBy={target_ref}
"""

    manticore_unit = f"""
[Unit]
Description=Gather Manticore
PartOf={target_ref}
After=network-online.target
Wants=network-online.target

[Container]
Image=docker.io/manticoresearch/manticore:latest
ContainerName={with_stack("manticore-gather")}
Pod={pod_ref}
User={host_uid}:{host_gid}
Volume={manticore_data_dir}:/var/lib/manticore
Volume={manticore_run_dir}:/run/manticore
Volume={manticore_run_dir}:/var/run/mysqld

[Service]
Restart=always
RestartSec=2

[Install]
WantedBy={target_ref}
"""

    def gather_container(
        name: str,
        container_name: str,
        command: str,
        include_whatsapp: bool,
        after: str,
        requires: str,
        one_shot: bool = False,
    ) -> str:
        lines = [
            "[Unit]",
            f"Description={name}",
            f"PartOf={target_ref}",
            f"After={after}",
            f"Requires={requires}",
            "",
            "[Container]",
            "Image=localhost/xf/python-base:latest",
            f"ContainerName={container_name}",
            f"Pod={pod_ref}",
            f"User={host_uid}:{host_gid}",
            f"EnvironmentFile={env_file}",
            "Environment=SIGNAL_HTTP_URL=http://localhost:8080",
            f"Environment=APP_DATABASE_PATH={app_db_path_in_container}",
            f"Volume={repo_dir}:/code",
            f"Volume={sqlite_data_dir}:/conf",
            f"Volume={vrun_dir}:/var/run",
        ]
        if include_whatsapp:
            lines.append(
                f"Volume={whatsapp_data_dir}:{env.get('WHATSAPP_DB_DIR', '/var/tmp/whatsapp')}"
            )
        lines.append(f"Exec={command}")
        lines.extend(["", "[Service]"])
        if one_shot:
            lines.extend(
                [
                    "Type=oneshot",
                    "RemainAfterExit=yes",
                    "TimeoutStartSec=0",
                    f"ExecStartPre=/bin/sh -c 'for i in $(seq 1 60); do [ -S {vrun_dir}/redis-gather.sock ] && exit 0; sleep 1; done; exit 1'",
                ]
            )
        else:
            lines.extend(
                [
                    "Restart=always",
                    "RestartSec=2",
                ]
            )
        lines.extend(["", "[Install]", "WantedBy=gather.target"])
        lines[-1] = f"WantedBy={target_ref}"
        return "\n".join(lines)

    migration_dependencies = [f"{unit_prefix}-redis.service"]
    if signal_enabled:
        migration_dependencies.append(f"{unit_prefix}-signal.service")

    migration_unit = gather_container(
        "Gather Migration",
        with_stack("migration-gather"),
        "sh -c '. /venv/bin/activate && python manage.py migrate --noinput'",
        include_whatsapp=False,
        after=" ".join(migration_dependencies),
        requires=" ".join(migration_dependencies),
        one_shot=True,
    )

    collectstatic_unit = gather_container(
        "Gather Collectstatic",
        with_stack("collectstatic-gather"),
        "sh -c '. /venv/bin/activate && python manage.py collectstatic --noinput'",
        include_whatsapp=False,
        after=f"{unit_prefix}-migration.service",
        requires=f"{unit_prefix}-migration.service",
        one_shot=True,
    )

    app_unit = gather_container(
        "Gather App",
        with_stack("asgi-gather"),
        "sh -c 'rm -f /var/run/asgi-gather.sock && . /venv/bin/activate && exec python -m hypercorn app.asgi:application --bind unix:/var/run/asgi-gather.sock --workers 1'",
        include_whatsapp=True,
        after=f"{unit_prefix}-collectstatic.service {unit_prefix}-redis.service",
        requires=f"{unit_prefix}-collectstatic.service {unit_prefix}-redis.service",
    )

    ur_unit = gather_container(
        "Gather Unified Router",
        with_stack("ur-gather"),
        "sh -c '. /venv/bin/activate && python manage.py ur'",
        include_whatsapp=True,
        after=f"{unit_prefix}-collectstatic.service {unit_prefix}-redis.service",
        requires=f"{unit_prefix}-collectstatic.service {unit_prefix}-redis.service",
    )

    scheduling_unit = gather_container(
        "Gather Scheduling",
        with_stack("scheduling-gather"),
        "sh -c '. /venv/bin/activate && python manage.py scheduling'",
        include_whatsapp=False,
        after=f"{unit_prefix}-collectstatic.service {unit_prefix}-redis.service",
        requires=f"{unit_prefix}-collectstatic.service {unit_prefix}-redis.service",
    )

    write_unit(out_dir / f"{unit_prefix}.pod", pod_unit)
    write_unit(out_dir / f"{unit_prefix}.target", target_unit)
    write_unit(out_dir / f"{unit_prefix}-redis.container", redis_unit)
    write_unit(out_dir / f"{unit_prefix}-manticore.container", manticore_unit)
    signal_unit_path = out_dir / f"{unit_prefix}-signal.container"
    if signal_enabled:
        write_unit(signal_unit_path, signal_unit)
    elif signal_unit_path.exists():
        signal_unit_path.unlink()
    write_unit(out_dir / f"{unit_prefix}-migration.container", migration_unit)
    write_unit(out_dir / f"{unit_prefix}-collectstatic.container", collectstatic_unit)
    write_unit(out_dir / f"{unit_prefix}-app.container", app_unit)
    write_unit(out_dir / f"{unit_prefix}-ur.container", ur_unit)
    write_unit(out_dir / f"{unit_prefix}-scheduling.container", scheduling_unit)

    print(f"Wrote Quadlet units to: {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
