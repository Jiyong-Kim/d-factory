"""DB 주소를 공공 API로 지번·도로명·건축물대장에 맞춘다.

실행 예::

    python -m app.services.property_lookup
    python -m app.services.property_lookup --order-no DF-20261204-001 --limit 20

``order_items.raw_address``가 지번이면 ``road_address``를, 도로명이면
``jibun_address``를 채운다. 응답에 있는 반대편 주소도 같이 저장한다.
조회가 끝나면 ``normalized_address``를 채워 같은 행을 다시 호출하지 않는다.
등기부등본 PDF는 이 모듈이 발급하지 않는다. 정제된 주소를 이후 RPA 워커가 쓴다.
"""

from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

from app.models import OrderItem, PropertyCache
from app.services.building_ledger import BuildingLedgerError, fetch_building_ledger
from app.services.juso import (
    AddressNotFound,
    AmbiguousAddress,
    JusoError,
    JusoMatch,
    search_address,
    split_pnu,
)
from app.store import DocumentStore, get_store

logger = logging.getLogger("app.services.property_lookup")

STATUS_PENDING = "PENDING"
STATUS_VALIDATED = "VALIDATED"
STATUS_INVALID_ADDR = "INVALID_ADDR"
_SKIP_STATUSES = frozenset({STATUS_INVALID_ADDR, "FAILED"})
_OPENABLE_STATUSES = frozenset({STATUS_PENDING, "PROCESSING", STATUS_VALIDATED})
_ADDRESS_MAX = 500


@dataclass(frozen=True)
class LookupResult:
    """항목 한 건의 처리 결과."""

    item_id: int
    order_no: str
    status: str
    message: str


def sync_addresses(
    store: DocumentStore,
    *,
    juso_key: str,
    data_key: str,
    limit: int = 20,
    order_no: str | None = None,
    client: httpx.Client | None = None,
    juso_api_url: str | None = None,
    building_api_base: str | None = None,
) -> list[LookupResult]:
    """아직 정제되지 않은 주소 항목을 조회해 저장소에 반영한다.

    항목마다 저장한다. 한 건이 실패해도 앞서 저장한 건은 남는다.
    네트워크 오류는 상태를 바꾸지 않아 다음 실행에서 다시 시도한다.
    주소 반영과 캐시 쓰기는 각각 요청이라 한 트랜잭션은 아니다.
    """
    if limit <= 0:
        return []
    owns_client = client is None
    http = client or httpx.Client(timeout=20.0)
    results: list[LookupResult] = []
    try:
        items = store.list_unresolved_items(
            limit=limit,
            order_no=order_no,
            skip_statuses=_SKIP_STATUSES,
        )
        for item in items:
            result = _sync_one(
                store,
                item,
                juso_key=juso_key,
                data_key=data_key,
                client=http,
                juso_api_url=juso_api_url,
                building_api_base=building_api_base,
            )
            results.append(result)
    finally:
        if owns_client:
            http.close()
    return results


def _sync_one(
    store: DocumentStore,
    item: OrderItem,
    *,
    juso_key: str,
    data_key: str,
    client: httpx.Client,
    juso_api_url: str | None,
    building_api_base: str | None,
) -> LookupResult:
    try:
        match, building = _resolve(
            store,
            item.raw_address,
            juso_key=juso_key,
            data_key=data_key,
            client=client,
            juso_api_url=juso_api_url,
            building_api_base=building_api_base,
        )
    except (AddressNotFound, AmbiguousAddress) as exc:
        return _mark_invalid(store, item, str(exc))
    except (JusoError, BuildingLedgerError) as exc:
        return _keep_for_retry(store, item, str(exc))

    # 건축물대장 키가 없을 때만 주소를 먼저 저장하고 다음 실행에서 대장을 다시 조회한다.
    mark_done = not _should_retry_building(building)
    _apply_match(item, match, building, mark_done=mark_done)
    _save_cache(store, item.raw_address, match, building)
    fields: dict[str, Any] = {
        "jibun_address": item.jibun_address,
        "road_address": item.road_address,
        "normalized_address": item.normalized_address,
        "pnu": item.pnu,
        "building_data": item.building_data,
        "error_message": _partial_address_message(match),
    }
    item.error_message = fields["error_message"]
    if mark_done and item.status == STATUS_PENDING:
        item.status = STATUS_VALIDATED
        fields["status"] = item.status
    store.patch_item(item.id, fields)
    logger.info(
        "[%s] 주소 정제 item_id=%s kind=%s pnu=%s",
        item.order_no,
        item.id,
        match.input_kind,
        match.pnu or "-",
    )
    return LookupResult(
        item_id=item.id,
        order_no=item.order_no,
        status=item.status,
        message="주소를 지번·도로명으로 저장했습니다.",
    )


def _resolve(
    store: DocumentStore,
    raw_address: str,
    *,
    juso_key: str,
    data_key: str,
    client: httpx.Client,
    juso_api_url: str | None,
    building_api_base: str | None,
) -> tuple[JusoMatch, dict[str, Any]]:
    cached = store.cache_for_address(raw_address)
    if cached is not None and (cached.road_address or cached.jibun_address):
        match = _match_from_cache(cached)
        stored = dict(cached.building_info or {})
        if stored and not stored.get("skipped"):
            return match, stored
    else:
        kwargs: dict[str, Any] = {}
        if juso_api_url:
            kwargs["api_url"] = juso_api_url
        match = search_address(raw_address, juso_key, client=client, **kwargs)

    building = _building_from_cache(store, match.pnu)
    if building is None:
        building_kwargs: dict[str, Any] = {}
        if building_api_base:
            building_kwargs["api_base"] = building_api_base
        building = fetch_building_ledger(
            service_key=data_key,
            sigungu_cd=match.sigungu_cd or "",
            bjdong_cd=match.bjdong_cd or "",
            plat_gb_cd=match.plat_gb_cd or "0",
            bun=match.bun or "",
            ji=match.ji or "",
            client=client,
            **building_kwargs,
        )
    building = {
        **building,
        "pnu": match.pnu,
        "bd_mgt_sn": match.bd_mgt_sn,
        "input_kind": match.input_kind,
        "address_resolved": True,
    }
    return match, building


