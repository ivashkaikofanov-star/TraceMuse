from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AIProvider = Literal["deepseek", "openai", "gemini", "anthropic", "mistral", "openrouter", "custom", "external_legacy", "ollama"]
WebRoute = Literal['system', 'direct', 'http_proxy', 'socks5']

BACKEND_DIR = Path(__file__).resolve().parents[1]
DEFAULT_EXIFTOOL_PATH = dotenv_values(BACKEND_DIR / ".env.defaults", interpolate=False).get("EXIFTOOL_PATH")


class Settings(BaseSettings):
    app_env: str = "development"
    database_path: str = "data/tracemuse.sqlite3"
    max_upload_mb: int = Field(default=100, ge=1, le=200)
    ai_provider: AIProvider | Literal["mai", "off"] = "deepseek"
    mai_api_key: SecretStr = SecretStr("")
    mai_model: str = "deepseek-v4.1-flash"
    mai_tls_verify: bool = True
    external_api_ca_file: str = ""
    web_connect_timeout: float = Field(6, ge=1, le=20)
    web_read_timeout: float = Field(8, ge=1, le=30)
    web_route: WebRoute = 'system'
    web_route_overrides: dict[str, WebRoute] = Field(default_factory=dict)
    web_proxy_url: SecretStr = SecretStr('')
    linked_search_max_seconds: int = Field(360, ge=20, le=900)
    metadata_card_timeout_seconds: float = Field(18, ge=5, le=90)
    web_image_max_bytes: int = Field(12_000_000, ge=1_000_000, le=30_000_000)
    web_image_max_pixels: int = Field(20_000_000, ge=1_000_000, le=30_000_000)
    source_check_seconds: float = Field(45, ge=5, le=120)
    page_media_seconds: float = Field(30, ge=5, le=90)
    lens_timeout_seconds: int = Field(45, ge=20, le=90)
    openverse_search: bool = True
    museum_search: bool = True
    searxng_url: str = ""
    tesseract_path: str = ""
    ocr_timeout_seconds: float = Field(6, ge=2, le=20)
    ocr_extended_seconds: float = Field(18, ge=6, le=18)
    bright_data_proxy_user: str = ""
    bright_data_proxy_password: SecretStr = SecretStr("")
    bright_data_ca_file: str = ""
    exiftool_path: str = ""
    pixabay_api_key: SecretStr = SecretStr("")
    pexels_api_key: SecretStr = SecretStr("")
    adobe_stock_api_key: SecretStr = SecretStr("")
    adobe_stock_visual_search: bool = False
    saucenao_api_key: SecretStr = SecretStr("")
    deepseek_api_key: SecretStr = SecretStr("")
    deepseek_model: str = "deepseek-flash"
    legal_snapshot_path: str = ""

    model_config = SettingsConfigDict(env_file=BACKEND_DIR / ".env", env_file_encoding="utf-8", extra="ignore")

    @field_validator("deepseek_model")
    @classmethod
    def normalize_deepseek_model(cls, model: str) -> str:
        model = model.strip()
        # DeepSeek accepts these retired aliases for completions but lists the canonical ID.
        if model in {"deepseek-v4-flash", "deepseek-v4-flash-vision-exp"}:
            return "deepseek-flash"
        return model


settings = Settings()
