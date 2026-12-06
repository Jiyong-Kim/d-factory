"""PENDING 주문의 등기부등본을 인터넷등기소에서 받아 저장하는 로컬 워커.

실행 예::

    python -m app.rpa.order_worker
    python -m app.rpa.order_worker --order-no DF-20261204-001 --limit 5

기본은 브라우저를 화면에 띄운다. ``--headless``를 주면 숨긴다.
비회원 로그인 창이 뜨면 ``IROS_GUEST_PHONE``, ``IROS_GUEST_PIN``을 읽는다.
자동입력방지 문자는 화면에 직접 입력한다.

결제에 성공하면 다운로드보다 먼저 ``order_items.status = PAID``를 커밋한다.
그 다음 다운로드가 실패하면 재결제하지 않고, 다음 실행에서 미열람/미발급만 다시 받는다.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import time
import traceback
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TypeVar

from playwright.sync_api import (
    FrameLocator,
    Locator,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from app.config import get_settings
from app.store import StoreError, get_store

logger = logging.getLogger("app.rpa.order_worker")

# --- 실행 옵션 (초기 검증은 화면을 보면서 셀렉터를 고친다) ---
HEADLESS_DEFAULT = False
SLOW_MO_MS = 150
DEFAULT_TIMEOUT_MS = 20_000
NAV_TIMEOUT_MS = 45_000
SEARCH_TIMEOUT_MS = 20_000
PAYMENT_TIMEOUT_MS = 180_000
DOWNLOAD_TIMEOUT_MS = 60_000
CAPTCHA_WAIT_MS = 180_000
POLL_MS = 400

# --- 인터넷등기소. 개편으로 문구가 바뀌면 아래 상수만 수정한다. ---
IROS_HOME_URL = "https://www.iros.go.kr"
# 본문이 iframe이면 "iframe#..." 형태로 넣고, 아니면 빈 문자열로 둔다.
FRAME_SELECTOR = ""

MENU_ISSUE_TOP = "열람·발급"
MENU_REAL_ESTATE = "부동산"
MENU_RESULT = "신청결과 확인"
TAB_SIMPLE_SEARCH = "간편검색"
UNVIEWED_TABS = ("미열람", "미발급")

BTN_SEARCH = "검색"
BTN_NEXT = "다음"
BTN_PAY_NAMES = ("결제하기", "결제")
LOGIN_BUTTON_NAMES = ("비회원 로그인", "확인")
DOWNLOAD_BUTTON_NAMES = ("저장", "PDF 저장", "PDF", "열람", "발급")

PURPOSE_LABEL = "열람"
RECORD_TYPE_LABEL = "전부"
CLOSED_ITEMS_LABEL = "말소사항포함"
EMPTY_RESULT_TEXT = "결과가 없습니다"
PAYMENT_DONE_TEXTS = ("결제가 완료", "결제완료", "접수가 완료", "결제 완료")
RECEIPT_PATTERN = re.compile(r"접수(?:번호)?\s*[:：]?\s*([0-9A-Za-z\-]{4,})")

# CSS는 headed 검증 때 개발자도구로 바꿔 끼운다.
SEL_SEARCH_INPUT = "input[placeholder*='주소'], input[title*='주소'], input[aria-label*='주소']"
SEL_RESULT_CHECKBOX = "input[type='checkbox']"
SEL_RESULT_ROW = "table tbody tr"
SEL_UNVIEWED_ROW = "table tbody tr"
SEL_GUEST_PHONE = "input[type='tel'], input[name*='phone' i], input[name*='tel' i]"
SEL_GUEST_PIN = "input[type='password']"
SEL_CAPTCHA = "input[name*='captcha' i], input[title*='자동입력' i], input[placeholder*='자동' i]"

STEP_SEARCH = "SEARCH"
STEP_REGISTER = "REGISTER"
STEP_PAYMENT = "PAYMENT"
STEP_DOWNLOAD = "DOWNLOAD"

STATUS_PENDING = "PENDING"
STATUS_PROCESSING = "PROCESSING"
STATUS_PAID = "PAID"
STATUS_DOWNLOADED = "DOWNLOADED"
STATUS_FAILED = "FAILED"
STATUS_INVALID_ADDR = "INVALID_ADDR"

STATUS_VALIDATED = "VALIDATED"


T = TypeVar("T")


class IrosWorkerError(Exception):
    """단계 이름이 있는 워커 오류. 셀렉터·검색·결제 확인 실패에 쓴다."""

    def __init__(self, message: str, step: str, *, invalid_address: bool = False) -> None:
        super().__init__(message)
        self.step = step
        self.invalid_address = invalid_address


def guard(step: str, action: Callable[[], T]) -> T:
    """Playwright 예외를 단계 이름이 있는 오류로 바꾼다."""
    try:
        return action()
    except IrosWorkerError:
        raise
    except Exception as exc:
        raise IrosWorkerError(str(exc), step) from exc


@dataclass(frozen=True)
class WorkItem:
    """브라우저 작업 동안 들고 있을 주문 항목."""

    id: int
    order_id: int
    order_no: str
    seq_no: int
    raw_address: str
    road_address: str | None
    jibun_address: str | None
    status: str
    receipt_no: str | None
    worker_token: str


Root = Page | FrameLocator


def output_dir_for(order_no: str) -> Path:
    """주문 번호 폴더를 만들고 경로를 반환한다."""
    path = get_settings().data_output_dir / order_no
    path.mkdir(parents=True, exist_ok=True)
    return path


def stored_relative(path: Path) -> str:
    """DB에 넣을 경로. 작업 디렉터리 안이면 상대 경로를 쓴다."""
    resolved = path.resolve()
    try:
        text_path = resolved.relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        text_path = resolved.as_posix()
    if len(text_path) <= 500:
        return text_path
    return text_path[-500:]


def pdf_destination(work: WorkItem) -> Path:
    """``data/output/{order_no}/`` 아래 PDF 경로를 만든다."""
    slug = re.sub(r"[^\w가-힣]+", "_", work.raw_address).strip("._")[:40]
    return output_dir_for(work.order_no) / f"{work.seq_no:03d}_{slug or 'registry'}.pdf"


def content_root(page: Page) -> Root:
    """본문 루트. ``FRAME_SELECTOR``가 있으면 그 프레임을 쓴다."""
    if FRAME_SELECTOR:
        return page.frame_locator(FRAME_SELECTOR)
    return page


def is_visible(locator: Locator) -> bool:
    """요소가 하나 이상 보이고 있으면 True."""
    try:
        if locator.count() == 0:
            return False
        return locator.first.is_visible()
    except Exception:
        return False


def click_role(root: Root, role: str, name: str, *, which: str = "first") -> None:
    """접근 가능한 이름이 같은 요소 중 첫 번째 또는 마지막을 누른다."""
    matches = root.get_by_role(role, name=name)
    target = matches.first if which == "first" else matches.last
    target.click()


def click_exact_button(root: Root, names: tuple[str, ...], step: str) -> None:
    """버튼 이름 후보를 순서대로 찾아 정확히 일치하는 것을 누른다."""
    for name in names:
        button = root.get_by_role("button", name=name, exact=True)
        if is_visible(button):
            button.first.click()
            return
        link = root.get_by_role("link", name=name, exact=True)
        if is_visible(link):
            link.first.click()
            return
    raise IrosWorkerError(f"버튼을 찾지 못했습니다: {', '.join(names)}", step)


def safe_body_text(root: Root) -> str:
    """본문 텍스트. 아직 그려지지 않았으면 빈 문자열."""
    try:
        return root.locator("body").inner_text(timeout=1_000)
    except Exception:
        return ""


def env_required(name: str) -> str:
    """비회원 로그인에 필요한 환경 변수를 읽는다."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise IrosWorkerError(
            f"비회원 로그인에 환경 변수 {name}이 필요합니다.",
            STEP_PAYMENT,
        )
    return value


