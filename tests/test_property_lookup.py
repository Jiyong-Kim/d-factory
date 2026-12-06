"""주소 변환과 건축물대장 조회를 HTTP 목으로 검증한다."""

from __future__ import annotations

import unittest
from dataclasses import fields
from datetime import datetime, timezone

import httpx

from app.models import Order, OrderItem
from app.services.building_ledger import fetch_building_ledger
from app.services.juso import (
    AddressNotFound,
    AmbiguousAddress,
    build_pnu,
    detect_input_kind,
    search_address,
    split_detail,
)
from app.services.property_lookup import sync_addresses
from app.store import MemoryStore

JIBUN_INPUT = "서울특별시 마포구 상암동 1595"
ROAD_INPUT = "서울특별시 강남구 테헤란로 152 101동 1502호"

JUSO_ROW = {
    "roadAddr": "서울특별시 마포구 성암로 301 (상암동)",
    "roadAddrPart1": "서울특별시 마포구 성암로 301",
    "roadAddrPart2": "(상암동)",
    "jibunAddr": "서울특별시 마포구 상암동 1595",
    "zipNo": "03923",
    "admCd": "1144012700",
    "bdMgtSn": "1144012700115950000000001",
    "bdNm": "한국지역정보개발원",
    "mtYn": "0",
    "lnbrMnnm": "1595",
    "lnbrSlno": "0",
}


def _juso_body(rows: list[dict[str, str]], total: int | None = None) -> dict:
    return {
        "results": {
            "common": {
                "errorCode": "0",
                "errorMessage": "정상",
                "totalCount": str(total if total is not None else len(rows)),
                "currentPage": "1",
                "countPerPage": "10",
            },
            "juso": rows,
        }
    }


def _title_body(items: list[dict[str, str]]) -> dict:
    item: dict | list | str
    if len(items) == 1:
        item = items[0]
    elif items:
        item = items
    else:
        item = ""
    return {
        "response": {
            "header": {"resultCode": "00" if items else "03", "resultMsg": "NORMAL SERVICE."},
            "body": {
                "items": {"item": item} if items else "",
                "totalCount": len(items),
            },
        }
    }


TITLE_ITEM = {
    "bldNm": "한국지역정보개발원",
    "mainPurpsCdNm": "업무시설",
    "totArea": "33057.88",
    "platArea": "5802.5",
    "archArea": "2891.22",
    "grndFlrCnt": "20",
    "ugrndFlrCnt": "6",
    "useAprDay": "20071031",
    "hhldCnt": "0",
    "platPlc": "서울특별시 마포구 상암동 1595",
    "newPlatPlc": "서울특별시 마포구 성암로 301",
    "regstrGbCdNm": "일반",
    "regstrKindCdNm": "일반건축물",
    "violBldYn": "N",
    "mgmBldrgstPk": "1000001",
}


class AddressParseTests(unittest.TestCase):
    """동·호 분리, 입력 형식, PNU를 API 없이 확인한다."""

    def test_split_keeps_jibun_number(self) -> None:
        base, detail = split_detail(JIBUN_INPUT)
        self.assertEqual(base, JIBUN_INPUT)
        self.assertEqual(detail, "")

    def test_split_lifts_dong_ho(self) -> None:
        base, detail = split_detail(ROAD_INPUT)
        self.assertEqual(base, "서울특별시 강남구 테헤란로 152")
        self.assertEqual(detail, "101동 1502호")

    def test_detect_input_kind(self) -> None:
        self.assertEqual(detect_input_kind(JIBUN_INPUT), "jibun")
        self.assertEqual(detect_input_kind(ROAD_INPUT), "road")

    def test_build_pnu_is_19_digits(self) -> None:
        pnu = build_pnu("1144012700", "0", "1595", "0")
        self.assertEqual(pnu, "1144012700015950000")
        self.assertEqual(len(pnu or ""), 19)


