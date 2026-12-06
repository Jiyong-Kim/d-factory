"""로컬 RPA 워커용 주문 큐와 상태·로그 기록.

``claim_next_pending_item``은 Supabase RPC로 PENDING 한 건을 PROCESSING으로
바꾼다. 상태 갱신과 로그는 테이블 API로 기록한다.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from app.models import Order, OrderItem, RpaExecutionLog
from app.store import DocumentStore, MemoryStore, get_store

logger = logging.getLogger(__name__)

STATUS_PENDING = "PENDING"
STATUS_PROCESSING = "PROCESSING"
STATUS_PAID = "PAID"
STATUS_DOWNLOADED = "DOWNLOADED"
STATUS_PARSED = "PARSED"
STATUS_FAILED = "FAILED"
STATUS_COMPLETED = "COMPLETED"
STATUS_PARTIAL_FAILED = "PARTIAL_FAILED"

# 항목이 아직 워커 손을 떠나지 않은 상태. 이 값이 남아 있으면 주문은 마감하지 않는다.
OPEN_ITEM_STATUSES = frozenset({STATUS_PENDING, STATUS_PROCESSING, STATUS_PAID})
# 다운로드·파싱까지 끝난 항목. SPEC의 완료 상태.
COMPLETED_ITEM_STATUSES = frozenset({STATUS_DOWNLOADED, STATUS_PARSED})
TERMINAL_ORDER_STATUSES = frozenset(
    {STATUS_COMPLETED, STATUS_PARTIAL_FAILED, STATUS_FAILED}
)

_RECEIPT_NO_MAX = 100
_PATH_MAX = 500
_ORDER_NO_MAX = 64
_STEP_NAME_MAX = 32
_LEVEL_MAX = 16


def claim_next_pending_item(store: DocumentStore | None = None) -> OrderItem | None:
    """``PENDING`` 항목 1건을 ``PROCESSING``으로 바꾸고 반환한다.

    ``id`` 오름차순으로 가장 앞 항목을 고른다. Postgres 함수가
    ``FOR UPDATE SKIP LOCKED``로 다른 워커가 잠근 행을 건너뛴다.
    연결된 주문이 ``PENDING``이면 ``PROCESSING``으로 바꾼다.
    대기 항목이 없으면 ``None``을 반환한다.
    """
    return _store(store).claim_next_pending_item()


def mark_item_paid(
    item_id: int,
    receipt_no: str | None = None,
    store: DocumentStore | None = None,
) -> OrderItem:
    """결제 직후 체크포인트로 항목을 ``PAID``로 기록한다.

    다운로드 전에 호출한다. 이후 다운로드가 실패해도 이 상태가 남아
    같은 항목을 다시 결제하지 않는다. ``receipt_no``가 비어 있지 않을 때만
    접수번호를 저장하고, ``None``이면 기존 접수번호를 유지한다.
    주문이 아직 ``PENDING``이면 ``PROCESSING``으로 올린다.
    """
    db = _store(store)
    cleaned = _optional_text(receipt_no)
    if cleaned is not None:
        cleaned = _fit(cleaned, _RECEIPT_NO_MAX, "receipt_no")

    item = _require_item(db, item_id)
    fields: dict[str, object] = {
        "status": STATUS_PAID,
        "worker_token": None,
        "claimed_at": None,
        "updated_at": _now(),
    }
    if cleaned is not None:
        fields["receipt_no"] = cleaned
    db.patch_item(item_id, fields)

    order = db.get_order(item.order_id)
    if order is not None and order.status == STATUS_PENDING:
        db.patch_order(
            order.id,
            {"status": STATUS_PROCESSING, "updated_at": _now()},
        )
    return _require_item(db, item_id)


def mark_item_downloaded(
    item_id: int,
    pdf_path: str,
    output_dir: str | None = None,
    store: DocumentStore | None = None,
) -> OrderItem:
    """PDF 저장이 끝난 항목을 ``DOWNLOADED``로 기록하고 주문 집계를 맞춘다.

    ``registry_pdf_path``에 ``pdf_path``를 넣고 ``error_message``는 지운다.
    ``output_dir``이 있으면 상위 주문의 결과 폴더도 함께 기록한다.
    """
    db = _store(store)
    stored_pdf = _fit(pdf_path.strip(), _PATH_MAX, "pdf_path")
    if not stored_pdf:
        raise ValueError("pdf_path가 비어 있습니다.")
    stored_dir: str | None = None
    if output_dir is not None:
        stored_dir = _fit(output_dir.strip(), _PATH_MAX, "output_dir") or None

    item = _require_item(db, item_id)
    now = _now()
    db.patch_item(
        item_id,
        {
            "status": STATUS_DOWNLOADED,
            "registry_pdf_path": stored_pdf,
            "error_message": None,
            "worker_token": None,
            "claimed_at": None,
            "updated_at": now,
        },
    )
    if output_dir is not None:
        db.patch_order(item.order_id, {"output_dir": stored_dir, "updated_at": now})

    sync_order_progress(item.order_id, store=db)
    return _require_item(db, item_id)


def mark_item_failed(
    item_id: int,
    error_message: str,
    store: DocumentStore | None = None,
) -> OrderItem:
    """항목을 ``FAILED``로 기록하고 실패 사유를 남긴 뒤 주문 집계를 맞춘다."""
    db = _store(store)
    message = error_message.strip()
    if not message:
        raise ValueError("error_message가 비어 있습니다.")

    _require_item(db, item_id)
    db.patch_item(
        item_id,
        {
            "status": STATUS_FAILED,
            "error_message": message,
            "worker_token": None,
            "claimed_at": None,
            "updated_at": _now(),
        },
    )
    item = _require_item(db, item_id)
    sync_order_progress(item.order_id, store=db)
    return _require_item(db, item_id)


def sync_order_progress(order_id: int, store: DocumentStore | None = None) -> Order | None:
    """항목 상태를 다시 세어 주문의 집계와 마감 상태를 맞춘다.

    ``completed_count``는 ``DOWNLOADED``, ``PARSED`` 건수다.
    ``failed_count``는 ``FAILED`` 건수다.

    ``PENDING`` / ``PROCESSING`` / ``PAID``가 남아 있으면 주문을 마감하지 않는다.
    그 외 완료도 실패도 아닌 상태(``VALIDATED`` 등)가 있으면 ``PROCESSING``으로 둔다.
    남은 진행 항목이 없고 실패가 0이면 ``COMPLETED``, 전부 실패면 ``FAILED``,
    성공과 실패가 함께 있으면 ``PARTIAL_FAILED``다.
    """
    db = _store(store)
    order = db.get_order(order_id)
    if order is None:
        return None

    items = db.list_order_items(order_id)
    completed = sum(1 for item in items if item.status in COMPLETED_ITEM_STATUSES)
    failed = sum(1 for item in items if item.status == STATUS_FAILED)
    has_open = any(item.status in OPEN_ITEM_STATUSES for item in items)
    has_unresolved = any(_is_unresolved(item.status) for item in items)

    fields: dict[str, object] = {
        "completed_count": completed,
        "failed_count": failed,
        "updated_at": _now(),
    }
    order.completed_count = completed
    order.failed_count = failed

    if items and (has_open or has_unresolved):
        started = any(item.status != STATUS_PENDING for item in items)
        if started and (
            order.status == STATUS_PENDING or order.status in TERMINAL_ORDER_STATUSES
        ):
            order.status = STATUS_PROCESSING
            fields["status"] = STATUS_PROCESSING
        db.patch_order(order.id, fields)
        return order

    if not items:
        db.patch_order(order.id, fields)
        return order

    if failed == 0:
        order.status = STATUS_COMPLETED
    elif completed == 0:
        order.status = STATUS_FAILED
    else:
        order.status = STATUS_PARTIAL_FAILED
    fields["status"] = order.status
    db.patch_order(order.id, fields)
    return order


def log_rpa_event(
    order_no: str,
    step_name: str,
    message: str,
    level: str = "INFO",
    order_item_id: int | None = None,
    screenshot_path: str | None = None,
    store: DocumentStore | None = None,
) -> RpaExecutionLog | None:
    """``rpa_execution_logs``에 단계 로그를 추가한다.

    로그 기록에 실패하면 예외를 삼키고 ``None``을 반환한다.
    """
    try:
        fitted_order_no = _fit(order_no.strip(), _ORDER_NO_MAX, "order_no")
        if not fitted_order_no:
            raise ValueError("order_no가 비어 있습니다.")
        if not message:
            raise ValueError("message가 비어 있습니다.")
        return _store(store).insert_log(
            order_no=fitted_order_no,
            step_name=_clip(step_name.strip(), _STEP_NAME_MAX) or "UNKNOWN",
            level=_clip(level.strip().upper() or "INFO", _LEVEL_MAX) or "INFO",
            message=message,
            order_item_id=order_item_id,
            screenshot_path=_clip(screenshot_path, _PATH_MAX) if screenshot_path else None,
        )
    except Exception:
        logger.exception(
            "RPA 실행 로그 기록에 실패했습니다. order_no=%s step=%s",
            order_no,
            step_name,
        )
        return None


def _store(store: DocumentStore | None) -> DocumentStore:
    if store is None:
        return get_store()
    return store


def _require_item(store: DocumentStore, item_id: int) -> OrderItem:
    item = store.get_item(item_id)
    if item is None:
        raise ValueError(f"order_item을 찾지 못했습니다. item_id={item_id}")
    return item


def _is_unresolved(status: str) -> bool:
    """진행·완료·실패 어디에도 속하지 않는 상태인지 확인한다."""
    return (
        status not in OPEN_ITEM_STATUSES
        and status not in COMPLETED_ITEM_STATUSES
        and status != STATUS_FAILED
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return cleaned


def _fit(value: str, limit: int, field_name: str) -> str:
    if len(value) > limit:
        raise ValueError(f"{field_name} 길이가 {limit}자를 넘습니다.")
    return value


def _clip(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    if len(value) <= limit:
        return value
    return value[:limit]


def _demo() -> None:
    """메모리 저장소에서 클레임, 결제, 다운로드, 로그를 한 번 실행한다.

    실행::

        python -m app.rpa.db_queue
    """
    now = _now()
    db = MemoryStore()
    order = db.add_order(
        Order(
            id=0,
            order_no="DF-DEMO-001",
            doc_types=["REGISTRY"],
            status=STATUS_PENDING,
            total_count=2,
            completed_count=0,
            failed_count=0,
            created_at=now,
            updated_at=now,
        )
    )
    db.add_item(
        OrderItem(
            id=0,
            order_id=order.id,
            order_no=order.order_no,
            seq_no=1,
            raw_address="서울특별시 강남구 테헤란로 1",
            status=STATUS_PENDING,
            created_at=now,
            updated_at=now,
        )
    )
    db.add_item(
        OrderItem(
            id=0,
            order_id=order.id,
            order_no=order.order_no,
            seq_no=2,
            raw_address="서울특별시 강남구 테헤란로 2",
            status=STATUS_PENDING,
            created_at=now,
            updated_at=now,
        )
    )

    claimed = claim_next_pending_item(db)
    if claimed is None:
        raise RuntimeError("PENDING 항목을 가져오지 못했습니다.")
    mark_item_paid(claimed.id, receipt_no="20261204-0001", store=db)
    mark_item_downloaded(
        claimed.id,
        pdf_path="data/output/DF-DEMO-001/001_registry.pdf",
        output_dir="data/output/DF-DEMO-001",
        store=db,
    )
    logged = log_rpa_event(
        claimed.order_no,
        "DOWNLOAD",
        "데모 PDF 저장",
        order_item_id=claimed.id,
        store=db,
    )
    if logged is None:
        raise RuntimeError("RPA 로그를 기록하지 못했습니다.")

    failed = claim_next_pending_item(db)
    if failed is None:
        raise RuntimeError("두 번째 PENDING 항목을 가져오지 못했습니다.")
    mark_item_failed(failed.id, "검색 결과가 없습니다.", store=db)

    order = db.get_order(order.id)
    if order is None:
        raise RuntimeError("데모 주문을 찾지 못했습니다.")
    print(
        "demo ok",
        f"order={order.order_no}",
        f"status={order.status}",
        f"completed={order.completed_count}",
        f"failed={order.failed_count}",
    )


if __name__ == "__main__":
    _demo()
