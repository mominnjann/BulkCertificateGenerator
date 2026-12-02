"""Central configuration, loaded from environment / .env (no secrets in code)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent


class ConfigError(Exception):
    """Raised when required configuration is missing or invalid."""


def parse_admin_ids(raw: str) -> list[int]:
    ids: list[int] = []
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.append(int(part))
        except ValueError as exc:
            raise ConfigError(f"ADMIN_USER_IDS contains a non-numeric value: {part!r}") from exc
    return ids


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc


def _float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc


@dataclass
class Config:
    bot_token: str = ""
    admin_ids: list[int] = field(default_factory=list)

    base_dir: Path = BASE_DIR
    template_path: Path = BASE_DIR / "templates" / "certificate_template.pptx"
    output_dir: Path = BASE_DIR / "output"
    temp_dir: Path = BASE_DIR / "temp"
    fonts_dir: Path = BASE_DIR / "fonts"
    db_path: Path = BASE_DIR / "certificate_bot.db"
    uploads_dir: Path = BASE_DIR / "templates" / "uploads"

    # Placeholder strings inside the PPTX template (exact paragraph text).
    name_placeholder: str = "Name of Recipient Here"
    description_placeholder: str = "Description"
    # Optional: decorative underline shape under the name (used for centring/width).
    # Looked up by shape name; if absent the name box' own geometry is used.
    name_underline_shape: str = "TextBox 17"

    # Rendering
    png_dpi: int = 200
    soffice_bin: str = "soffice"
    pdftoppm_bin: str = "pdftoppm"
    convert_timeout: int = 180
    convert_chunk_size: int = 20

    # Text fitting
    name_min_font_pt: float = 16.0
    description_min_font_pt: float = 12.0
    description_side_margin_ratio: float = 0.112   # of slide width
    description_bottom_gap_ratio: float = 0.016    # of slide height
    text_width_safety: float = 0.96

    # Limits / sessions
    max_names_individual: int = 50
    max_names_batch: int = 300
    max_name_length: int = 80
    max_description_length: int = 1000
    max_upload_bytes: int = 15 * 1024 * 1024
    max_templates_per_user: int = 10
    upload_wait_seconds: int = 600
    session_timeout: int = 900
    telegram_max_upload_bytes: int = 49 * 1024 * 1024

    @classmethod
    def from_env(cls, env_file: str | os.PathLike | None = None, require_token: bool = True) -> "Config":
        load_dotenv(env_file or BASE_DIR / ".env")
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if require_token and (not token or token == "YOUR_BOT_TOKEN"):
            raise ConfigError("TELEGRAM_BOT_TOKEN is not set. Copy .env.example to .env and fill it in.")
        # Single-user bot: OWNER_USER_ID (ADMIN_USER_IDS is still read for older .env files).
        admins = parse_admin_ids(os.getenv("OWNER_USER_ID") or os.getenv("ADMIN_USER_IDS", ""))
        if require_token and not admins:
            raise ConfigError("OWNER_USER_ID is empty. Set your numeric Telegram user ID.")
        if len(admins) > 1:
            raise ConfigError("This bot is single-user: set exactly one ID in OWNER_USER_ID.")

        def path(name: str, default: Path) -> Path:
            raw = os.getenv(name)
            if not raw:
                return default
            p = Path(raw).expanduser()
            return p if p.is_absolute() else BASE_DIR / p

        cfg = cls(
            bot_token=token,
            admin_ids=admins,
            template_path=path("TEMPLATE_PATH", BASE_DIR / "templates" / "certificate_template.pptx"),
            output_dir=path("OUTPUT_DIR", BASE_DIR / "output"),
            temp_dir=path("TEMP_DIR", BASE_DIR / "temp"),
            fonts_dir=path("FONTS_DIR", BASE_DIR / "fonts"),
            db_path=path("DATABASE_PATH", BASE_DIR / "certificate_bot.db"),
            uploads_dir=path("UPLOADS_DIR", BASE_DIR / "templates" / "uploads"),
            name_placeholder=os.getenv("NAME_PLACEHOLDER", "Name of Recipient Here"),
            description_placeholder=os.getenv("DESCRIPTION_PLACEHOLDER", "Description"),
            name_underline_shape=os.getenv("NAME_UNDERLINE_SHAPE", "TextBox 17"),
            png_dpi=_int("PNG_DPI", 200),
            soffice_bin=os.getenv("SOFFICE_BIN", "soffice"),
            pdftoppm_bin=os.getenv("PDFTOPPM_BIN", "pdftoppm"),
            convert_timeout=_int("CONVERT_TIMEOUT", 180),
            max_names_individual=_int("MAX_NAMES_INDIVIDUAL", 50),
            max_names_batch=_int("MAX_NAMES_BATCH", 300),
            session_timeout=_int("SESSION_TIMEOUT", 900),
        )
        cfg.name_min_font_pt = _float("NAME_MIN_FONT_PT", cfg.name_min_font_pt)
        cfg.description_min_font_pt = _float("DESCRIPTION_MIN_FONT_PT", cfg.description_min_font_pt)
        return cfg

    def ensure_dirs(self) -> None:
        for d in (self.output_dir, self.temp_dir, self.uploads_dir):
            d.mkdir(parents=True, exist_ok=True)
