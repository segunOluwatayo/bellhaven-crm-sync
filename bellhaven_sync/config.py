"""Runtime configuration, read from environment variables (and an optional .env file)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader so we don't need python-dotenv. Real env vars win."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(ROOT / ".env")


@dataclass(frozen=True)
class Settings:
    api_token: str
    crm_base_url: str
    website_url: str
    db_path: Path
    parent_account_name: str
    crm_browser_account_url: str


def get_settings() -> Settings:
    db = Path(os.environ.get("SYNC_DB_PATH", "data/sync.db"))
    if not db.is_absolute():
        db = ROOT / db
    return Settings(
        api_token=os.environ.get("CRM_API_TOKEN", ""),
        crm_base_url=os.environ.get(
            "CRM_BASE_URL", "https://analyst-assessment-production.up.railway.app/api/v1"
        ).rstrip("/"),
        website_url=os.environ.get(
            "WEBSITE_URL", "https://analyst-assessment-production.up.railway.app"
        ).rstrip("/"),
        db_path=db,
        parent_account_name=os.environ.get(
            "PARENT_ACCOUNT_NAME", "Bellhaven Senior Living (Parent Account)"
        ),
        crm_browser_account_url=os.environ.get("CRM_BROWSER_ACCOUNT_URL", ""),
    )