def write_log(
    work: WorkItem,
    step: str,
    level: str,
    message: str,
    screenshot_path: str | None = None,
) -> None:
    """RPA 로그를 추가한다. 상태 저장이 끝난 뒤 실패해도 상태를 되돌리지 않는다."""
    try:
        get_store().insert_log(
            order_item_id=work.id,
            order_no=work.order_no,
            step_name=step,
            level=level,
            message=message[:8000],
            screenshot_path=screenshot_path,
        )
    except Exception:
        logger.exception("RPA 로그 기록 실패 item_id=%s", work.id)


def log_now(
    work: WorkItem,
    step: str,
    level: str,
    message: str,
    screenshot_path: str | None = None,
) -> None:
    """단계 로그를 바로 기록한다. 이후 예외와 분리하기 위해서다."""
    write_log(work, step, level, message, screenshot_path)
    logger.info("[%s] %s %s", work.order_no, step, message)


def take_work(limit: int, order_no: str | None) -> list[WorkItem]:
    """PENDING을 PROCESSING으로 잠그고, 이어서 PAID·PROCESSING 복구 건을 가져온다.

    PAID를 먼저 돌려 이미 결제된 건의 다운로드를 새 결제보다 앞에 둔다.
    선점은 ``claim_work_items`` 한 번으로 끝난다.
    """
    if limit <= 0:
        return []
    token = uuid.uuid4().hex
    output_root = get_settings().data_output_dir.as_posix()
    try:
        items = get_store().claim_work_items(
            limit=limit,
            order_no=order_no,
            token=token,
            output_root=output_root,
        )
    except StoreError as exc:
        raise IrosWorkerError(str(exc), STEP_SEARCH) from None
    works: list[WorkItem] = []
    for item in items:
        output_dir_for(item.order_no)
        works.append(
            WorkItem(
                id=item.id,
                order_id=item.order_id,
                order_no=item.order_no,
                seq_no=item.seq_no,
                raw_address=item.raw_address,
                road_address=item.road_address,
                jibun_address=item.jibun_address,
                status=item.status,
                receipt_no=item.receipt_no,
                worker_token=item.worker_token or token,
            )
        )
    return works


