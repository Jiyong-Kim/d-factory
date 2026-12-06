"""주문·캐시·로그 저장소.

운영 경로는 Supabase 테이블 API와 선점용 RPC를 호출한다.
테스트와 ``python -m app.rpa.db_queue`` 데모는 메모리 저장소를 쓴다.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from supabase import Client

from app.database import get_supabase
from app.models import Order, OrderItem, PropertyCache, RpaExecutionLog, _dt

CLAIM_STALE = timedelta(minutes=30)
_WORK_STATUSES = ("PAID", "PROCESSING", "VALIDATED", "PENDING")
_WORK_RANK = {"PAID": 0, "PROCESSING": 1, "VALIDATED": 2}


class StoreError(Exception):
    """저장소 호출 실패. 메시지에 비밀 값을 넣지 않는다."""


class DocumentStore(Protocol):
    """주소 조회와 큐가 공통으로 쓰는 저장 동작."""

    def list_unresolved_items(
        self,
        *,
        limit: int,
        order_no: str | None,
        skip_statuses: frozenset[str],
    ) -> list[OrderItem]:
        """정규화 주소가 없고 건너뛸 상태가 아닌 항목을 id 순으로 반환한다."""

    def patch_item(self, item_id: int, fields: dict[str, Any]) -> OrderItem:
        """항목 컬럼만 부분 갱신한다."""

    def cache_for_address(self, raw_address: str) -> PropertyCache | None:
        """같은 입력 주소의 가장 최근 캐시를 반환한다."""

    def latest_building_cache(self, pnu: str) -> PropertyCache | None:
        """건축물 정보가 있는 가장 최근 캐시를 반환한다."""

    def save_cache(self, cache: PropertyCache) -> PropertyCache:
        """캐시를 넣거나 같은 id를 갱신한다."""

    def get_item(self, item_id: int) -> OrderItem | None:
        """항목 한 건을 반환한다."""

    def get_order(self, order_id: int) -> Order | None:
        """주문 한 건을 반환한다."""

    def patch_order(self, order_id: int, fields: dict[str, Any]) -> Order:
        """주문 컬럼만 부분 갱신한다."""

    def list_order_items(self, order_id: int) -> list[OrderItem]:
        """주문에 속한 항목을 반환한다."""

    def insert_log(
        self,
        *,
        order_no: str,
        step_name: str,
        message: str,
        level: str = "INFO",
        order_item_id: int | None = None,
        screenshot_path: str | None = None,
    ) -> RpaExecutionLog:
        """실행 로그를 추가한다."""

    def claim_next_pending_item(self) -> OrderItem | None:
        """PENDING 한 건을 PROCESSING으로 선점한다."""

    def claim_work_items(
        self,
        *,
        limit: int,
        order_no: str | None,
        token: str,
        output_root: str,
    ) -> list[OrderItem]:
        """등기 발급 대상 항목을 선점한다."""

    def apply_item_status(
        self,
        item_id: int,
        token: str,
        *,
        status: str | None,
        receipt_no: str | None,
        pdf_path: str | None,
        error_message: str | None,
        clear_error: bool,
        keep_paid_on_failure: bool,
    ) -> tuple[OrderItem, str]:
        """토큰이 일치할 때만 항목 상태와 주문 집계를 바꾼다."""


def get_store() -> SupabaseStore:
    """설정에 있는 Supabase 클라이언트로 저장소를 만든다."""
    return SupabaseStore(get_supabase())


def _rows(data: object) -> list[dict[str, Any]]:
    if data is None:
        return []
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    return []


def _jsonable(fields: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for key, value in fields.items():
        if isinstance(value, datetime):
            payload[key] = value.isoformat()
        else:
            payload[key] = value
    return payload


def _safe_store_error(exc: Exception) -> StoreError:
    """응답 원문에 키가 섞여 있어도 짧은 문구만 올린다."""
    text = str(exc)
    if "worker token mismatch" in text:
        return StoreError("다른 워커가 이 항목을 선점했습니다.")
    if "order_item not found" in text:
        return StoreError("주문 항목을 찾지 못했습니다.")
    return StoreError("저장소 요청에 실패했습니다.")


def _token_expired(item: OrderItem, now: datetime) -> bool:
    if not item.worker_token or item.claimed_at is None:
        return True
    claimed = item.claimed_at
    if claimed.tzinfo is None:
        claimed = claimed.replace(tzinfo=timezone.utc)
    return claimed < now - CLAIM_STALE


def _clip_dir(output_root: str, order_no: str) -> str:
    directory = output_root.strip().rstrip("/") + "/" + order_no
    if len(directory) <= 500:
        return directory
    return directory[-500:]


class SupabaseStore:
    """service role 클라이언트로 테이블과 RPC를 호출한다."""

    def __init__(self, client: Client) -> None:
        self._client = client

    def list_unresolved_items(
        self,
        *,
        limit: int,
        order_no: str | None,
        skip_statuses: frozenset[str],
    ) -> list[OrderItem]:
        query = (
            self._client.table("order_items")
            .select("*")
            .is_("normalized_address", "null")
            .order("id")
            .limit(limit)
        )
        if skip_statuses:
            query = query.not_.in_("status", list(skip_statuses))
        if order_no:
            query = query.eq("order_no", order_no)
        try:
            response = query.execute()
        except Exception as exc:
            raise _safe_store_error(exc) from None
        return [OrderItem.from_row(row) for row in _rows(response.data)]

    def patch_item(self, item_id: int, fields: dict[str, Any]) -> OrderItem:
        return self._patch("order_items", item_id, fields, OrderItem.from_row)

    def cache_for_address(self, raw_address: str) -> PropertyCache | None:
        try:
            response = (
                self._client.table("property_cache")
                .select("*")
                .eq("raw_address", raw_address)
                .order("id", desc=True)
                .limit(1)
                .execute()
            )
        except Exception as exc:
            raise _safe_store_error(exc) from None
        rows = _rows(response.data)
        if not rows:
            return None
        return PropertyCache.from_row(rows[0])

    def latest_building_cache(self, pnu: str) -> PropertyCache | None:
        try:
            response = (
                self._client.table("property_cache")
                .select("*")
                .eq("pnu", pnu)
                .not_.is_("building_info", "null")
                .order("id", desc=True)
                .limit(1)
                .execute()
            )
        except Exception as exc:
            raise _safe_store_error(exc) from None
        rows = _rows(response.data)
        if not rows:
            return None
        return PropertyCache.from_row(rows[0])

    def save_cache(self, cache: PropertyCache) -> PropertyCache:
        payload = _jsonable(
            {
                "pnu": cache.pnu,
                "raw_address": cache.raw_address,
                "road_address": cache.road_address,
                "jibun_address": cache.jibun_address,
                "bjd_code": cache.bjd_code,
                "building_info": cache.building_info,
            }
        )
        try:
            if cache.id is None:
                response = self._client.table("property_cache").insert(payload).execute()
            else:
                response = (
                    self._client.table("property_cache")
                    .update(payload)
                    .eq("id", cache.id)
                    .execute()
                )
        except Exception as exc:
            raise _safe_store_error(exc) from None
        rows = _rows(response.data)
        if not rows:
            raise StoreError("캐시 저장 결과가 비어 있습니다.")
        saved = PropertyCache.from_row(rows[0])
        cache.id = saved.id
        return saved

    def get_item(self, item_id: int) -> OrderItem | None:
        return self._get_one("order_items", item_id, OrderItem.from_row)

    def get_order(self, order_id: int) -> Order | None:
        return self._get_one("orders", order_id, Order.from_row)

    def patch_order(self, order_id: int, fields: dict[str, Any]) -> Order:
        return self._patch("orders", order_id, fields, Order.from_row)

    def list_order_items(self, order_id: int) -> list[OrderItem]:
        try:
            response = (
                self._client.table("order_items")
                .select("*")
                .eq("order_id", order_id)
                .order("id")
                .execute()
            )
        except Exception as exc:
            raise _safe_store_error(exc) from None
        return [OrderItem.from_row(row) for row in _rows(response.data)]

    def insert_log(
        self,
        *,
        order_no: str,
        step_name: str,
        message: str,
        level: str = "INFO",
        order_item_id: int | None = None,
        screenshot_path: str | None = None,
    ) -> RpaExecutionLog:
        payload = {
            "order_item_id": order_item_id,
            "order_no": order_no,
            "step_name": step_name,
            "level": level,
            "message": message,
            "screenshot_path": screenshot_path,
        }
        try:
            response = self._client.table("rpa_execution_logs").insert(payload).execute()
        except Exception as exc:
            raise _safe_store_error(exc) from None
        rows = _rows(response.data)
        if not rows:
            raise StoreError("로그 저장 결과가 비어 있습니다.")
        return RpaExecutionLog.from_row(rows[0])

    def claim_next_pending_item(self) -> OrderItem | None:
        try:
            response = self._client.rpc("claim_next_pending_item", {}).execute()
        except Exception as exc:
            raise _safe_store_error(exc) from None
        rows = _rows(response.data)
        if not rows:
            return None
        return OrderItem.from_row(rows[0])

    def claim_work_items(
        self,
        *,
        limit: int,
        order_no: str | None,
        token: str,
        output_root: str,
    ) -> list[OrderItem]:
        if limit <= 0:
            return []
        try:
            response = self._client.rpc(
                "claim_work_items",
                {
                    "p_limit": limit,
                    "p_order_no": order_no,
                    "p_token": token,
                    "p_output_root": output_root,
                },
            ).execute()
        except Exception as exc:
            raise _safe_store_error(exc) from None
        return [OrderItem.from_row(row) for row in _rows(response.data)]

    def apply_item_status(
        self,
        item_id: int,
        token: str,
        *,
        status: str | None,
        receipt_no: str | None,
        pdf_path: str | None,
        error_message: str | None,
        clear_error: bool,
        keep_paid_on_failure: bool,
    ) -> tuple[OrderItem, str]:
        try:
            response = self._client.rpc(
                "apply_item_status",
                {
                    "p_item_id": item_id,
                    "p_token": token,
                    "p_status": status,
                    "p_receipt_no": receipt_no,
                    "p_pdf_path": pdf_path,
                    "p_error_message": error_message,
                    "p_clear_error": clear_error,
                    "p_keep_paid_on_failure": keep_paid_on_failure,
                },
            ).execute()
        except Exception as exc:
            raise _safe_store_error(exc) from None
        return _parse_status_result(response.data)

    def _get_one(self, table: str, row_id: int, build: Any) -> Any:
        try:
            response = (
                self._client.table(table).select("*").eq("id", row_id).limit(1).execute()
            )
        except Exception as exc:
            raise _safe_store_error(exc) from None
        rows = _rows(response.data)
        if not rows:
            return None
        return build(rows[0])

    def _patch(self, table: str, row_id: int, fields: dict[str, Any], build: Any) -> Any:
        if not fields:
            current = self._get_one(table, row_id, build)
            if current is None:
                raise StoreError("갱신할 행을 찾지 못했습니다.")
            return current
        try:
            response = (
                self._client.table(table)
                .update(_jsonable(fields))
                .eq("id", row_id)
                .execute()
            )
        except Exception as exc:
            raise _safe_store_error(exc) from None
        rows = _rows(response.data)
        if not rows:
            raise StoreError("갱신할 행을 찾지 못했습니다.")
        return build(rows[0])


class MemoryStore:
    """프로세스 메모리에 같은 조회·갱신 규칙을 적용한다."""

    def __init__(self) -> None:
        self.orders: dict[int, Order] = {}
        self.items: dict[int, OrderItem] = {}
        self.caches: dict[int, PropertyCache] = {}
        self.logs: list[RpaExecutionLog] = []
        self._seq = 1

    def add_order(self, order: Order) -> Order:
        """테스트·데모용으로 주문을 넣는다."""
        if order.id <= 0:
            order.id = self._next_id()
        self.orders[order.id] = order
        return order

    def add_item(self, item: OrderItem) -> OrderItem:
        """테스트·데모용으로 항목을 넣는다."""
        if item.id <= 0:
            item.id = self._next_id()
        self.items[item.id] = item
        return item

    def list_unresolved_items(
        self,
        *,
        limit: int,
        order_no: str | None,
        skip_statuses: frozenset[str],
    ) -> list[OrderItem]:
        rows = [
            item
            for item in self.items.values()
            if item.normalized_address is None and item.status not in skip_statuses
        ]
        if order_no:
            rows = [item for item in rows if item.order_no == order_no]
        rows.sort(key=lambda item: item.id)
        return rows[:limit]

    def patch_item(self, item_id: int, fields: dict[str, Any]) -> OrderItem:
        item = self.items.get(item_id)
        if item is None:
            raise StoreError("갱신할 행을 찾지 못했습니다.")
        _assign(item, fields)
        return item

    def cache_for_address(self, raw_address: str) -> PropertyCache | None:
        rows = [cache for cache in self.caches.values() if cache.raw_address == raw_address]
        if not rows:
            return None
        return max(rows, key=lambda cache: cache.id or 0)

    def latest_building_cache(self, pnu: str) -> PropertyCache | None:
        rows = [
            cache
            for cache in self.caches.values()
            if cache.pnu == pnu and cache.building_info is not None
        ]
        if not rows:
            return None
        return max(rows, key=lambda cache: cache.id or 0)

    def save_cache(self, cache: PropertyCache) -> PropertyCache:
        if cache.id is None:
            cache.id = self._next_id()
        self.caches[cache.id] = cache
        cache.updated_at = datetime.now(timezone.utc)
        return cache

    def get_item(self, item_id: int) -> OrderItem | None:
        return self.items.get(item_id)

    def get_order(self, order_id: int) -> Order | None:
        return self.orders.get(order_id)

    def patch_order(self, order_id: int, fields: dict[str, Any]) -> Order:
        order = self.orders.get(order_id)
        if order is None:
            raise StoreError("갱신할 행을 찾지 못했습니다.")
        _assign(order, fields)
        return order

    def list_order_items(self, order_id: int) -> list[OrderItem]:
        rows = [item for item in self.items.values() if item.order_id == order_id]
        rows.sort(key=lambda item: item.id)
        return rows

    def insert_log(
        self,
        *,
        order_no: str,
        step_name: str,
        message: str,
        level: str = "INFO",
        order_item_id: int | None = None,
        screenshot_path: str | None = None,
    ) -> RpaExecutionLog:
        entry = RpaExecutionLog(
            id=self._next_id(),
            order_item_id=order_item_id,
            order_no=order_no,
            step_name=step_name,
            level=level,
            message=message,
            screenshot_path=screenshot_path,
            created_at=datetime.now(timezone.utc),
        )
        self.logs.append(entry)
        return entry

    def claim_next_pending_item(self) -> OrderItem | None:
        now = datetime.now(timezone.utc)
        pending = [
            item
            for item in self.items.values()
            if item.status == "PENDING" and _token_expired(item, now)
        ]
        if not pending:
            return None
        item = min(pending, key=lambda row: row.id)
        item.status = "PROCESSING"
        item.worker_token = uuid.uuid4().hex
        item.claimed_at = now
        item.updated_at = now
        order = self.orders.get(item.order_id)
        if order is not None and order.status == "PENDING":
            order.status = "PROCESSING"
            order.updated_at = now
        return item

    def claim_work_items(
        self,
        *,
        limit: int,
        order_no: str | None,
        token: str,
        output_root: str,
    ) -> list[OrderItem]:
        if limit <= 0 or not token.strip():
            return []
        now = datetime.now(timezone.utc)
        chosen: list[OrderItem] = []
        for item in self.items.values():
            if item.status not in _WORK_STATUSES:
                continue
            if order_no and item.order_no != order_no:
                continue
            order = self.orders.get(item.order_id)
            if order is None or "REGISTRY" not in order.doc_types:
                continue
            if not _token_expired(item, now):
                continue
            chosen.append(item)
        chosen.sort(key=lambda item: (_WORK_RANK.get(item.status, 3), item.id))
        claimed: list[OrderItem] = []
        for item in chosen[:limit]:
            if item.status in ("PENDING", "VALIDATED"):
                item.status = "PROCESSING"
                item.error_message = None
            item.worker_token = token
            item.claimed_at = now
            item.updated_at = now
            order = self.orders.get(item.order_id)
            if order is not None:
                if output_root.strip():
                    order.output_dir = _clip_dir(output_root, item.order_no)
                if order.status == "PENDING":
                    order.status = "PROCESSING"
                order.updated_at = now
            claimed.append(item)
        return claimed

    def apply_item_status(
        self,
        item_id: int,
        token: str,
        *,
        status: str | None,
        receipt_no: str | None,
        pdf_path: str | None,
        error_message: str | None,
        clear_error: bool,
        keep_paid_on_failure: bool,
    ) -> tuple[OrderItem, str]:
        item = self.items.get(item_id)
        if item is None:
            raise StoreError("주문 항목을 찾지 못했습니다.")
        if item.worker_token != token:
            raise StoreError("다른 워커가 이 항목을 선점했습니다.")
        previous = item.status
        if keep_paid_on_failure and item.status == "PAID":
            item.error_message = error_message
        else:
            if status and status.strip():
                item.status = status
            if receipt_no and receipt_no.strip() and not (item.receipt_no or "").strip():
                item.receipt_no = receipt_no.strip()[:100]
            if pdf_path and pdf_path.strip():
                item.registry_pdf_path = pdf_path.strip()[:500]
            if clear_error:
                item.error_message = None
            elif error_message is not None:
                item.error_message = error_message
        item.updated_at = datetime.now(timezone.utc)
        _rollup_worker_order(self, item.order_id)
        return item, previous

    def _next_id(self) -> int:
        value = self._seq
        self._seq += 1
        return value


def _assign(row: Any, fields: dict[str, Any]) -> None:
    for key, value in fields.items():
        if key.endswith("_at") and isinstance(value, str):
            value = _dt(value)
        setattr(row, key, value)


def _rollup_worker_order(store: MemoryStore, order_id: int) -> None:
    """``apply_item_status`` SQL과 같은 주문 집계를 메모리에 적용한다."""
    order = store.orders.get(order_id)
    if order is None:
        return
    items = store.list_order_items(order_id)
    done = sum(item.status in {"DOWNLOADED", "PARSED"} for item in items)
    failed = sum(item.status in {"FAILED", "INVALID_ADDR"} for item in items)
    open_count = sum(
        item.status in {"PENDING", "PROCESSING", "VALIDATED", "PAID"} for item in items
    )
    if open_count > 0:
        order.status = "PROCESSING"
    elif failed == 0 and done > 0:
        order.status = "COMPLETED"
    elif done == 0:
        order.status = "FAILED"
    else:
        order.status = "PARTIAL_FAILED"
    order.completed_count = done
    order.failed_count = failed
    if order.total_count <= 0:
        order.total_count = len(items)
    order.updated_at = datetime.now(timezone.utc)


def _parse_status_result(data: object) -> tuple[OrderItem, str]:
    payload = data
    if isinstance(payload, str):
        import json

        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            raise StoreError("상태 변경 결과를 읽지 못했습니다.") from None
    if isinstance(payload, list):
        if not payload:
            raise StoreError("상태 변경 결과가 비어 있습니다.")
        payload = payload[0]
    if not isinstance(payload, dict):
        raise StoreError("상태 변경 결과를 읽지 못했습니다.")
    item_row = payload.get("item")
    if not isinstance(item_row, dict):
        raise StoreError("상태 변경 결과를 읽지 못했습니다.")
    previous = str(payload.get("previous_status") or "")
    return OrderItem.from_row(item_row), previous
