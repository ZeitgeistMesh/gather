from __future__ import annotations

import hashlib
import time
from typing import Any

from django.conf import settings

from core.events.manticore import ManticoreEventLedgerBackend


class ManticoreHealthStoreBackend(ManticoreEventLedgerBackend):
    def __init__(self):
        super().__init__()
        self.points_table = (
            str(
                getattr(
                    settings,
                    "MANTICORE_HEALTH_POINT_TABLE",
                    "gia_health_points",
                )
            ).strip()
            or "gia_health_points"
        )
        self.rollups_table = (
            str(
                getattr(
                    settings,
                    "MANTICORE_HEALTH_ROLLUP_TABLE",
                    "gia_health_rollups",
                )
            ).strip()
            or "gia_health_rollups"
        )
        self._points_cache_key = f"{self.base_url}|{self.points_table}"
        self._rollups_cache_key = f"{self.base_url}|{self.rollups_table}"

    def ensure_points_table(self) -> None:
        last_ready = float(
            self._table_ready_cache.get(self._points_cache_key, 0.0) or 0.0
        )
        if (time.time() - last_ready) <= float(self._table_ready_ttl_seconds):
            return
        self._sql(
            (
                f"CREATE TABLE IF NOT EXISTS {self.points_table} ("
                "id BIGINT,"
                "user_id BIGINT,"
                "source_namespace STRING,"
                "integration_id STRING,"
                "group_id STRING,"
                "definition_id STRING,"
                "entity_key STRING,"
                "field_key STRING,"
                "external_key STRING,"
                "entry_id STRING,"
                "measured_at BIGINT,"
                "source_date_ts BIGINT,"
                "value_float FLOAT,"
                "unit STRING,"
                "granularity STRING"
                ") engine='columnar'"
            )
        )
        self._table_ready_cache[self._points_cache_key] = time.time()

    def ensure_rollups_table(self) -> None:
        last_ready = float(
            self._table_ready_cache.get(self._rollups_cache_key, 0.0) or 0.0
        )
        if (time.time() - last_ready) <= float(self._table_ready_ttl_seconds):
            return
        self._sql(
            (
                f"CREATE TABLE IF NOT EXISTS {self.rollups_table} ("
                "id BIGINT,"
                "user_id BIGINT,"
                "source_namespace STRING,"
                "definition_id STRING,"
                "field_key STRING,"
                "window_key STRING,"
                "bucket_ts BIGINT,"
                "open_value FLOAT,"
                "high_value FLOAT,"
                "low_value FLOAT,"
                "close_value FLOAT,"
                "sum_value FLOAT,"
                "avg_value FLOAT,"
                "sample_n INTEGER"
                ") engine='columnar'"
            )
        )
        self._table_ready_cache[self._rollups_cache_key] = time.time()

    def _point_doc_id(
        self,
        *,
        user_id: int,
        source_namespace: str,
        definition_id: str,
        field_key: str,
        external_key: str,
    ) -> int:
        digest = hashlib.blake2b(
            (
                f"{int(user_id)}|{source_namespace}|{definition_id}|"
                f"{field_key}|{external_key}"
            ).encode("utf-8"),
            digest_size=8,
        ).digest()
        return max(1, int.from_bytes(digest, byteorder="big", signed=False))

    def upsert_point(
        self,
        *,
        user_id: int,
        source_namespace: str,
        integration_id: str,
        group_id: str,
        definition_id: str,
        entity_key: str,
        field_key: str,
        external_key: str,
        entry_id: str,
        measured_at: int,
        source_date_ts: int,
        value_float: float,
        unit: str = "",
        granularity: str = "",
    ) -> None:
        self.ensure_points_table()
        doc_id = self._point_doc_id(
            user_id=user_id,
            source_namespace=source_namespace,
            definition_id=definition_id,
            field_key=field_key,
            external_key=external_key,
        )
        self._sql(
            f"REPLACE INTO {self.points_table} "
            "(id,user_id,source_namespace,integration_id,group_id,definition_id,entity_key,field_key,external_key,entry_id,measured_at,source_date_ts,value_float,unit,granularity) "
            f"VALUES ({doc_id},{int(user_id)},'{self._escape(source_namespace)}',"
            f"'{self._escape(integration_id)}','{self._escape(group_id)}',"
            f"'{self._escape(definition_id)}','{self._escape(entity_key)}',"
            f"'{self._escape(field_key)}','{self._escape(external_key)}',"
            f"'{self._escape(entry_id)}',{int(measured_at)},{int(source_date_ts)},"
            f"{float(value_float)},'{self._escape(unit)}','{self._escape(granularity)}')"
        )

    def purge_namespace(self, *, user_id: int, source_namespace: str) -> None:
        self.ensure_points_table()
        self.ensure_rollups_table()
        where = (
            f"user_id={int(user_id)} AND "
            f"source_namespace='{self._escape(source_namespace)}'"
        )
        self._sql(f"DELETE FROM {self.points_table} WHERE {where}")
        self._sql(f"DELETE FROM {self.rollups_table} WHERE {where}")

    def latest_measured_at(
        self,
        *,
        user_id: int,
        source_namespace: str,
        definition_id: str,
        field_key: str,
    ) -> int:
        self.ensure_points_table()
        rows = self.query_rows(
            f"SELECT measured_at FROM {self.points_table} "
            f"WHERE user_id={int(user_id)} "
            f"AND source_namespace='{self._escape(source_namespace)}' "
            f"AND definition_id='{self._escape(definition_id)}' "
            f"AND field_key='{self._escape(field_key)}' "
            "ORDER BY measured_at DESC LIMIT 1"
        )
        if not rows:
            return 0
        try:
            return int((rows[0] or {}).get("measured_at") or 0)
        except Exception:
            return 0

    def fetch_points(
        self,
        *,
        user_id: int,
        source_namespace: str,
        definition_id: str,
        field_key: str,
        start_ts: int,
        end_ts: int,
        limit: int,
    ) -> list[dict[str, Any]]:
        self.ensure_points_table()
        rows = self.query_rows(
            f"SELECT measured_at, value_float FROM {self.points_table} "
            f"WHERE user_id={int(user_id)} "
            f"AND source_namespace='{self._escape(source_namespace)}' "
            f"AND definition_id='{self._escape(definition_id)}' "
            f"AND field_key='{self._escape(field_key)}' "
            f"AND measured_at>={int(start_ts)} AND measured_at<={int(end_ts)} "
            "ORDER BY measured_at DESC "
            f"LIMIT {max(1, min(int(limit), 5000))}"
        )
        output = []
        for row in list(rows or []):
            try:
                measured_at = int((row or {}).get("measured_at") or 0)
                value_float = float((row or {}).get("value_float"))
            except (TypeError, ValueError):
                continue
            if measured_at <= 0:
                continue
            output.append(
                {
                    "measured_at": measured_at,
                    "value_float": value_float,
                }
            )
        output.reverse()
        return output


def get_health_store_backend() -> ManticoreHealthStoreBackend:
    return ManticoreHealthStoreBackend()