def mark_paid(work: WorkItem, receipt_no: str | None) -> None:
    """다운로드 전에 결제 체크포인트를 기록한다."""
    cleaned = receipt_no.strip() if receipt_no and receipt_no.strip() else None
    try:
        updated, previous = get_store().apply_item_status(
            work.id,
            work.worker_token,
            status=STATUS_PAID,
            receipt_no=cleaned,
            pdf_path=None,
            error_message=None,
            clear_error=True,
            keep_paid_on_failure=False,
        )
    except StoreError as exc:
        raise IrosWorkerError(str(exc), STEP_PAYMENT) from None
    if previous != STATUS_PAID:
        write_log(
            work,
            STEP_PAYMENT,
            "INFO",
            f"결제 체크포인트 저장. receipt_no={updated.receipt_no or '-'}",
        )


def mark_downloaded(work: WorkItem, pdf: Path) -> None:
    """PDF 경로를 저장하고 항목을 DOWNLOADED로 마친다."""
    stored = stored_relative(pdf)
    try:
        get_store().apply_item_status(
            work.id,
            work.worker_token,
            status=STATUS_DOWNLOADED,
            receipt_no=None,
            pdf_path=stored,
            error_message=None,
            clear_error=True,
            keep_paid_on_failure=False,
        )
    except StoreError as exc:
        raise IrosWorkerError(str(exc), STEP_DOWNLOAD) from None
    write_log(work, STEP_DOWNLOAD, "INFO", f"PDF 저장: {stored}")


def capture_screenshot(page: Page, work: WorkItem, step: str) -> str | None:
    """오류 화면을 주문 폴더의 screenshots 아래에 저장한다."""
    try:
        folder = output_dir_for(work.order_no) / "screenshots"
        folder.mkdir(parents=True, exist_ok=True)
        filename = f"{work.id}_{step}_{datetime.now():%Y%m%d%H%M%S}.png"
        path = folder / filename
        page.screenshot(path=str(path), full_page=True)
        return stored_relative(path)
    except Exception:
        logger.exception("스크린샷 저장 실패 item_id=%s", work.id)
        return None


