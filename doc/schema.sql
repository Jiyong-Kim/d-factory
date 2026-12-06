-- 1. 주문 마스터 테이블
CREATE TABLE IF NOT EXISTS orders (
    id BIGSERIAL PRIMARY KEY,
    order_no VARCHAR(64) NOT NULL UNIQUE,
    doc_types JSONB NOT NULL DEFAULT '["REGISTRY", "BUILDING_LEDGER"]'::jsonb,
    status VARCHAR(32) NOT NULL DEFAULT 'PENDING',
    -- 상태 값 예시: PENDING, PROCESSING, COMPLETED, PARTIAL_FAILED, FAILED
    total_count INTEGER NOT NULL DEFAULT 0,
    completed_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    output_dir VARCHAR(500),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_orders_status ON orders (status);
CREATE INDEX IF NOT EXISTS idx_orders_created_at ON orders (created_at);


-- 2. 주문별 대상 주소 및 문서 처리 상세 테이블
CREATE TABLE IF NOT EXISTS order_items (
    id BIGSERIAL PRIMARY KEY,
    order_id BIGINT NOT NULL REFERENCES orders (id) ON DELETE CASCADE,
    order_no VARCHAR(64) NOT NULL,
    seq_no INTEGER NOT NULL DEFAULT 1,
    raw_address VARCHAR(500) NOT NULL, -- 사용자가 입력한 주소
    jibun_address VARCHAR(500), -- 지번주소(구 주소)
    road_address VARCHAR(500), -- 도로명주소
    normalized_address VARCHAR(500),
    pnu VARCHAR(19),
    unique_pin VARCHAR(32),
    status VARCHAR(32) NOT NULL DEFAULT 'PENDING',
    -- 상태 값 예시: PENDING, VALIDATED, INVALID_ADDR, PAID, DOWNLOADED, PARSED, FAILED
    receipt_no VARCHAR(100),
    registry_pdf_path VARCHAR(500),
    building_data JSONB,
    parsed_data JSONB,
    error_message TEXT,
    worker_token TEXT,
    claimed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_order_items_order_id ON order_items (order_id);
CREATE INDEX IF NOT EXISTS idx_order_items_order_no ON order_items (order_no);
CREATE INDEX IF NOT EXISTS idx_order_items_status ON order_items (status);
CREATE INDEX IF NOT EXISTS idx_order_items_pnu ON order_items (pnu);


-- 3. 공공데이터·주소 조회 캐시 테이블
CREATE TABLE IF NOT EXISTS property_cache (
    id BIGSERIAL PRIMARY KEY,
    pnu VARCHAR(19),
    raw_address VARCHAR(500) NOT NULL,
    road_address VARCHAR(500),
    jibun_address VARCHAR(500),
    bjd_code VARCHAR(10),
    building_info JSONB,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_property_cache_pnu ON property_cache (pnu);
CREATE INDEX IF NOT EXISTS idx_property_cache_raw_address ON property_cache (raw_address);


-- 4. 로컬 RPA 실행·오류 로그 테이블
CREATE TABLE IF NOT EXISTS rpa_execution_logs (
    id BIGSERIAL PRIMARY KEY,
    order_item_id BIGINT REFERENCES order_items (id) ON DELETE SET NULL,
    order_no VARCHAR(64) NOT NULL,
    step_name VARCHAR(32) NOT NULL,
    -- 단계 값 예시: SEARCH, REGISTER, PAYMENT, DOWNLOAD, PARSE
    level VARCHAR(16) NOT NULL DEFAULT 'INFO',
    -- 레벨 값 예시: INFO, WARN, ERROR
    message TEXT NOT NULL,
    screenshot_path VARCHAR(500),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_rpa_logs_order_item_id ON rpa_execution_logs (order_item_id);
CREATE INDEX IF NOT EXISTS idx_rpa_logs_order_no ON rpa_execution_logs (order_no);
CREATE INDEX IF NOT EXISTS idx_rpa_logs_level ON rpa_execution_logs (level);


-- updated_at 자동 갱신 트리거 함수
CREATE OR REPLACE FUNCTION set_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_orders_updated_at ON orders;
CREATE TRIGGER trg_orders_updated_at
BEFORE UPDATE ON orders
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

DROP TRIGGER IF EXISTS trg_order_items_updated_at ON order_items;
CREATE TRIGGER trg_order_items_updated_at
BEFORE UPDATE ON order_items
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

DROP TRIGGER IF EXISTS trg_property_cache_updated_at ON property_cache;
CREATE TRIGGER trg_property_cache_updated_at
BEFORE UPDATE ON property_cache
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

-- 기존 order_items에 주소 3칸(입력/지번/도로명) 중 지번·도로명을 추가한다.
ALTER TABLE order_items ADD COLUMN IF NOT EXISTS jibun_address VARCHAR(500);
ALTER TABLE order_items ADD COLUMN IF NOT EXISTS road_address VARCHAR(500);
ALTER TABLE order_items ADD COLUMN IF NOT EXISTS worker_token TEXT;
ALTER TABLE order_items ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMPTZ;

-- anon 키로는 행을 읽지 못한다. service role은 RLS를 우회한다.
ALTER TABLE orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE order_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE property_cache ENABLE ROW LEVEL SECURITY;
ALTER TABLE rpa_execution_logs ENABLE ROW LEVEL SECURITY;

-- 워커 선점. HTTP 요청이 끝나면 행 잠금이 풀리므로 상태와 worker_token을 같은 함수에서 바꾼다.
-- PAID, PROCESSING, VALIDATED, PENDING 순으로 가져간다.
-- PENDING·VALIDATED는 PROCESSING으로 바꾸고, 30분이 지난 선점은 다시 가져갈 수 있다.
CREATE OR REPLACE FUNCTION claim_work_items(
    p_limit INTEGER,
    p_order_no TEXT,
    p_token TEXT,
    p_output_root TEXT
)
RETURNS SETOF order_items
LANGUAGE plpgsql
SET search_path = public
AS $$
DECLARE
    rec order_items;
    next_dir TEXT;
BEGIN
    IF p_limit IS NULL OR p_limit <= 0 OR p_token IS NULL OR btrim(p_token) = '' THEN
        RETURN;
    END IF;

    FOR rec IN
        SELECT oi.*
        FROM order_items oi
        JOIN orders o ON o.id = oi.order_id
        WHERE oi.status IN ('PAID', 'PROCESSING', 'VALIDATED', 'PENDING')
          AND o.doc_types @> '["REGISTRY"]'::jsonb
          AND (p_order_no IS NULL OR btrim(p_order_no) = '' OR oi.order_no = p_order_no)
          AND (
                oi.worker_token IS NULL
                OR oi.claimed_at IS NULL
                OR oi.claimed_at < NOW() - INTERVAL '30 minutes'
          )
        ORDER BY
            CASE oi.status
                WHEN 'PAID' THEN 0
                WHEN 'PROCESSING' THEN 1
                WHEN 'VALIDATED' THEN 2
                ELSE 3
            END,
            oi.id
        LIMIT p_limit
        FOR UPDATE OF oi SKIP LOCKED
    LOOP
        UPDATE order_items
        SET status = CASE
                WHEN status IN ('PENDING', 'VALIDATED') THEN 'PROCESSING'
                ELSE status
            END,
            error_message = CASE
                WHEN status IN ('PENDING', 'VALIDATED') THEN NULL
                ELSE error_message
            END,
            worker_token = p_token,
            claimed_at = NOW()
        WHERE id = rec.id
        RETURNING * INTO rec;

        IF p_output_root IS NOT NULL AND btrim(p_output_root) <> '' THEN
            next_dir := rtrim(btrim(p_output_root), '/') || '/' || rec.order_no;
            IF char_length(next_dir) > 500 THEN
                next_dir := right(next_dir, 500);
            END IF;
            UPDATE orders
            SET output_dir = next_dir,
                status = CASE WHEN status = 'PENDING' THEN 'PROCESSING' ELSE status END
            WHERE id = rec.order_id;
        ELSE
            UPDATE orders
            SET status = CASE WHEN status = 'PENDING' THEN 'PROCESSING' ELSE status END
            WHERE id = rec.order_id;
        END IF;

        RETURN NEXT rec;
    END LOOP;
END;
$$;

-- db_queue가 PENDING 한 건을 PROCESSING으로 바꾼다.
CREATE OR REPLACE FUNCTION claim_next_pending_item()
RETURNS SETOF order_items
LANGUAGE plpgsql
SET search_path = public
AS $$
DECLARE
    rec order_items;
BEGIN
    SELECT *
    INTO rec
    FROM order_items
    WHERE status = 'PENDING'
      AND (
            worker_token IS NULL
            OR claimed_at IS NULL
            OR claimed_at < NOW() - INTERVAL '30 minutes'
      )
    ORDER BY id
    LIMIT 1
    FOR UPDATE SKIP LOCKED;

    IF NOT FOUND THEN
        RETURN;
    END IF;

    UPDATE order_items
    SET status = 'PROCESSING',
        worker_token = gen_random_uuid()::text,
        claimed_at = NOW()
    WHERE id = rec.id
    RETURNING * INTO rec;

    UPDATE orders
    SET status = 'PROCESSING'
    WHERE id = rec.order_id
      AND status = 'PENDING';

    RETURN NEXT rec;
END;
$$;

-- 토큰이 같은 워커만 상태를 바꾼다. PAID 항목의 실패는 PAID를 유지한다.
-- DOWNLOADED·PARSED는 완료, FAILED·INVALID_ADDR는 실패,
-- PENDING·PROCESSING·VALIDATED·PAID가 남아 있으면 주문은 PROCESSING이다.
CREATE OR REPLACE FUNCTION apply_item_status(
    p_item_id BIGINT,
    p_token TEXT,
    p_status TEXT,
    p_receipt_no TEXT,
    p_pdf_path TEXT,
    p_error_message TEXT,
    p_clear_error BOOLEAN,
    p_keep_paid_on_failure BOOLEAN
)
RETURNS jsonb
LANGUAGE plpgsql
SET search_path = public
AS $$
DECLARE
    item order_items;
    previous_status TEXT;
    done_count INTEGER;
    failed_count INTEGER;
    open_count INTEGER;
    item_count INTEGER;
    next_status TEXT;
BEGIN
    SELECT * INTO item FROM order_items WHERE id = p_item_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'order_item not found: %', p_item_id;
    END IF;
    IF item.worker_token IS DISTINCT FROM p_token THEN
        RAISE EXCEPTION 'worker token mismatch';
    END IF;

    previous_status := item.status;

    IF COALESCE(p_keep_paid_on_failure, FALSE) AND item.status = 'PAID' THEN
        item.error_message := p_error_message;
    ELSE
        IF p_status IS NOT NULL AND btrim(p_status) <> '' THEN
            item.status := p_status;
        END IF;
        IF p_receipt_no IS NOT NULL AND btrim(p_receipt_no) <> ''
           AND (item.receipt_no IS NULL OR btrim(item.receipt_no) = '') THEN
            item.receipt_no := left(btrim(p_receipt_no), 100);
        END IF;
        IF p_pdf_path IS NOT NULL AND btrim(p_pdf_path) <> '' THEN
            item.registry_pdf_path := left(btrim(p_pdf_path), 500);
        END IF;
        IF COALESCE(p_clear_error, FALSE) THEN
            item.error_message := NULL;
        ELSIF p_error_message IS NOT NULL THEN
            item.error_message := p_error_message;
        END IF;
    END IF;

    UPDATE order_items
    SET status = item.status,
        receipt_no = item.receipt_no,
        registry_pdf_path = item.registry_pdf_path,
        error_message = item.error_message
    WHERE id = item.id
    RETURNING * INTO item;

    SELECT
        COUNT(*) FILTER (WHERE status IN ('DOWNLOADED', 'PARSED')),
        COUNT(*) FILTER (WHERE status IN ('FAILED', 'INVALID_ADDR')),
        COUNT(*) FILTER (WHERE status IN ('PENDING', 'PROCESSING', 'VALIDATED', 'PAID')),
        COUNT(*)
    INTO done_count, failed_count, open_count, item_count
    FROM order_items
    WHERE order_id = item.order_id;

    IF open_count > 0 THEN
        next_status := 'PROCESSING';
    ELSIF failed_count = 0 AND done_count > 0 THEN
        next_status := 'COMPLETED';
    ELSIF done_count = 0 THEN
        next_status := 'FAILED';
    ELSE
        next_status := 'PARTIAL_FAILED';
    END IF;

    UPDATE orders
    SET completed_count = done_count,
        failed_count = failed_count,
        total_count = CASE WHEN total_count <= 0 THEN item_count ELSE total_count END,
        status = next_status
    WHERE id = item.order_id;

    RETURN jsonb_build_object(
        'previous_status', previous_status,
        'item', to_jsonb(item)
    );
END;
$$;

REVOKE ALL ON FUNCTION claim_work_items(INTEGER, TEXT, TEXT, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION claim_next_pending_item() FROM PUBLIC;
REVOKE ALL ON FUNCTION apply_item_status(BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT, BOOLEAN, BOOLEAN) FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON FUNCTION claim_work_items(INTEGER, TEXT, TEXT, TEXT) FROM anon;
        REVOKE ALL ON FUNCTION claim_next_pending_item() FROM anon;
        REVOKE ALL ON FUNCTION apply_item_status(BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT, BOOLEAN, BOOLEAN) FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON FUNCTION claim_work_items(INTEGER, TEXT, TEXT, TEXT) FROM authenticated;
        REVOKE ALL ON FUNCTION claim_next_pending_item() FROM authenticated;
        REVOKE ALL ON FUNCTION apply_item_status(BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT, BOOLEAN, BOOLEAN) FROM authenticated;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        GRANT EXECUTE ON FUNCTION claim_work_items(INTEGER, TEXT, TEXT, TEXT) TO service_role;
        GRANT EXECUTE ON FUNCTION claim_next_pending_item() TO service_role;
        GRANT EXECUTE ON FUNCTION apply_item_status(BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT, BOOLEAN, BOOLEAN) TO service_role;
    END IF;
END;
$$;