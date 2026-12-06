"""Supabase 클라이언트.

service role 키로 PostgREST를 호출한다. 키 값은 로그나 예외 문구에 넣지 않는다.
"""

from functools import lru_cache

from supabase import Client, create_client

from app.config import get_settings


@lru_cache
def get_supabase() -> Client:
    """프로세스 동안 클라이언트를 한 번만 만든다."""
    settings = get_settings()
    url = settings.supabase_url.strip()
    key = settings.supabase_service_role_key.strip()
    if not url or not key:
        raise RuntimeError("SUPABASE_URL과 SUPABASE_SERVICE_ROLE_KEY가 필요합니다.")
    return create_client(url, key)