def record_failure(page: Page, work: WorkItem, exc: Exception) -> None:
    """결제 전이면 FAILED, 결제 후면 PAID를 유지하고 오류만 남긴다."""
    if isinstance(exc, IrosWorkerError):
        step = exc.step
        invalid_address = exc.invalid_address
        summary = str(exc)
    else:
        step = STEP_SEARCH
        invalid_address = False
        summary = str(exc)
    detail = f"{summary}\n{traceback.format_exc()}"
    screenshot = capture_screenshot(page, work, step)
    next_status = STATUS_INVALID_ADDR if invalid_address else STATUS_FAILED
    try:
        updated, _previous = get_store().apply_item_status(
            work.id,
            work.worker_token,
            status=next_status,
            receipt_no=None,
            pdf_path=None,
            error_message=summary,
            clear_error=False,
            keep_paid_on_failure=True,
        )
    except StoreError as store_exc:
        logger.error("[%s] 실패 상태를 저장하지 못했습니다. %s", work.order_no, store_exc)
        return
    kept_paid = updated.status == STATUS_PAID
    if kept_paid:
        write_log(
            work,
            step,
            "WARN",
            f"결제 이후 실패. 재결제하지 않음. {detail}",
            screenshot,
        )
    else:
        write_log(work, step, "ERROR", detail, screenshot)
    if kept_paid:
        logger.warning("[%s] %s %s", work.order_no, step, summary)
    else:
        logger.error("[%s] %s %s", work.order_no, step, summary)


def open_home(page: Page) -> None:
    """인터넷등기소 첫 화면으로 이동한다."""
    page.goto(IROS_HOME_URL, wait_until="domcontentloaded")


def open_real_estate_issue(page: Page) -> None:
    """부동산 열람·발급 검색 화면으로 들어간다."""
    open_home(page)
    root = content_root(page)
    if is_visible(root.locator(SEL_SEARCH_INPUT)):
        return
    click_role(root, "link", MENU_ISSUE_TOP)
    click_role(root, "link", MENU_REAL_ESTATE)
    click_role(root, "link", MENU_ISSUE_TOP, which="last")


def open_unviewed_list(page: Page) -> None:
    """신청결과 확인의 미열람/미발급 화면으로 이동한다."""
    open_home(page)
    root = content_root(page)
    click_role(root, "link", MENU_ISSUE_TOP)
    click_role(root, "link", MENU_REAL_ESTATE)
    click_role(root, "link", MENU_RESULT)
    click_role(root, "link", MENU_ISSUE_TOP, which="last")


def result_rows(root: Root) -> list[Locator]:
    """빈 안내 행을 제외한 검색 결과 행."""
    rows = root.locator(SEL_RESULT_ROW)
    found: list[Locator] = []
    for index in range(rows.count()):
        row = rows.nth(index)
        text = row.inner_text().strip()
        if text and EMPTY_RESULT_TEXT not in text:
            found.append(row)
    return found


def wait_search_rows(page: Page) -> list[Locator]:
    """검색 결과 행 또는 빈 결과 문구가 나올 때까지 기다린다."""
    root = content_root(page)
    deadline = time.monotonic() + SEARCH_TIMEOUT_MS / 1000
    while time.monotonic() < deadline:
        if EMPTY_RESULT_TEXT in safe_body_text(root):
            rows = result_rows(root)
            if not rows:
                return []
        rows = result_rows(root)
        if rows:
            return rows
        page.wait_for_timeout(POLL_MS)
    raise IrosWorkerError("검색 결과 화면을 확인하지 못했습니다.", STEP_SEARCH)


def registry_search_address(work: WorkItem) -> str:
    """등기소 검색에 쓸 주소. 정제된 도로명, 지번, 입력 주소 순이다."""
    return work.road_address or work.jibun_address or work.raw_address


def search_by_address(page: Page, raw_address: str) -> list[Locator]:
    """간편검색에 주소를 넣고 결과 행을 반환한다."""
    root = content_root(page)
    tab = root.get_by_role("tab", name=TAB_SIMPLE_SEARCH)
    if is_visible(tab):
        tab.first.click()
    field = root.locator(SEL_SEARCH_INPUT).first
    field.fill(raw_address)
    click_exact_button(root, (BTN_SEARCH,), STEP_SEARCH)
    return wait_search_rows(page)


