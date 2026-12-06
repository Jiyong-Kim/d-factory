"""FastAPI 애플리케이션 진입점.

현재 범위는 order_no·주소 기준 주문 처리 뼈대다.
요금·정산·결제수단 과금 API는 포함하지 않는다.
"""

from fastapi import FastAPI

app = FastAPI(title="D-Factory", version="0.1.0")


@app.get("/health")
def health() -> dict[str, str]:
    """프로세스 생존 여부를 반환한다."""
    return {"status": "ok"}
