"""환경 변수 기반 애플리케이션 설정."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """`.env`와 프로세스 환경 변수에서 설정을 읽는다."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Supabase PostgREST. service role은 RLS를 우회하므로 워커 환경 변수로만 둔다.
    supabase_url: str = ""
    supabase_service_role_key: str = ""
    app_env: str = "local"
    data_input_dir: Path = Path("data/input")
    data_sample_dir: Path = Path("data/sample")
    data_output_dir: Path = Path("data/output")
    # 행정안전부 도로명주소 검색 API 승인키. 비어 있으면 주소 변환을 하지 않는다.
    juso_confm_key: str = ""
    # 공공데이터포털 건축물대장 serviceKey. 비어 있으면 주소만 저장한다.
    data_go_kr_service_key: str = ""
    juso_api_url: str = "https://business.juso.go.kr/addrlink/addrLinkApi.do"
    building_api_base_url: str = "https://apis.data.go.kr/1613000/BldRgstHubService"


@lru_cache
def get_settings() -> Settings:
    """설정 객체를 프로세스 동안 한 번만 생성한다."""
    return Settings()