def wait_text(page: Page, label: str, step: str, message: str) -> Locator:
    """exact 텍스트가 보일 때까지 기다린 뒤 그 요소를 반환한다."""
    deadline = time.monotonic() + DEFAULT_TIMEOUT_MS / 1000
    while time.monotonic() < deadline:
        locator = content_root(page).get_by_text(label, exact=True)
        if is_visible(locator):
            return locator.first
        page.wait_for_timeout(POLL_MS)
    raise IrosWorkerError(message, step)


def register_selected_property(page: Page, row: Locator) -> None:
    """결과 1건을 결제 대상으로 올리고 용도를 고른 뒤 다음으로 이동한다."""
    root = content_root(page)
    checkbox = row.locator(SEL_RESULT_CHECKBOX)
    if is_visible(checkbox):
        checkbox.first.check()
    else:
        row.click()
    click_exact_button(root, (BTN_NEXT,), STEP_REGISTER)

    purpose = wait_text(page, PURPOSE_LABEL, STEP_REGISTER, "용도 선택(열람)을 찾지 못했습니다.")
    purpose.click()
    root = content_root(page)
    record_type = root.get_by_text(RECORD_TYPE_LABEL, exact=True)
    if is_visible(record_type):
        record_type.first.click()
    closed = root.get_by_text(CLOSED_ITEMS_LABEL, exact=True)
    if is_visible(closed):
        closed.first.click()
    click_exact_button(root, (BTN_NEXT,), STEP_REGISTER)


def wait_captcha(page: Page, captcha: Locator) -> None:
    """headed 검증 중 사람이 자동입력방지 문자를 채울 때까지 기다린다."""
    deadline = time.monotonic() + CAPTCHA_WAIT_MS / 1000
    while time.monotonic() < deadline:
        if captcha.input_value().strip():
            return
        page.wait_for_timeout(POLL_MS)
    raise IrosWorkerError(
        "자동입력방지 문자가 비어 있습니다. headless=False로 실행해 직접 입력하세요.",
        STEP_PAYMENT,
    )


def ensure_guest_login(page: Page) -> None:
    """비회원 로그인 폼이 보이면 환경 변수로 채운다. 없으면 넘어간다."""
    root = content_root(page)
    phone = root.locator(SEL_GUEST_PHONE)
    if not is_visible(phone):
        return
    phone.first.fill(env_required("IROS_GUEST_PHONE"))
    pin = root.locator(SEL_GUEST_PIN)
    if not is_visible(pin):
        raise IrosWorkerError("비회원 비밀번호 입력을 찾지 못했습니다.", STEP_PAYMENT)
    pin.first.fill(env_required("IROS_GUEST_PIN"))
    captcha = root.locator(SEL_CAPTCHA)
    if is_visible(captcha):
        wait_captcha(page, captcha.first)
    click_exact_button(root, LOGIN_BUTTON_NAMES, STEP_PAYMENT)


def payment_confirmed(root: Root) -> bool:
    """화면에 결제 완료 문구 또는 접수번호가 있는지 본다."""
    body = safe_body_text(root)
    if any(token in body for token in PAYMENT_DONE_TEXTS):
        return True
    return RECEIPT_PATTERN.search(body) is not None


def read_receipt(page: Page) -> str | None:
    """화면 문구에서 접수번호를 뽑는다. 없으면 None."""
    match = RECEIPT_PATTERN.search(safe_body_text(content_root(page)))
    if match is None:
        return None
    return match.group(1)


def wait_until_paid_on_screen(page: Page) -> None:
    """결제 창(팝업 포함)이 끝날 때까지 본문만 폴링한다."""
    deadline = time.monotonic() + PAYMENT_TIMEOUT_MS / 1000
    while time.monotonic() < deadline:
        if payment_confirmed(content_root(page)):
            return
        page.wait_for_timeout(POLL_MS)
    raise PlaywrightTimeoutError("payment not confirmed")