class JusoClientTests(unittest.TestCase):
    """도로명주소 API 응답을 지번·도로명 컬럼 값으로 맞춘다."""

    def test_jibun_input_fills_road_address(self) -> None:
        match = search_address(JIBUN_INPUT, "test-key", client=self._client([JUSO_ROW]))
        self.assertEqual(match.input_kind, "jibun")
        self.assertEqual(match.jibun_address, "서울특별시 마포구 상암동 1595")
        self.assertEqual(match.road_address, "서울특별시 마포구 성암로 301")
        self.assertEqual(match.normalized_address, match.jibun_address)
        self.assertEqual(match.pnu, "1144012700015950000")
        self.assertEqual(match.sigungu_cd, "11440")
        self.assertEqual(match.bjdong_cd, "12700")
        self.assertEqual(match.bun, "1595")
        self.assertEqual(match.ji, "0000")

    def test_road_input_fills_jibun_and_keeps_unit(self) -> None:
        row = {
            **JUSO_ROW,
            "roadAddrPart1": "서울특별시 강남구 테헤란로 152",
            "jibunAddr": "서울특별시 강남구 역삼동 737",
            "admCd": "1168010100",
            "lnbrMnnm": "737",
            "lnbrSlno": "0",
        }
        match = search_address(ROAD_INPUT, "test-key", client=self._client([row]))
        self.assertEqual(match.input_kind, "road")
        self.assertEqual(match.road_address, "서울특별시 강남구 테헤란로 152 101동 1502호")
        self.assertEqual(match.jibun_address, "서울특별시 강남구 역삼동 737 101동 1502호")
        self.assertEqual(match.normalized_address, match.road_address)

    def test_not_found(self) -> None:
        with self.assertRaises(AddressNotFound):
            search_address("없는주소 1", "test-key", client=self._client([]))

    def test_ambiguous_parcels(self) -> None:
        second = {**JUSO_ROW, "admCd": "1144012800", "lnbrMnnm": "10", "jibunAddr": "서울특별시 마포구 상암동 10"}
        with self.assertRaises(AmbiguousAddress):
            search_address("상암동", "test-key", client=self._client([JUSO_ROW, second]))

    def _client(self, rows: list[dict[str, str]]) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertIn("addrLinkApi.do", request.url.path)
            self.assertEqual(request.url.params["confmKey"], "test-key")
            return httpx.Response(200, json=_juso_body(rows))

        return httpx.Client(transport=httpx.MockTransport(handler))