def _should_retry_building(building: dict[str, Any]) -> bool:
    if not building.get("skipped"):
        return False
    return "DATA_GO_KR_SERVICE_KEY" in str(building.get("reason") or "")


def _apply_match(
    item: OrderItem,
    match: JusoMatch,
    building: dict[str, Any],
    *,
    mark_done: bool,
) -> None:
    item.jibun_address = _fit(match.jibun_address)
    item.road_address = _fit(match.road_address)
    if mark_done:
        item.normalized_address = _fit(match.normalized_address) or _fit(item.raw_address)
    item.pnu = match.pnu
    item.building_data = building


def _mark_invalid(store: DocumentStore, item: OrderItem, message: str) -> LookupResult:
    fields: dict[str, Any] = {"error_message": message}
    if item.status in _OPENABLE_STATUSES:
        item.status = STATUS_INVALID_ADDR
        fields["status"] = item.status
    item.error_message = message
    store.patch_item(item.id, fields)
    logger.info("[%s] 주소 확인 실패 item_id=%s %s", item.order_no, item.id, message)
    return LookupResult(
        item_id=item.id,
        order_no=item.order_no,
        status=item.status,
        message=message,
    )


def _keep_for_retry(store: DocumentStore, item: OrderItem, message: str) -> LookupResult:
    item.error_message = message
    store.patch_item(item.id, {"error_message": message})
    logger.warning("[%s] 주소 조회 재시도 대상 item_id=%s %s", item.order_no, item.id, message)
    return LookupResult(
        item_id=item.id,
        order_no=item.order_no,
        status=item.status,
        message=message,
    )


def _partial_address_message(match: JusoMatch) -> str | None:
    if match.jibun_address and match.road_address:
        return None
    if not match.jibun_address:
        return "주소 API 응답에 지번주소가 없습니다."
    return "주소 API 응답에 도로명주소가 없습니다."


def _building_from_cache(store: DocumentStore, pnu: str | None) -> dict[str, Any] | None:
    if not pnu:
        return None
    cached = store.latest_building_cache(pnu)
    if cached is None or not cached.building_info or cached.building_info.get("skipped"):
        return None
    return dict(cached.building_info)


def _match_from_cache(cached: PropertyCache) -> JusoMatch:
    info = dict(cached.building_info or {})
    adm_cd, plat_gb_cd, bun, ji = split_pnu(cached.pnu)
    if cached.bjd_code:
        adm_cd = cached.bjd_code
    sigungu_cd = adm_cd[:5] if adm_cd and len(adm_cd) >= 5 else None
    bjdong_cd = adm_cd[5:10] if adm_cd and len(adm_cd) >= 10 else None
    kind = str(info.get("input_kind") or "unknown")
    if kind == "jibun":
        normalized = cached.jibun_address or cached.road_address
    else:
        normalized = cached.road_address or cached.jibun_address
    return JusoMatch(
        road_address=cached.road_address,
        jibun_address=cached.jibun_address,
        normalized_address=normalized,
        input_kind=kind,
        adm_cd=adm_cd,
        pnu=cached.pnu,
        sigungu_cd=sigungu_cd,
        bjdong_cd=bjdong_cd,
        plat_gb_cd=str(info.get("plat_gb_cd") or plat_gb_cd or "0"),
        bun=_text(info.get("bun")) or bun,
        ji=_text(info.get("ji")) or ji,
        bd_mgt_sn=_text(info.get("bd_mgt_sn")),
        building_name=None,
        zip_no=None,
    )


def _save_cache(
    store: DocumentStore,
    raw_address: str,
    match: JusoMatch,
    building: dict[str, Any],
) -> None:
    cached = store.cache_for_address(raw_address)
    if cached is None:
        cached = PropertyCache(raw_address=raw_address)
    cached.pnu = match.pnu
    cached.road_address = _fit(match.road_address)
    cached.jibun_address = _fit(match.jibun_address)
    cached.bjd_code = match.adm_cd
    cached.building_info = building
    cached.updated_at = datetime.now(timezone.utc)
    store.save_cache(cached)


def _fit(value: str | None) -> str | None:
    if value is None:
        return None
    if len(value) <= _ADDRESS_MAX:
        return value
    return value[:_ADDRESS_MAX]


def _text(value: object) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    return cleaned


def main(argv: list[str] | None = None) -> None:
    """CLI 진입점."""
    from app.config import get_settings

    parser = argparse.ArgumentParser(description="DB 주소를 지번·도로명·건축물대장으로 맞춘다")
    parser.add_argument("--limit", type=int, default=20, help="한 번에 조회할 항목 수")
    parser.add_argument("--order-no", default=None, help="이 주문번호만 조회")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = get_settings()
    results = sync_addresses(
        get_store(),
        juso_key=settings.juso_confm_key,
        data_key=settings.data_go_kr_service_key,
        limit=args.limit,
        order_no=args.order_no,
        juso_api_url=settings.juso_api_url,
        building_api_base=settings.building_api_base_url,
    )
    logger.info("주소 조회 종료. 대상 %s건", len(results))


if __name__ == "__main__":
    main()
