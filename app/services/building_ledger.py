"""국토교통부 건축HUB 건축물대장 API.

표제부가 없으면 총괄표제부를 한 번 더 조회한다.
serviceKey는 인자로만 받고 로그에 남기지 않는다.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

import httpx

BUILDING_API_BASE = "https://apis.data.go.kr/1613000/BldRgstHubService"
_TITLE_OPERATION = "getBrTitleInfo"
_RECAP_OPERATION = "getBrRecapTitleInfo"
_PAGE_SIZE = 100
_MAX_PAGES = 3

_SUMMARY_FIELDS = (
    ("bld_nm", "bldNm"),
    ("dong_nm", "dongNm"),
    ("main_purps", "mainPurpsCdNm"),
    ("etc_purps", "etcPurps"),
    ("strct", "strctCdNm"),
    ("plat_area", "platArea"),
    ("arch_area", "archArea"),
    ("tot_area", "totArea"),
    ("bc_rat", "bcRat"),
    ("vl_rat", "vlRat"),
    ("grnd_flr_cnt", "grndFlrCnt"),
    ("ugrnd_flr_cnt", "ugrndFlrCnt"),
    ("hhld_cnt", "hhldCnt"),
    ("ho_cnt", "hoCnt"),
    ("use_apr_day", "useAprDay"),
    ("pms_day", "pmsDay"),
    ("plat_plc", "platPlc"),
    ("new_plat_plc", "newPlatPlc"),
    ("regstr_gb", "regstrGbCdNm"),
    ("regstr_kind", "regstrKindCdNm"),
    ("viol_bld_yn", "violBldYn"),
    ("mgm_bldrgst_pk", "mgmBldrgstPk"),
)


class BuildingLedgerError(Exception):
    """건축물대장 API 호출 실패."""


def fetch_building_ledger(
    *,
    service_key: str,
    sigungu_cd: str,
    bjdong_cd: str,
    plat_gb_cd: str,
    bun: str,
    ji: str,
    client: httpx.Client,
    api_base: str = BUILDING_API_BASE,
) -> dict[str, Any]:
    """필지 한 건의 건축물대장 요약을 반환한다.

    대장에 건물이 없으면 ``found``가 False다. 키가 없으면 호출하지 않고
    그 사실을 결과 dict에 적는다.
    """
    key = service_key.strip()
    if not key:
        return {
            "found": False,
            "skipped": True,
            "reason": "DATA_GO_KR_SERVICE_KEY가 비어 있어 건축물대장을 조회하지 않았습니다.",
            "buildings": [],
        }
    if not sigungu_cd or not bjdong_cd or not bun or not ji:
        return {
            "found": False,
            "skipped": True,
            "reason": "PNU를 만들지 못해 건축물대장을 조회하지 않았습니다.",
            "buildings": [],
        }

    title = _collect(
        _TITLE_OPERATION,
        service_key=key,
        sigungu_cd=sigungu_cd,
        bjdong_cd=bjdong_cd,
        plat_gb_cd=plat_gb_cd or "0",
        bun=bun,
        ji=ji,
        client=client,
        api_base=api_base,
    )
    source = _TITLE_OPERATION
    items = title
    if not items:
        items = _collect(
            _RECAP_OPERATION,
            service_key=key,
            sigungu_cd=sigungu_cd,
            bjdong_cd=bjdong_cd,
            plat_gb_cd=plat_gb_cd or "0",
            bun=bun,
            ji=ji,
            client=client,
            api_base=api_base,
        )
        source = _RECAP_OPERATION

    buildings = [_summarize(item) for item in items]
    violation_known = any(row.get("viol_bld_yn") not in (None, "") for row in buildings)
    return {
        "found": bool(buildings),
        "source": source if buildings else _TITLE_OPERATION,
        "sigungu_cd": sigungu_cd,
        "bjdong_cd": bjdong_cd,
        "plat_gb_cd": plat_gb_cd or "0",
        "bun": bun,
        "ji": ji,
        "count": len(buildings),
        "violation_known": violation_known,
        "buildings": buildings,
    }


def _collect(
    operation: str,
    *,
    service_key: str,
    sigungu_cd: str,
    bjdong_cd: str,
    plat_gb_cd: str,
    bun: str,
    ji: str,
    client: httpx.Client,
    api_base: str,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    for page in range(1, _MAX_PAGES + 1):
        body = _request(
            operation,
            service_key=service_key,
            sigungu_cd=sigungu_cd,
            bjdong_cd=bjdong_cd,
            plat_gb_cd=plat_gb_cd,
            bun=bun,
            ji=ji,
            page=page,
            client=client,
            api_base=api_base,
        )
        items, total = _items_of(body)
        collected.extend(items)
        if total <= len(collected) or not items:
            break
    return collected


def _request(
    operation: str,
    *,
    service_key: str,
    sigungu_cd: str,
    bjdong_cd: str,
    plat_gb_cd: str,
    bun: str,
    ji: str,
    page: int,
    client: httpx.Client,
    api_base: str,
) -> dict[str, Any]:
    query = urlencode(
        {
            "sigunguCd": sigungu_cd,
            "bjdongCd": bjdong_cd,
            "platGbCd": plat_gb_cd,
            "bun": bun,
            "ji": ji,
            "numOfRows": _PAGE_SIZE,
            "pageNo": page,
            "_type": "json",
        }
    )
    # 이미 인코딩된 키(% 포함)는 한 번 더 인코딩하지 않는다.
    if "%" in service_key:
        key_query = f"serviceKey={service_key}"
    else:
        key_query = urlencode({"serviceKey": service_key})
    url = f"{api_base.rstrip('/')}/{operation}?{query}&{key_query}"
    try:
        response = client.get(url)
    except httpx.HTTPError as exc:
        raise BuildingLedgerError(
            f"건축물대장 API 연결에 실패했습니다: {exc.__class__.__name__}"
        ) from exc
    if response.status_code >= 400:
        snippet = " ".join(response.text[:300].split())
        raise BuildingLedgerError(f"건축물대장 API HTTP {response.status_code}: {snippet}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise BuildingLedgerError("건축물대장 API 응답이 JSON이 아닙니다.") from exc
    if not isinstance(payload, dict):
        raise BuildingLedgerError("건축물대장 API 응답 형식이 올바르지 않습니다.")
    header = payload.get("cmmMsgHeader")
    if isinstance(header, dict):
        reason = header.get("returnAuthMsg") or header.get("errMsg") or "인증 오류"
        raise BuildingLedgerError(f"건축물대장 API 인증 오류: {reason}")
    response_body = payload.get("response")
    if not isinstance(response_body, dict):
        raise BuildingLedgerError("건축물대장 API 응답에 response가 없습니다.")
    result_header = response_body.get("header") or {}
    code = str(result_header.get("resultCode", ""))
    if code not in {"00", "03"}:
        message = result_header.get("resultMsg") or "건축물대장 API 오류"
        raise BuildingLedgerError(f"건축물대장 API 오류 ({code}): {message}")
    body = response_body.get("body")
    if not isinstance(body, dict):
        return {"items": "", "totalCount": 0}
    return body


def _items_of(body: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    total = _to_int(body.get("totalCount"))
    raw_items = body.get("items")
    if not raw_items or raw_items == "":
        return [], total
    item = raw_items.get("item") if isinstance(raw_items, dict) else None
    if isinstance(item, dict):
        return [item], total
    if isinstance(item, list):
        return [row for row in item if isinstance(row, dict)], total
    return [], total


def _summarize(item: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for target, source in _SUMMARY_FIELDS:
        value = item.get(source)
        if value is None:
            continue
        text = " ".join(str(value).split())
        if text == "":
            continue
        summary[target] = text
    return summary


def _to_int(value: object) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0
