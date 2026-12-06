# 등기팩토리(D-Factory) — 기술 및 운영 명세서 (`docs/SPEC.md`)

## 1. 서비스 개요 및 목표
* **서비스명:** 등기팩토리(D-Factory)
* **대상 문서:** 등기부등본, 건축물대장 등 관련 공적장부 및 속성 정보
* **핵심 흐름:** DB(또는 입력 데이터)에 쌓인 **주문번호**와 **주소**를 기준으로 대상 문서를 조회·발급하고, 지정 폴더에 다운로드 및 데이터 정리를 수행
* **실행 전략:** 상용 스크래핑 API를 제외하고 **로컬 환경 우선(Local-First) 구현**으로 시작하여 자동화·조회 로직을 먼저 검증한 뒤 확장

---

## 2. 하이브리드 처리 구조 (정부 공공 API + 로컬 RPA)

### 2.1 정부 공공 API 연동 (건축물대장·주소 정제 등)
* 행정안전부 도로명주소 API로 입력 주소(지번 또는 도로명)를 검색해 지번주소와 도로명주소를 함께 채운다. 국토교통부 건축물대장정보 API로 용도, 면적, 층수, 사용승인일, 위반건축물 여부를 조회한다. 등기부등본 원부는 공공 API가 없어 로컬 RPA가 정제된 주소로 발급한다
* 동일 대상 반복 조회를 줄이기 위해 조회 결과 캐싱(`property_cache`) 적용

### 2.2 로컬 브라우저 자동화(RPA) 워커
* DB에 쌓인 데이터(`주문번호`, `주소`, 상태)를 로컬 워커가 읽어 처리
* `Browser` 인스턴스 하위에 작업 단위별 독립 `BrowserContext`를 생성·종료하여 쿠키·세션 오염 방지 및 자원 관리
* 인터넷등기소 등기부등본 검색 및 대상 등록 → 발급/결제 → 지정 폴더(`data/output/{order_no}/`)로 PDF 다운로드
* 결제 직후 다운로드 오류 시 무작정 재시도하지 않고 **미열람/미발급 내역**을 우선 확인·복구하는 체크포인트(`PAID` 상태 기록) 적용

---

## 3. 데이터 파싱 및 결과물 출력
* 발급된 등기부등본 PDF와 건축물대장 등 조회 데이터를 결합·정형화
* 주문번호별 폴더(`data/output/{order_no}/`)에 문서 파일(PDF 등)을 저장하고, 요약/목록 엑셀(`.xlsx`) 등 결과물 생성

---

## 4. DB 테이블 구조 (요금·정산 제외)

### 4.1 `orders` (주문 마스터)
주문 단위 기본 정보 및 전체 진행 상태를 관리합니다.
* `id` (PK): 주문 내부 ID
* `order_no` (Unique, Indexed): 주문번호 (예: `DF-20261204-001`)
* `doc_types` (JSON / String): 발급·조회 대상 문서 목록 (예: `["REGISTRY", "BUILDING_LEDGER"]`)
* `status`: 전체 주문 상태 (`PENDING`, `PROCESSING`, `COMPLETED`, `PARTIAL_FAILED`, `FAILED`)
* `total_count`: 총 대상 건수
* `completed_count`: 완료 건수
* `failed_count`: 실패 건수
* `output_dir`: 결과물 저장 폴더 경로 (`data/output/{order_no}`)
* `created_at`, `updated_at`: 생성·수정 시각

