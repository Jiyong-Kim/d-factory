"""행정안전부 도로명주소 검색 API.

입력 주소가 지번이든 도로명이든 응답의 ``jibunAddr``와 ``roadAddrPart1``을 함께 쓴다.
승인키는 호출 인자로만 받고, 로그나 예외 메시지에 넣지 않는다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import httpx

JUSO_API_URL = "https://business.juso.go.kr/addrlink/addrLinkApi.do"
_MAX_PAGES = 3
_PAGE_SIZE = 10

# 끝의 동·호만 검색어에서 떼고, 저장할 때 두 주소 뒤에 다시 붙인다.
_DETAIL_RE = re.compile(
    r"(?:[,/\s]+)"
    r"((?:제\s*)?(?:[A-Za-z]?\d+\s*동)"
    r"(?:\s*(?:제\s*)?\d+\s*호)?"
    r"|(?:제\s*)?\d+\s*호)"
    r"\s*$"
)
_ROAD_HINT = re.compile(r"(?:로|길)\s*\d|(?:로|길)\d")
_JIBUN_HINT = re.compile(r"(?:동|리|가)\s*\d+")


class JusoError(Exception):
    """주소 API 호출 또는 결과 해석 실패."""


class AddressNotFound(JusoError):
    """검색 결과가 없다."""


class AmbiguousAddress(JusoError):
    """한 필지로 좁히지 못했다."""


@dataclass(frozen=True)
class JusoMatch:
    """검색으로 고른 주소 한 건."""

    road_address: str | None
    jibun_address: str | None
    normalized_address: str | None
    input_kind: str
    adm_cd: str | None
    pnu: str | None
    sigungu_cd: str | None
    bjdong_cd: str | None
    plat_gb_cd: str | None
    bun: str | None
    ji: str | None
    bd_mgt_sn: str | None
    building_name: str | None
    zip_no: str | None


def split_detail(raw_address: str) -> tuple[str, str]:
    """건물 동·호를 검색 키워드와 상세로 나눈다.

    ``역삼동 737``처럼 법정동·번지는 그대로 둔다.
    ``테헤란로 152 101동 1502호``는 키워드 ``테헤란로 152``와 상세 ``101동 1502호``가 된다.
    """
    text = " ".join(raw_address.split())
    match = _DETAIL_RE.search(text)
    if match is None:
        return text, ""
    base = text[: match.start()].strip(" ,/")
    detail = " ".join(match.group(1).split())
    if not base:
        return text, ""
    return base, detail


def detect_input_kind(raw_address: str) -> str:
    """입력 문자열이 도로명에 가까운지 지번에 가까운지 가른다."""
    if _ROAD_HINT.search(raw_address):
        return "road"
    if _JIBUN_HINT.search(raw_address):
        return "jibun"
    return "unknown"


def split_pnu(pnu: str | None) -> tuple[str | None, str | None, str | None, str | None]:
    """PNU 19자리를 법정동, 대지구분, 본번, 부번으로 되돌린다."""
    digits = re.sub(r"\D", "", pnu or "")
    if len(digits) != 19:
        return None, None, None, None
    return digits[:10], digits[10], digits[11:15], digits[15:19]


def build_pnu(adm_cd: str, mt_yn: str, bun: str, ji: str) -> str | None:
    """법정동 10자리 + 대지구분 1자리 + 본번 4자리 + 부번 4자리."""
    adm = re.sub(r"\D", "", adm_cd or "")
    if len(adm) != 10:
        return None
    land = "1" if str(mt_yn).strip() == "1" else "0"
    main_digits = re.sub(r"\D", "", bun or "")
    sub_digits = re.sub(r"\D", "", ji or "") or "0"
    if not main_digits or len(main_digits) > 4 or len(sub_digits) > 4:
        return None
    return f"{adm}{land}{main_digits.zfill(4)}{sub_digits.zfill(4)}"


def search_address(
    keyword: str,
    confm_key: str,
    *,
    client: httpx.Client,
    api_url: str = JUSO_API_URL,
) -> JusoMatch:
    """주소 한 건을 지번·도로명·PNU로 맞춘다.

    결과가 없거나 필지가 여러 개면 예외를 낸다. 승인키가 비어 있어도 예외를 낸다.
    """
    key = confm_key.strip()
    if not key:
        raise JusoError("JUSO_CONFM_KEY가 비어 있습니다.")
    base, detail = split_detail(keyword)
    query = base or keyword.strip()
    if not query:
        raise AddressNotFound("주소가 비어 있습니다.")

    rows = _fetch_pages(query, key, client=client, api_url=api_url)
    if not rows and query != " ".join(keyword.split()):
        rows = _fetch_pages(" ".join(keyword.split()), key, client=client, api_url=api_url)
    if not rows:
        raise AddressNotFound(f"주소 검색 결과가 없습니다: {query}")

    chosen = _choose(query, rows)
    return _to_match(chosen, detail, keyword)


def _fetch_pages(
    keyword: str,
    confm_key: str,
    *,
    client: httpx.Client,
    api_url: str,
) -> list[dict[str, str]]:
    collected: list[dict[str, str]] = []
    for page in range(1, _MAX_PAGES + 1):
        payload = _request_page(
            keyword,
            confm_key,
            page=page,
            client=client,
            api_url=api_url,
        )
        common = payload.get("common") or {}
        error_code = str(common.get("errorCode", ""))
        if error_code != "0":
            message = str(common.get("errorMessage") or "주소 API 오류")
            raise JusoError(f"주소 API 오류 ({error_code}): {message}")
        rows = _as_rows(payload.get("juso"))
        collected.extend(rows)
        total = _to_int(common.get("totalCount"))
        if total <= len(collected) or not rows:
            break
    return collected


def _request_page(
    keyword: str,
    confm_key: str,
    *,
    page: int,
    client: httpx.Client,
    api_url: str,
) -> dict:
    try:
        response = client.get(
            api_url,
            params={
                "confmKey": confm_key,
                "currentPage": page,
                "countPerPage": _PAGE_SIZE,
                "keyword": keyword,
                "resultType": "json",
            },
        )
    except httpx.HTTPError as exc:
        raise JusoError(f"주소 API 연결에 실패했습니다: {exc.__class__.__name__}") from exc
    _raise_for_status(response)
    try:
        body = response.json()
    except ValueError as exc:
        raise JusoError("주소 API 응답이 JSON이 아닙니다.") from exc
    results = body.get("results") if isinstance(body, dict) else None
    if not isinstance(results, dict):
        raise JusoError("주소 API 응답에 results가 없습니다.")
    return results


def _choose(keyword: str, rows: list[dict[str, str]]) -> dict[str, str]:
    if len(rows) == 1:
        return rows[0]
    compact_keyword = _compact(keyword)
    matched = [
        row
        for row in rows
        if _keyword_hits(compact_keyword, row)
    ]
    pool = matched or rows
    pnus = {_row_pnu(row) for row in pool}
    pnus.discard(None)
    if len(pool) == 1 or len(pnus) == 1:
        return pool[0]
    raise AmbiguousAddress(
        f"주소가 {len(pnus) or len(pool)}건으로 나뉩니다. 동·번지 또는 건물번호까지 넣어 주세요: {keyword}"
    )


def _keyword_hits(compact_keyword: str, row: dict[str, str]) -> bool:
    for field in ("roadAddrPart1", "roadAddr", "jibunAddr"):
        compact_value = _compact(str(row.get(field) or ""))
        if not compact_value:
            continue
        if compact_keyword in compact_value or compact_value in compact_keyword:
            return True
    return False


def _to_match(row: dict[str, str], detail: str, raw_keyword: str) -> JusoMatch:
    road = _text(row.get("roadAddrPart1")) or _text(row.get("roadAddr"))
    jibun = _text(row.get("jibunAddr"))
    road = _with_detail(road, detail)
    jibun = _with_detail(jibun, detail)
    if not road and not jibun:
        raise AddressNotFound("주소 API가 지번주소와 도로명주소를 모두 비워 반환했습니다.")

    adm_cd = _text(row.get("admCd"))
    mt_yn = _text(row.get("mtYn")) or "0"
    bun = _text(row.get("lnbrMnnm"))
    ji = _text(row.get("lnbrSlno")) or "0"
    pnu = build_pnu(adm_cd or "", mt_yn, bun or "", ji)
    kind = detect_input_kind(raw_keyword)
    if kind == "jibun":
        normalized = jibun or road
    else:
        normalized = road or jibun
    sigungu_cd = adm_cd[:5] if adm_cd and len(adm_cd) >= 5 else None
    bjdong_cd = adm_cd[5:10] if adm_cd and len(adm_cd) >= 10 else None
    return JusoMatch(
        road_address=road,
        jibun_address=jibun,
        normalized_address=normalized,
        input_kind=kind,
        adm_cd=adm_cd,
        pnu=pnu,
        sigungu_cd=sigungu_cd,
        bjdong_cd=bjdong_cd,
        plat_gb_cd="1" if mt_yn == "1" else "0",
        bun=re.sub(r"\D", "", bun or "").zfill(4) if bun else None,
        ji=re.sub(r"\D", "", ji or "0").zfill(4),
        bd_mgt_sn=_text(row.get("bdMgtSn")),
        building_name=_text(row.get("bdNm")),
        zip_no=_text(row.get("zipNo")),
    )


def _row_pnu(row: dict[str, str]) -> str | None:
    return build_pnu(
        str(row.get("admCd") or ""),
        str(row.get("mtYn") or "0"),
        str(row.get("lnbrMnnm") or ""),
        str(row.get("lnbrSlno") or "0"),
    )


def _with_detail(address: str | None, detail: str) -> str | None:
    if not address:
        return None
    if not detail:
        return address
    if _compact(detail) in _compact(address):
        return address
    return f"{address} {detail}"


def _as_rows(value: object) -> list[dict[str, str]]:
    if value is None:
        return []
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [row for row in value if isinstance(row, dict)]
    return []


def _text(value: object) -> str | None:
    if value is None:
        return None
    cleaned = " ".join(str(value).split())
    if not cleaned:
        return None
    return cleaned


def _compact(value: str) -> str:
    return re.sub(r"\s+", "", value)


def _to_int(value: object) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


def _raise_for_status(response: httpx.Response) -> None:
    """URL(승인키 포함)을 예외 문자열에 남기지 않는다."""
    if response.status_code < 400:
        return
    snippet = " ".join(response.text[:300].split())
    raise JusoError(f"주소 API HTTP {response.status_code}: {snippet}")
