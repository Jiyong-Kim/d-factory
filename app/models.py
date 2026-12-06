"""doc/schema.sql 테이블에 대응하는 행 객체.

주문은 order_no, 대상은 raw_address 기준으로 다룬다.
요금·정산·결제수단 과금 컬럼은 포함하지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

DEFAULT_DOC_TYPES: list[str] = ["REGISTRY", "BUILDING_LEDGER"]


def _dt(value: object) -> datetime | None:
    """Supabase가 돌려준 시각 문자열을 datetime으로 읽는다."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text


def _as_dict(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    return None


@dataclass
class Order:
    """주문 마스터. 한 주문의 문서 종류와 처리 집계를 담는다."""

    id: int
    order_no: str
    doc_types: list[str]
    status: str
    total_count: int
    completed_count: int
    failed_count: int
    output_dir: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> Order:
        """응답 한 행을 주문 객체로 만든다."""
        doc_types = row.get("doc_types") or list(DEFAULT_DOC_TYPES)
        if not isinstance(doc_types, list):
            doc_types = list(DEFAULT_DOC_TYPES)
        return cls(
            id=int(row["id"]),
            order_no=str(row["order_no"]),
            doc_types=[str(item) for item in doc_types],
            status=str(row.get("status") or "PENDING"),
            total_count=int(row.get("total_count") or 0),
            completed_count=int(row.get("completed_count") or 0),
            failed_count=int(row.get("failed_count") or 0),
            output_dir=_text(row.get("output_dir")),
            created_at=_dt(row.get("created_at")),
            updated_at=_dt(row.get("updated_at")),
        )


@dataclass
class OrderItem:
    """주문별 대상 주소와 문서 처리 결과.

    주소는 세 칸이다. ``raw_address``는 사용자가 입력한 주소,
    ``jibun_address``는 지번주소(구 주소), ``road_address``는 도로명주소다.
    ``worker_token``은 워커가 선점한 동안만 채워진다.
    """

    id: int
    order_id: int
    order_no: str
    raw_address: str
    seq_no: int = 1
    jibun_address: str | None = None
    road_address: str | None = None
    normalized_address: str | None = None
    pnu: str | None = None
    unique_pin: str | None = None
    status: str = "PENDING"
    receipt_no: str | None = None
    registry_pdf_path: str | None = None
    building_data: dict[str, Any] | None = None
    parsed_data: dict[str, Any] | None = None
    error_message: str | None = None
    worker_token: str | None = None
    claimed_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> OrderItem:
        """응답 한 행을 항목 객체로 만든다."""
        return cls(
            id=int(row["id"]),
            order_id=int(row["order_id"]),
            order_no=str(row["order_no"]),
            seq_no=int(row.get("seq_no") or 1),
            raw_address=str(row.get("raw_address") or ""),
            jibun_address=_text(row.get("jibun_address")),
            road_address=_text(row.get("road_address")),
            normalized_address=_text(row.get("normalized_address")),
            pnu=_text(row.get("pnu")),
            unique_pin=_text(row.get("unique_pin")),
            status=str(row.get("status") or "PENDING"),
            receipt_no=_text(row.get("receipt_no")),
            registry_pdf_path=_text(row.get("registry_pdf_path")),
            building_data=_as_dict(row.get("building_data")),
            parsed_data=_as_dict(row.get("parsed_data")),
            error_message=_text(row.get("error_message")),
            worker_token=_text(row.get("worker_token")),
            claimed_at=_dt(row.get("claimed_at")),
            created_at=_dt(row.get("created_at")),
            updated_at=_dt(row.get("updated_at")),
        )


@dataclass
class PropertyCache:
    """공공데이터·주소 조회 결과 캐시."""

    raw_address: str
    id: int | None = None
    pnu: str | None = None
    road_address: str | None = None
    jibun_address: str | None = None
    bjd_code: str | None = None
    building_info: dict[str, Any] | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> PropertyCache:
        """응답 한 행을 캐시 객체로 만든다."""
        return cls(
            id=int(row["id"]) if row.get("id") is not None else None,
            pnu=_text(row.get("pnu")),
            raw_address=str(row.get("raw_address") or ""),
            road_address=_text(row.get("road_address")),
            jibun_address=_text(row.get("jibun_address")),
            bjd_code=_text(row.get("bjd_code")),
            building_info=_as_dict(row.get("building_info")),
            updated_at=_dt(row.get("updated_at")),
        )


@dataclass
class RpaExecutionLog:
    """로컬 RPA 단계별 실행·오류 로그."""

    order_no: str
    step_name: str
    message: str
    id: int | None = None
    order_item_id: int | None = None
    level: str = "INFO"
    screenshot_path: str | None = None
    created_at: datetime | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> RpaExecutionLog:
        """응답 한 행을 로그 객체로 만든다."""
        return cls(
            id=int(row["id"]) if row.get("id") is not None else None,
            order_item_id=int(row["order_item_id"]) if row.get("order_item_id") is not None else None,
            order_no=str(row.get("order_no") or ""),
            step_name=str(row.get("step_name") or ""),
            level=str(row.get("level") or "INFO"),
            message=str(row.get("message") or ""),
            screenshot_path=_text(row.get("screenshot_path")),
            created_at=_dt(row.get("created_at")) or _now(),
        )