def confirm_payment_once(page: Page, work: WorkItem) -> tuple[str | None, Locator | None]:
    """결제 버튼을 한 번만 누르고, 화면에서 완료가 안 보이면 미열람 목록만 확인한다."""
    ensure_guest_login(page)
    click_exact_button(content_root(page), BTN_PAY_NAMES, STEP_PAYMENT)
    try:
        wait_until_paid_on_screen(page)
        return read_receipt(page), None
    except PlaywrightTimeoutError:
        row = locate_unviewed_row(page, work)
        if row is None:
            raise IrosWorkerError(
                "결제 완료를 확인하지 못했고 미열람/미발급에도 없습니다.",
                STEP_PAYMENT,
            ) from None
        return read_receipt_from_row(row), row


def read_receipt_from_row(row: Locator) -> str | None:
    """목록 행 텍스트에서 접수번호를 뽑는다."""
    match = RECEIPT_PATTERN.search(row.inner_text())
    if match is None:
        return None
    return match.group(1)


def row_matches(row_text: str, work: WorkItem) -> bool:
    """접수번호가 있으면 그것만, 없으면 주소 문자열로 미열람 행을 가른다."""
    if work.receipt_no:
        return work.receipt_no in row_text
    compact_row = re.sub(r"\s+", "", row_text)
    for address in (work.road_address, work.jibun_address, work.raw_address):
        if not address:
            continue
        compact_address = re.sub(r"\s+", "", address)
        if compact_address and compact_address in compact_row:
            return True
    return False


def matching_row(root: Root, work: WorkItem) -> Locator | None:
    """현재 목록에서 이 항목에 해당하는 행을 찾는다."""
    rows = root.locator(SEL_UNVIEWED_ROW)
    for index in range(rows.count()):
        row = rows.nth(index)
        if row_matches(row.inner_text(), work):
            return row
    return None


def locate_unviewed_row(page: Page, work: WorkItem) -> Locator | None:
    """미열람·미발급 탭을 돌며 대상 행을 찾는다. 결제 버튼은 누르지 않는다."""
    open_unviewed_list(page)
    root = content_root(page)
    for tab_name in UNVIEWED_TABS:
        tab = root.get_by_role("tab", name=tab_name)
        if not is_visible(tab):
            tab = root.get_by_role("link", name=tab_name)
        if is_visible(tab):
            tab.first.click()
        found = matching_row(content_root(page), work)
        if found is not None:
            return found
    return None


def find_unviewed_row(page: Page, work: WorkItem) -> Locator | None:
    """복구 목록 조회. 아직 결제 전이면 메뉴 오류를 건너뛰고 검색으로 간다."""
    try:
        return locate_unviewed_row(page, work)
    except Exception as exc:
        if work.status == STATUS_PAID or work.receipt_no:
            raise IrosWorkerError(
                f"미열람/미발급 확인에 실패했습니다. 재결제하지 않습니다. {exc}",
                STEP_DOWNLOAD,
            ) from exc
        log_now(work, STEP_DOWNLOAD, "WARN", f"미열람 목록 확인을 건너뜁니다. {exc}")
        return None


def find_download_control(scope: Root | Locator) -> Locator | None:
    """저장·PDF·열람 순으로 보이는 다운로드 컨트롤을 고른다."""
    for name in DOWNLOAD_BUTTON_NAMES:
        button = scope.get_by_role("button", name=name, exact=True)
        if is_visible(button):
            return button.first
        link = scope.get_by_role("link", name=name, exact=True)
        if is_visible(link):
            return link.first
    return None