### 4.2 `order_items` (주문별 대상 주소 및 문서 처리 상세)
주문 내 개별 주소별 처리 상태와 RPA 체크포인트, 다운로드 경로, 파싱 결과를 저장합니다.
* `id` (PK): 항목 ID
* `order_id` (FK → `orders.id`, Indexed): 소속 주문 ID
* `order_no` (Indexed): 주문번호 (워커 조회 편의용)
* `seq_no`: 주문 내 순번
* `raw_address`: 사용자가 입력한 주소. 지번(구 주소)일 수도 있고 도로명주소일 수도 있다
* `jibun_address`: 지번주소(구 주소). 도로명으로 입력해도 주소 API가 변환해 채운다
* `road_address`: 도로명주소. 지번으로 입력해도 주소 API가 변환해 채운다
* `normalized_address`: 입력 형식에 맞춘 정제 주소. 조회가 끝났다는 표시로도 쓴다
* `pnu` (Indexed): 필지고유번호(19자리)
* `unique_pin`: 등기 고유번호 등 식별자
* `status`: 항목 처리 상태 (`PENDING`, `VALIDATED`, `INVALID_ADDR`, `PAID`, `DOWNLOADED`, `PARSED`, `FAILED`)
* `receipt_no`: 결제/발급 영수증·접수번호 (미발급/미열람 복구용)
* `registry_pdf_path`: 다운로드된 등기부등본 PDF 파일 경로
* `building_data` (JSON): 건축물대장 API 조회 결과
* `parsed_data` (JSON): 등기부등본 파싱 결과(소유자, 지분, 권리관계 등)
* `error_message` (Text): 실패 또는 예외 사유
* `worker_token`: 워커가 항목을 선점한 동안 넣는 토큰. 같은 토큰으로만 상태를 바꾼다
* `claimed_at`: 선점 시각. 30분이 지나면 다른 워커가 다시 가져갈 수 있다
* `created_at`, `updated_at`: 생성·수정 시각

### 4.3 `property_cache` (공공데이터·주소 조회 캐시)
동일 주소/PNU에 대한 중복 API 호출을 줄이기 위한 캐시 테이블입니다.
* `id` (PK): 캐시 ID
* `pnu` (Indexed): 필지고유번호(19자리)
* `raw_address` (Indexed): 원문 주소
* `road_address`: 도로명주소
* `jibun_address`: 지번주소
* `bjd_code`: 법정동코드
* `building_info` (JSON): 건축물대장 요약 정보
* `updated_at`: 갱신 시각

### 4.4 `rpa_execution_logs` (로컬 RPA 실행·오류 로그)
워커 실행 이력, 스크린샷 경로, 예외 추적용 로그 테이블입니다.
* `id` (PK): 로그 ID
* `order_item_id` (FK → `order_items.id`, Nullable, Indexed): 대상 항목 ID
* `order_no` (Indexed): 주문번호
* `step_name`: 실행 단계 (`SEARCH`, `REGISTER`, `PAYMENT`, `DOWNLOAD`, `PARSE`)
* `level`: 로그 레벨 (`INFO`, `WARN`, `ERROR`)
* `message` (Text): 상세 메시지
* `screenshot_path`: 오류 발생 시 저장한 스크린샷 경로
* `created_at`: 발생 시각

---

## 5. 기술 스택 및 프로젝트 구조
* **기술 스택:** Python 3.11+, FastAPI, Playwright, Supabase(supabase-py, service role), Pandas, OpenPyXL, PyPDF, httpx
* **주요 디렉터리:**
  * `.cursor/rules/project-architecture.mdc`: 아키텍처 및 RPA 안전 규칙
  * `docs/SPEC.md`: 본 스펙 문서
  * `data/input/`, `data/sample/`, `data/output/`: 입출력 및 샘플 데이터
  * `app/models.py`: 위 4개 테이블(`orders`, `order_items`, `property_cache`, `rpa_execution_logs`) 행 객체
  * `app/database.py`: Supabase service role 클라이언트. 키는 `.env`에만 둔다
  * `doc/schema.sql`: 테이블, RLS, 선점·상태 RPC. Supabase SQL Editor에서 실행한다
  * `app/services/`: 정부 공공 API 연동
  * `app/rpa/`: 로컬 Playwright 워커
  * `app/parsers/`, `app/exporters/`: PDF 파싱 및 엑셀·파일 정리