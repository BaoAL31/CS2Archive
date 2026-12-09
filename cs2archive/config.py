"""
CS2Archive — Central Configuration

All paths, API endpoints, rate limits, and shared settings.
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Application settings loaded from .env file and environment variables."""

    # ── API Keys ──────────────────────────────────────────────────────────
    faceit_api_key: str = Field(default="", description="FACEIT Data API v4 key (player/match lookup only)")
    faceit_downloads_token: str = Field(default="", description="FACEIT Downloads API token (demo file download)")
    youtube_api_key: str = Field(default="", description="YouTube Data API v3 key")
    meta_app_id: str = Field(default="", description="Meta app id (cs2povarchive)")
    meta_business_id: str = Field(default="", description="Meta Business portfolio id")
    meta_page_id: str = Field(default="", description="Facebook Page id")
    meta_ig_user_id: str = Field(default="", description="Instagram professional account id")
    meta_system_user_id: str = Field(default="", description="Meta system user id")
    meta_system_user_token: str = Field(default="", description="Never-expiring system user Graph token")
    meta_page_access_token: str = Field(default="", description="Page access token derived from the system user")

    # ── Paths ─────────────────────────────────────────────────────────────
    demo_storage_dir: Path = Field(default=Path("./demos"), description="Root directory for downloaded demos")
    # Linux CSDM startmovie override: raw BGRA frames are expensive, so capture
    # at 1080p and let concat upscale to the 2560x1440 upload target.
    desktop_width: int | None = Field(default=None, validation_alias="CS2ARCHIVE_DESKTOP_WIDTH")
    desktop_height: int | None = Field(default=None, validation_alias="CS2ARCHIVE_DESKTOP_HEIGHT")
    upload_max_mbps: float = Field(
        default=10.0,
        validation_alias="CS2ARCHIVE_UPLOAD_MAX_MBPS",
        description="Cap YouTube uploads so ACKs/cloud calls are not starved (0 disables)",
    )
    # Util-cam flight clips are composited into a small PiP, but they must be
    # CAPTURED at a fixed high resolution and downscaled by Lanczos in the
    # overlay. Never derive this from the delivered POV height: a 1280x960 POV
    # would otherwise ship 304p PiPs. Original pipeline default: 1920x1080.
    pip_capture_width: int = Field(
        default=1920, validation_alias="CS2ARCHIVE_PIP_CAPTURE_WIDTH")
    pip_capture_height: int = Field(
        default=1080, validation_alias="CS2ARCHIVE_PIP_CAPTURE_HEIGHT")
    csdm_cmd: str = Field(
        default=r"C:\Users\jembo\AppData\Local\Programs\cs-demo-manager\csdm.cmd",
        description="cs-demo-manager CLI (csdm.cmd)",
    )
    ffmpeg_exe: str = Field(
        default=r"C:\Users\jembo\AppData\Local\Microsoft\WinGet\Links\ffmpeg.exe",
    )
    ffprobe_exe: str = Field(
        default=r"C:\Users\jembo\AppData\Local\Microsoft\WinGet\Links\ffprobe.exe",
    )
    cs2_cfg_dir: Path = Field(
        default=Path(r"D:\Steam\steamapps\common\Counter-Strike Global Offensive\game\csgo\cfg"),
    )
    steam_exe: Path = Field(default=Path(r"D:\Steam\steam.exe"))
    hlae_exe: Path = Field(default=Path(r"C:\Program Files (x86)\HLAE\HLAE.exe"))
    cs2util_root: Path = Field(
        default=Path(r"D:\Projects\CS2UtilArchive"),
        description="Sibling CS2UtilArchive checkout (overlay kernel + throws.parquet)",
    )
    hf_home: Path = Field(default=Path(r"D:/.cache/huggingface"))
    shorts_foundation_repo: str = Field(
        default="HBaoAL/cs2-shorts-foundation",
        description="HF dataset repo for Shorts foundation data (raw clips + action timelines).",
    )
    shorts_foundation_dir: Path = Field(
        default=Path("data/shorts-foundation"),
        description="Local staging dir for Shorts foundation data before HF sync.",
    )

    # ── FACEIT ───────────────────────────────────────────────────────────
    faceit_data_api_base: str = "https://open.faceit.com/data/v4"
    faceit_downloads_api_base: str = "https://api.faceit.com/download/v2"
    hltv_base_url: str = "https://www.hltv.org"
    hltv_demo_download_url: str = "https://www.hltv.org/interfaces/download.php"

    # ── Rate Limiting ─────────────────────────────────────────────────────
    hltv_request_delay_min: float = 2.0   # Minimum seconds between HLTV requests
    hltv_request_delay_max: float = 5.0   # Maximum seconds (randomized within range)
    faceit_request_delay: float = 0.5     # Seconds between FACEIT API requests

    # ── Downloads ─────────────────────────────────────────────────────────
    download_timeout: int = 300           # Seconds before a download times out
    max_concurrent_downloads: int = 2     # Parallel downloads at once
    chunk_size: int = 8192                # Bytes per download chunk

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }

    @property
    def hltv_demo_dir(self) -> Path:
        """Directory for HLTV demos."""
        path = self.demo_storage_dir / "hltv"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def faceit_demo_dir(self) -> Path:
        """Directory for FACEIT demos."""
        path = self.demo_storage_dir / "faceit"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def temp_dir(self) -> Path:
        """Temporary directory for in-progress downloads."""
        path = self.demo_storage_dir / ".tmp"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def hf_hub_cache(self) -> Path:
        return self.hf_home / "hub"

    @property
    def csdm_exe(self) -> Path:
        """The cs-demo-manager GUI executable, which sits beside ``csdm_cmd``.

        CR-07: derived rather than hardcoded, so moving the csdm install only means
        updating one setting.
        """
        return Path(self.csdm_cmd).parent / "cs-demo-manager.exe"

    @property
    def cs2_steam_inf(self) -> Path:
        """``steam.inf`` for the configured CS2 install (cfg dir -> game/csgo/steam.inf)."""
        return self.cs2_cfg_dir.parent / "steam.inf"

    @property
    def has_faceit_key(self) -> bool:
        return bool(self.faceit_api_key and self.faceit_api_key != "your_data_api_key_here")

    @property
    def has_faceit_downloads_token(self) -> bool:
        return bool(self.faceit_downloads_token and self.faceit_downloads_token != "your_downloads_token_here")

    @property
    def has_meta_graph(self) -> bool:
        return bool(self.meta_system_user_token and self.meta_page_id and self.meta_ig_user_id)


# Singleton settings instance
settings = Settings()


def apply_runtime_env() -> None:
    """Export configured paths/caps before hub imports and capture sizing."""
    os.environ.setdefault("HF_HOME", str(settings.hf_home))
    os.environ.setdefault("HF_HUB_CACHE", str(settings.hf_hub_cache))
    for key, value in (
        ("CS2ARCHIVE_DESKTOP_WIDTH", settings.desktop_width),
        ("CS2ARCHIVE_DESKTOP_HEIGHT", settings.desktop_height),
        ("CS2ARCHIVE_UPLOAD_MAX_MBPS", settings.upload_max_mbps),
    ):
        if value is not None:
            os.environ.setdefault(key, str(value))