class BuildingLedgerTests(unittest.TestCase):
    """표제부 응답을 용도·면적 요약으로 줄인다."""

    def test_summarize_title(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertIn("getBrTitleInfo", request.url.path)
            self.assertEqual(request.url.params["sigunguCd"], "11440")
            self.assertEqual(request.url.params["bjdongCd"], "12700")
            self.assertEqual(request.url.params["bun"], "1595")
            self.assertEqual(request.url.params["ji"], "0000")
            self.assertEqual(request.url.params["serviceKey"], "test-key")
            return httpx.Response(200, json=_title_body([TITLE_ITEM]))

        result = fetch_building_ledger(
            service_key="test-key",
            sigungu_cd="11440",
            bjdong_cd="12700",
            plat_gb_cd="0",
            bun="1595",
            ji="0000",
            client=httpx.Client(transport=httpx.MockTransport(handler)),
            api_base="https://apis.data.go.kr/1613000/BldRgstHubService",
        )
        self.assertTrue(result["found"])
        self.assertEqual(result["buildings"][0]["main_purps"], "업무시설")
        self.assertEqual(result["buildings"][0]["tot_area"], "33057.88")
        self.assertEqual(result["buildings"][0]["viol_bld_yn"], "N")

    def test_missing_key_skips_call(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"키가 없으면 호출하면 안 됩니다: {request.url.path}")

        result = fetch_building_ledger(
            service_key="",
            sigungu_cd="11440",
            bjdong_cd="12700",
            plat_gb_cd="0",
            bun="1595",
            ji="0000",
            client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        self.assertTrue(result["skipped"])
        self.assertEqual(result["buildings"], [])


class _MemoryDb(unittest.TestCase):
    """메모리 저장소에 주문 항목을 넣고 조회 결과를 확인한다."""

    def setUp(self) -> None:
        now = datetime.now(timezone.utc)
        self.store = MemoryStore()
        order = self.store.add_order(
            Order(
                id=0,
                order_no="DF-ADDR-001",
                doc_types=["REGISTRY", "BUILDING_LEDGER"],
                status="PENDING",
                total_count=1,
                completed_count=0,
                failed_count=0,
                created_at=now,
                updated_at=now,
            )
        )
        self.item = self.store.add_item(
            OrderItem(
                id=0,
                order_id=order.id,
                order_no=order.order_no,
                seq_no=1,
                raw_address=JIBUN_INPUT,
                status="PENDING",
                created_at=now,
                updated_at=now,
            )
        )

    def _sync(self, handler: httpx.MockTransport | None = None, **kwargs: object) -> None:
        client = httpx.Client(transport=handler) if handler is not None else None
        sync_addresses(
            self.store,
            juso_key="test-key",
            data_key="test-key",
            limit=10,
            client=client,
            juso_api_url="https://business.juso.go.kr/addrlink/addrLinkApi.do",
            building_api_base="https://apis.data.go.kr/1613000/BldRgstHubService",
            **kwargs,
        )


class OrderItemSyncTests(_MemoryDb):
    """DB의 입력 주소를 지번·도로명·건축물대장으로 채운다."""

    def test_columns_exist(self) -> None:
        columns = {item.name for item in fields(OrderItem)}
        self.assertIn("raw_address", columns)
        self.assertIn("jibun_address", columns)
        self.assertIn("road_address", columns)

    def test_jibun_input_stores_both_addresses_and_building(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if "addrLinkApi.do" in request.url.path:
                self.assertEqual(request.url.params["keyword"], JIBUN_INPUT)
                return httpx.Response(200, json=_juso_body([JUSO_ROW]))
            if request.url.path.endswith("/getBrTitleInfo"):
                return httpx.Response(200, json=_title_body([TITLE_ITEM]))
            if request.url.path.endswith("/getBrRecapTitleInfo"):
                raise AssertionError("표제부가 있으면 총괄표제부는 호출하지 않습니다.")
            raise AssertionError(request.url.path)

        self._sync(httpx.MockTransport(handler))
        self.assertEqual(self.item.raw_address, JIBUN_INPUT)
        self.assertEqual(self.item.jibun_address, "서울특별시 마포구 상암동 1595")
        self.assertEqual(self.item.road_address, "서울특별시 마포구 성암로 301")
        self.assertEqual(self.item.normalized_address, self.item.jibun_address)
        self.assertEqual(self.item.pnu, "1144012700015950000")
        self.assertEqual(self.item.status, "VALIDATED")
        self.assertEqual(self.item.building_data["buildings"][0]["main_purps"], "업무시설")
        self.assertEqual(calls.count("/addrlink/addrLinkApi.do"), 1)

    def test_cache_skips_second_api_call(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if "addrLinkApi.do" in request.url.path:
                return httpx.Response(200, json=_juso_body([JUSO_ROW]))
            if request.url.path.endswith("/getBrTitleInfo"):
                return httpx.Response(200, json=_title_body([TITLE_ITEM]))
            raise AssertionError(request.url.path)

        now = datetime.now(timezone.utc)
        second = OrderItem(
            id=0,
            order_id=self.item.order_id,
            order_no=self.item.order_no,
            raw_address=JIBUN_INPUT,
            seq_no=2,
            status="PENDING",
            created_at=now,
            updated_at=now,
        )
        self.store.add_item(second)
        self._sync(httpx.MockTransport(handler))
        self.assertEqual(calls.count("/addrlink/addrLinkApi.do"), 1)
        self.assertEqual(calls.count("/1613000/BldRgstHubService/getBrTitleInfo"), 1)
        self.assertEqual(second.road_address, "서울특별시 마포구 성암로 301")
        self.assertEqual(second.jibun_address, "서울특별시 마포구 상암동 1595")

    def test_unknown_address_marks_invalid(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_juso_body([]))

        self._sync(httpx.MockTransport(handler))
        self.assertEqual(self.item.status, "INVALID_ADDR")
        self.assertIsNone(self.item.jibun_address)
        self.assertIsNone(self.item.road_address)
        self.assertIn("없습니다", self.item.error_message or "")

    def test_api_failure_keeps_pending(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="unavailable")

        self._sync(httpx.MockTransport(handler))
        self.assertEqual(self.item.status, "PENDING")
        self.assertIsNone(self.item.normalized_address)
        self.assertIn("HTTP 503", self.item.error_message or "")

    def test_empty_lot_still_stores_addresses(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if "addrLinkApi.do" in request.url.path:
                return httpx.Response(200, json=_juso_body([JUSO_ROW]))
            return httpx.Response(200, json=_title_body([]))

        self._sync(httpx.MockTransport(handler))
        self.assertEqual(self.item.road_address, "서울특별시 마포구 성암로 301")
        self.assertEqual(self.item.jibun_address, "서울특별시 마포구 상암동 1595")
        self.assertFalse(self.item.building_data["found"])
        self.assertEqual(self.item.status, "VALIDATED")


if __name__ == "__main__":
    unittest.main()
