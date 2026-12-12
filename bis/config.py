from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_prefix="BIS_", extra="ignore", env_ignore_empty=True
    )
    mode: Literal["cloud", "station", "combined"] = "combined"
    demo: bool = False
    data: Path = Path("var")
    cloud_url: str | None = None  # SQLAlchemy connection string
    upstream: str | None = None  # Cloud HTTP origin as seen by the station
    station_id: str = Field(default="ST1", pattern=r"^[a-zA-Z0-9._:-]{1,128}$")
    station_key: str = ""
    driver_key: str = ""
    room_id: str = Field(default="R1", pattern=r"^[a-zA-Z0-9._:-]{1,128}$")
    offline_seconds: int = Field(default=0, ge=0, le=31536000)
    idle_seconds: int = Field(default=3600, ge=30, le=31536000)
    session_seconds: int = Field(default=43200, gt=0, le=31536000)
    guest_seconds: int = Field(default=21600, gt=0, le=31536000)
    sync_seconds: float = Field(default=5, ge=0.25, le=300)
    worker: bool = True
    secure_cookies: bool = True
    lalal_key: str = ""
    assembly_key: str = ""
    assembly_region: Literal["us", "eu"] = "us"
    assembly_project: str = Field(default="", pattern=r"^[a-zA-Z0-9._:-]{0,128}$")
    speech_model: str = "assemblyai-stt-3-7"
    s3_bucket: str = ""
    s3_endpoint: str | None = None
    static: Path | None = None
    registry_url: str | None = None
    max_upload_mb: int = 60
    audio_limit_mb: int = 240
    reconcile_seconds: int = Field(default=1800, ge=0)

    @field_validator("upstream")
    @classmethod
    def validate_origin(cls, value):
        if not value:
            return None
        parsed = urlparse(value)
        if (
            not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "BIS_UPSTREAM must be the cloud origin without a password, query or path"
            )
        if parsed.scheme != "https" and not (
            parsed.scheme == "http"
            and parsed.hostname in ("cloud", "localhost", "127.0.0.1", "::1")
        ):
            raise ValueError("Use HTTPS outside localhost or the isolated Compose network")
        return value.rstrip("/")

    @property
    def station_secret(self):
        return self.station_key or ("demo-only-station" if self.demo else "")

    @property
    def offline_window(self):
        return self.offline_seconds or (86400 if self.demo else 0)

    def db_url(self, target: str) -> str:
        if target == "cloud" and self.cloud_url:
            return self.cloud_url
        return f"sqlite:///{self.data.resolve()}/{target}.sqlite3"
