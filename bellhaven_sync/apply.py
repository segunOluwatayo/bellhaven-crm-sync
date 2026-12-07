"""Write an approved proposal back to the CRM.

Safety rules:
* Only called from an explicit reviewer approval (review app or `approve` CLI).
* Re-reads the account first and refuses if any field we are about to change no
  longer has the value the reviewer saw (someone else edited it) -> 'failed', re-run.
* Re-checks the billing SOP at write time, so a reparent can never land on an
  account that has since picked up revenue + AR.
* Multi-step writes (CHOW: create, then link) persist the created id right away,
  so a retry after a crash links the same new account instead of creating another.
"""
from __future__ import annotations

from typing import Any

from .crm import CRMClient, CRMError
from .matcher import _billing_locked
from .store import Store


class ApplyError(RuntimeError):
    pass


def _created_id(resp: dict) -> str:
    new_id = resp.get("account_id") or resp.get("id") or (resp.get("data") or {}).get("account_id")
    if not new_id:
        raise ApplyError(f"Create succeeded but no account id in response: {resp}")
    return new_id


def _append_note(current: str, line: str) -> str:
    current = (current or "").rstrip()
    if line and line in current:
        return current
    return f"{current}\n{line}".strip() if line else current


def _check_unchanged(acc: dict, before: dict) -> None:
    drift = {k: (v, acc.get(k, "")) for k, v in before.items() if (acc.get(k) or "") != (v or "")}
    if drift:
        detail = "; ".join(f"{k}: expected {v[0]!r}, now {v[1]!r}" for k, v in drift.items())
        raise ApplyError(f"CRM changed since this proposal was generated ({detail}). Re-run the pipeline.")


def _find_existing(crm: CRMClient, create: dict) -> dict | None:
    """Guard against double-creating: an account under the same parent at the same street + zip."""
    from .normalize import norm_street, norm_zip
    for a in crm.list_accounts(parent_id=create["parent_id"], zip=create["billing_zip"]):
        if norm_street(a.get("billing_street", "")) == norm_street(create["billing_street"]) \
                and norm_zip(a.get("billing_zip", "")) == norm_zip(create["billing_zip"]) \
                and not a.get("duplicate_of_account"):
            return a
    return None


def apply_proposal(crm: CRMClient, store: Store, p: dict, reviewer: str = "", reviewer_note: str = "") -> dict[str, Any]:
    fp, kind = p["fingerprint"], p["kind"]
    result: dict[str, Any] = dict(p.get("result") or {})
    try:
        if kind == "create_account":
            existing = _find_existing(crm, p["create_fields"])
            if existing:
                raise ApplyError(f"An account already exists at this address under the parent: "
                                 f"{existing['name']} ({existing['account_id']}). Re-run the pipeline.")
            created = crm.create_account({k: v for k, v in p["create_fields"].items() if v != ""})
            result = {"created_account_id": _created_id(created), "account": created}

        elif kind == "chow":
            old = crm.get_account(p["account_id"])
            _check_unchanged(old, p["before"])
            if not _billing_locked(old):
                raise ApplyError("Account no longer has revenue AND outstanding AR; the SOP now says re-parent "
                                 "directly. Re-run the pipeline to get the correct proposal.")
            new_id = result.get("created_account_id")
            if not new_id:
                existing = _find_existing(crm, p["create_fields"])
                if existing:
                    new_id = existing["account_id"]
                    result["reused_existing_account"] = True
                else:
                    created = crm.create_account({k: v for k, v in p["create_fields"].items() if v != ""})
                    new_id = _created_id(created)
                result["created_account_id"] = new_id
                store.save_partial_result(fp, result)  # crash-safe: never create twice
            # Leave the old account exactly as it is; only set the CHOW pointer.
            result["old_account"] = crm.update_account(p["account_id"], {"chow_current_account": new_id})

        elif kind in ("reparent", "update_fields", "mark_duplicate", "departed"):
            acc = crm.get_account(p["account_id"])
            _check_unchanged(acc, p["before"])
            if kind == "reparent" and _billing_locked(acc):
                raise ApplyError("Account now has revenue AND outstanding AR; per SOP it must go through CHOW, "
                                 "not a direct re-parent. Re-run the pipeline.")
            fields = dict(p["changes"])
            if p.get("note_append"):
                fields["note"] = _append_note(acc.get("note", ""), p["note_append"])
            result = {"account": crm.update_account(p["account_id"], fields), "sent": fields}
        else:
            raise ApplyError(f"Unknown proposal kind {kind}")
    except (ApplyError, CRMError) as exc:
        store.set_status(fp, "failed", reviewer=reviewer, reviewer_note=reviewer_note, result=result or None, error=str(exc))
        raise
    store.set_status(fp, "applied", reviewer=reviewer, reviewer_note=reviewer_note, result=result)
    return result
