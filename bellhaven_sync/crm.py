"""Thin client for the CRM sandbox API."""
from __future__ import annotations

import time
from typing import Any

import requests

MUTABLE_FIELDS = {
    "name", "parent_id", "status", "note", "care_type", "phone",
    "billing_street", "billing_city", "billing_state", "billing_zip",
    "chow_current_account", "duplicate_of_account",
}


VALID_STATUS = {"Active", "Inactive", "Needs Review"}
# The API does not validate care_type, so we do: only values already used in the CRM.
VALID_CARE_TYPES = {"Assisted Living", "Memory Care", "Skilled Nursing", "Independent Living"}


class CRMError(RuntimeError):
    pass


def validate_fields(fields: dict[str, Any]) -> None:
    if "status" in fields and fields["status"] not in VALID_STATUS:
        raise CRMError(f"Invalid status {fields['status']!r}")
    if fields.get("care_type") and fields["care_type"] not in VALID_CARE_TYPES:
        raise CRMError(f"Invalid care_type {fields['care_type']!r}")


class CRMClient:
    def __init__(self, base_url: str, token: str, timeout: float = 30.0):
        if not token:
            raise CRMError("CRM_API_TOKEN is not set")
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {token}"})
        self.timeout = timeout

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{self.base_url}{path}"
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = self.session.request(method, url, timeout=self.timeout, **kwargs)
            except requests.RequestException as exc:  # network blip: retry
                last_exc = exc
                time.sleep(1.5 * (attempt + 1))
                continue
            if resp.status_code >= 500 or resp.status_code == 429:
                last_exc = CRMError(f"{method} {path} -> {resp.status_code}: {resp.text[:300]}")
                time.sleep(1.5 * (attempt + 1))
                continue
            if resp.status_code >= 400:
                raise CRMError(f"{method} {path} -> {resp.status_code}: {resp.text[:500]}")
            return resp.json()
        raise CRMError(str(last_exc))

    def _paginate(self, path: str, params: dict[str, Any] | None = None) -> list[dict]:
        params = dict(params or {})
        params["page_size"] = 100
        page, out = 1, []
        while True:
            params["page"] = page
            body = self._request("GET", path, params=params)
            data = body.get("data", [])
            out.extend(data)
            if not data or len(out) >= body.get("total", 0):
                return out
            page += 1

    # Accounts
    def list_accounts(self, **filters: Any) -> list[dict]:
        return self._paginate("/accounts", filters)

    def get_account(self, account_id: str) -> dict:
        return self._request("GET", f"/accounts/{account_id}")

    def update_account(self, account_id: str, fields: dict[str, Any]) -> dict:
        bad = set(fields) - MUTABLE_FIELDS
        if bad:
            raise CRMError(f"Refusing to PATCH non-mutable fields: {sorted(bad)}")
        validate_fields(fields)
        return self._request("PATCH", f"/accounts/{account_id}", json=fields)

    def create_account(self, fields: dict[str, Any]) -> dict:
        validate_fields(fields)
        return self._request("POST", "/accounts", json=fields)

    # Contacts
    def list_contacts(self, **filters: Any) -> list[dict]:
        return self._paginate("/contacts", filters)