def save_download(page: Page, target: Locator, dest: Path) -> None:
    """``expect_download``로 PDF를 지정 경로에 저장한다."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with page.expect_download(timeout=DOWNLOAD_TIMEOUT_MS) as download_info:
        target.click()
    download_info.value.save_as(str(dest))


def download_registry_pdf(
    page: Page,
    dest: Path,
    row: Locator | None,
) -> None:
    """행 또는 현재 화면의 다운로드 버튼을 눌러 PDF를 저장한다."""
    target = find_download_control(row) if row is not None else None
    if target is None:
        target = find_download_control(content_root(page))
    if target is None:
        raise IrosWorkerError("PDF 다운로드 버튼을 찾지 못했습니다.", STEP_DOWNLOAD)
    save_download(page, target, dest)


def download_and_finish(
    page: Page,
    work: WorkItem,
    row: Locator | None,
) -> None:
    """PDF를 저장하고 DOWNLOADED로 갱신한다."""
    dest = pdf_destination(work)
    download_registry_pdf(page, dest, row)
    mark_downloaded(work, dest)
    logger.info("다운로드 완료 %s -> %s", work.order_no, dest)


def process_item(page: Page, work: WorkItem) -> None:
    """한 주소의 검색·등록·결제·다운로드. 결제 뒤에는 PAID를 먼저 남긴다."""
    log_now(work, STEP_SEARCH, "INFO", f"처리 시작 status={work.status} address={work.raw_address}")
    try:
        existing = find_unviewed_row(page, work)
        if existing is not None:
            guard(STEP_PAYMENT, lambda: mark_paid(work, read_receipt_from_row(existing)))
            guard(STEP_DOWNLOAD, lambda: download_and_finish(page, work, existing))
            return
        if work.status == STATUS_PAID or work.receipt_no:
            raise IrosWorkerError(
                "이미 결제된 건이지만 미열람/미발급에서 찾지 못했습니다. 재결제하지 않습니다.",
                STEP_DOWNLOAD,
            )

        def search_one() -> Locator:
            open_real_estate_issue(page)
            rows = search_by_address(page, registry_search_address(work))
            log_now(work, STEP_SEARCH, "INFO", f"검색 결과 {len(rows)}건")
            if not rows:
                raise IrosWorkerError(
                    "주소 검색 결과가 없습니다.",
                    STEP_SEARCH,
                    invalid_address=True,
                )
            if len(rows) > 1:
                raise IrosWorkerError(
                    f"검색 결과가 {len(rows)}건입니다. raw_address를 동·호수까지 좁혀 주세요.",
                    STEP_SEARCH,
                )
            return rows[0]

        selected = guard(STEP_SEARCH, search_one)
        guard(STEP_REGISTER, lambda: register_selected_property(page, selected))
        log_now(work, STEP_REGISTER, "INFO", "결제 대상 등록 및 열람 옵션 선택")
        receipt_no, paid_row = guard(STEP_PAYMENT, lambda: confirm_payment_once(page, work))
        guard(STEP_PAYMENT, lambda: mark_paid(work, receipt_no))
        guard(STEP_DOWNLOAD, lambda: download_and_finish(page, work, paid_row))
    except Exception as exc:
        record_failure(page, work, exc)


def run(
    limit: int = 10,
    headless: bool = HEADLESS_DEFAULT,
    order_no: str | None = None,
) -> int:
    """Browser 하나를 띄우고 항목마다 BrowserContext를 새로 만든다."""
    works = take_work(limit=limit, order_no=order_no)
    if not works:
        logger.info("처리할 PENDING/PAID 항목이 없습니다.")
        return 0

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless, slow_mo=SLOW_MO_MS)
        try:
            for work in works:
                context = browser.new_context(
                    accept_downloads=True,
                    locale="ko-KR",
                    viewport={"width": 1440, "height": 900},
                )
                page = context.new_page()
                page.set_default_timeout(DEFAULT_TIMEOUT_MS)
                page.set_default_navigation_timeout(NAV_TIMEOUT_MS)
                try:
                    process_item(page, work)
                finally:
                    context.close()
        finally:
            browser.close()
    return len(works)


def main(argv: list[str] | None = None) -> None:
    """CLI 진입점. 기본 headless=False."""
    parser = argparse.ArgumentParser(description="등기부등본 PENDING 주문 로컬 워커")
    parser.add_argument("--limit", type=int, default=10, help="한 번에 가져올 항목 수")
    parser.add_argument("--order-no", default=None, help="이 주문번호만 처리")
    parser.add_argument(
        "--headless",
        action="store_true",
        help="브라우저를 숨긴다. 기본은 화면에 표시(headless=False)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    count = run(limit=args.limit, headless=args.headless, order_no=args.order_no)
    logger.info("워커 종료. 대상 %s건", count)


if __name__ == "__main__":
    main()
