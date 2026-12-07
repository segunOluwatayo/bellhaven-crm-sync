"""Match website locations to CRM accounts and turn the differences into proposals.

The matcher is a pure function of (website locations, CRM accounts, CRM contacts),
so it is easy to test and re-run. It never writes anything; it only returns
proposals that a human approves or rejects in the review app.

Proposal kinds
--------------
update_fields   survivor account has an outdated name / address / care type
reparent        survivor sits under the wrong parent and has no billing lock -> move it
chow            survivor sits under the wrong parent but has revenue AND open AR
                -> create a new account under Bellhaven, point old.chow_current_account at it
mark_duplicate  a second CRM account for the same facility -> duplicate_of + Inactive
create_account  website location with no CRM account
departed        account under Bellhaven that is no longer on the website
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from . import normalize as N

NOTE_TAG = "bellhaven-sync"


@dataclass
class Signals:
    account: dict
    state_eq: bool
    city_eq: bool
    zip_eq: bool
    street_eq: bool
    street_fuzzy: bool
    name_sim: float
    phone_eq: bool
    admin_contact: bool
    distinct_overlap: set[str]

    @property
    def address_match(self) -> bool:
        return self.state_eq and (self.city_eq or self.zip_eq) and (self.street_eq or self.street_fuzzy)

    @property
    def name_city_match(self) -> bool:
        return (
            self.state_eq and self.city_eq
            and (self.name_sim >= 0.9 or (self.name_sim >= 0.7 and (self.phone_eq or self.admin_contact)))
        )

    @property
    def score(self) -> float:
        return (
            (3 if self.address_match else 0) + (2 if self.name_city_match else 0)
            + self.name_sim + (0.5 if self.phone_eq else 0) + (0.5 if self.admin_contact else 0)
        )


@dataclass
class MatchResult:
    proposals: list[dict] = field(default_factory=list)
    location_status: list[dict] = field(default_factory=list)  # one row per website location
    account_status: list[dict] = field(default_factory=list)   # accounts not tied to a location


def _fingerprint(kind: str, account_id: str, slug: str, payload: dict) -> str:
    raw = json.dumps([kind, account_id, slug, payload], sort_keys=True)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _is_parent_account(acc: dict, parent_ids: set[str]) -> bool:
    return acc["account_id"] in parent_ids or acc.get("name", "").endswith("(Parent Account)")


def _billing_locked(acc: dict) -> bool:
    """SOP: revenue history AND outstanding AR > 0 -> preserve the old account."""
    return float(acc.get("lifetime_revenue") or 0) > 0 and float(acc.get("outstanding_ar") or 0) > 0


def _signals(loc: dict, acc: dict, contacts_by_acc: dict[str, list[dict]]) -> Signals:
    admin = (loc.get("administrator") or "").strip().lower()
    contact_names = {c["name"].strip().lower() for c in contacts_by_acc.get(acc["account_id"], []) if c.get("is_active", True)}
    loc_street, acc_street = loc.get("street", ""), acc.get("billing_street", "")
    street_eq = bool(acc_street) and N.norm_street(loc_street) == N.norm_street(acc_street)
    street_fuzzy = (
        not street_eq and bool(N.house_number(acc_street))
        and N.house_number(loc_street) == N.house_number(acc_street)
        and N.street_similarity(loc_street, acc_street) >= 0.75
    )
    return Signals(
        account=acc,
        state_eq=(loc.get("state", "").upper() == (acc.get("billing_state") or "").upper()),
        city_eq=N.norm_city(loc.get("city", "")) == N.norm_city(acc.get("billing_city", "")),
        zip_eq=N.norm_zip(loc.get("zip", "")) == N.norm_zip(acc.get("billing_zip", "")) != "",
        street_eq=street_eq,
        street_fuzzy=street_fuzzy,
        name_sim=round(N.name_similarity(loc.get("name", ""), acc.get("name", "")), 3),
        phone_eq=N.norm_phone(loc.get("phone", "")) == N.norm_phone(acc.get("phone", "")) != "",
        admin_contact=bool(admin) and admin in contact_names,
        distinct_overlap=N.distinctive_tokens(loc.get("name", "")) & N.distinctive_tokens(acc.get("name", "")),
    )


def _acc_summary(acc: dict) -> dict:
    keys = ["account_id", "name", "parent_id", "parent_name", "billing_street", "billing_city",
            "billing_state", "billing_zip", "care_type", "status", "phone", "lifetime_revenue",
            "outstanding_ar", "chow_current_account", "duplicate_of_account", "note"]
    return {k: acc.get(k) for k in keys}


def _evidence_rows(loc: dict, s: Signals, n_contacts: int) -> list[dict]:
    acc = s.account
    mapped = N.map_care_offerings(loc.get("care_offerings", []))
    return [
        {"field": "Name", "website": loc["name"], "crm": acc["name"],
         "ok": s.name_sim >= 0.95, "detail": f"similarity {s.name_sim:.2f}"},
        {"field": "Street", "website": loc["street"], "crm": acc.get("billing_street", ""),
         "ok": s.street_eq or s.street_fuzzy,
         "detail": "exact after normalisation" if s.street_eq else ("fuzzy (same house number)" if s.street_fuzzy else "different")},
        {"field": "City / State", "website": f"{loc['city']}, {loc['state']}",
         "crm": f"{acc.get('billing_city', '')}, {acc.get('billing_state', '')}", "ok": s.city_eq and s.state_eq},
        {"field": "Zip", "website": loc["zip"], "crm": acc.get("billing_zip", ""), "ok": s.zip_eq},
        {"field": "Care", "website": "; ".join(loc.get("care_offerings", [])) + (f"  (-> {', '.join(mapped)})" if mapped else ""),
         "crm": acc.get("care_type", ""), "ok": (acc.get("care_type") in mapped) if mapped else None},
        {"field": "Phone", "website": loc.get("phone", ""), "crm": acc.get("phone", ""), "ok": s.phone_eq,
         "detail": "supporting signal only (not synced)"},
        {"field": "Administrator", "website": loc.get("administrator", ""),
         "crm": "is an active contact on this account" if s.admin_contact else f"not among {n_contacts} contact(s)",
         "ok": s.admin_contact if n_contacts else None},
        {"field": "Parent", "website": "Bellhaven Senior Living", "crm": acc.get("parent_name") or "(none)", "ok": None},
        {"field": "Billing", "website": "",
         "crm": f"lifetime revenue ${float(acc.get('lifetime_revenue') or 0):,.0f} · outstanding AR ${float(acc.get('outstanding_ar') or 0):,.0f}",
         "ok": None},
    ]


def build_proposals(
    locations: list[dict],
    accounts: list[dict],
    contacts: list[dict],
    parent_id: str,
    today: str | None = None,
) -> MatchResult:
    today = today or date.today().isoformat()
    tag = f"[{NOTE_TAG} {today}]"
    result = MatchResult()

    by_id = {a["account_id"]: a for a in accounts}
    parent_ids = {a["parent_id"] for a in accounts if a.get("parent_id")}
    parent_name = by_id.get(parent_id, {}).get("name", "Bellhaven Senior Living (Parent Account)")
    contacts_by_acc: dict[str, list[dict]] = {}
    for c in contacts:
        contacts_by_acc.setdefault(c.get("account_id", ""), []).append(c)

    # Accounts that represent a live facility. Accounts already resolved as a
    # duplicate or superseded by a CHOW are history and must not be matched again.
    candidates = [
        a for a in accounts
        if not _is_parent_account(a, parent_ids)
        and not a.get("duplicate_of_account")
        and not a.get("chow_current_account")
    ]

    # 1. Score every (location, account) pair.
    sigs: dict[str, list[Signals]] = {}
    for loc in locations:
        sigs[loc["slug"]] = [_signals(loc, a, contacts_by_acc) for a in candidates]

    # 2. Assign each account to at most one location (its best match).
    best_loc_for_acc: dict[str, tuple[float, str]] = {}
    for slug, lst in sigs.items():
        for s in lst:
            if s.address_match or s.name_city_match:
                aid = s.account["account_id"]
                if aid not in best_loc_for_acc or s.score > best_loc_for_acc[aid][0]:
                    best_loc_for_acc[aid] = (s.score, slug)

    matched_account_ids: set[str] = set()

    def add(kind: str, *, account_id: str = "", slug: str = "", title: str, summary: str,
            confidence: str, changes: dict | None = None, before: dict | None = None,
            create: dict | None = None, note_append: str = "", evidence: dict, fp_payload: dict) -> None:
        result.proposals.append({
            "fingerprint": _fingerprint(kind, account_id, slug, fp_payload),
            "kind": kind, "account_id": account_id, "location_slug": slug,
            "title": title, "summary": summary, "confidence": confidence,
            "changes": changes or {}, "before": before or {}, "create": create or {},
            "note_append": note_append, "evidence": evidence,
        })

    for loc in locations:
        slug = loc["slug"]
        lst = sigs[slug]
        matched = sorted(
            [s for s in lst if (s.address_match or s.name_city_match)
             and best_loc_for_acc.get(s.account["account_id"], (0, ""))[1] == slug],
            key=lambda s: -s.score,
        )
        mapped_care = N.map_care_offerings(loc.get("care_offerings", []))
        loc_ev = {"location": loc}
        status_row = {"slug": slug, "name": loc["name"], "city": loc["city"], "state": loc["state"],
                      "classification": "", "account_ids": [], "survivor_id": "", "proposal_kinds": []}
        n_before = len(result.proposals)

        if not matched:
            near = [s for s in lst if s.state_eq and s.city_eq and s.distinct_overlap]
            collisions = [s for s in lst if s.name_sim >= 0.9 and not (s.state_eq and s.city_eq)]
            notes = ["No CRM account shares this street address, and none has the same name in the same city."]
            for s in near:
                a = s.account
                notes.append(
                    f"Possible related account NOT auto-matched: '{a['name']}' ({a['account_id']}) at "
                    f"{a.get('billing_street')}, {a.get('billing_city')} under {a.get('parent_name') or 'no parent'} — "
                    f"shares '{' '.join(sorted(s.distinct_overlap))}' in the name and the city, but the street address differs. "
                    "Reject this proposal if a reviewer confirms they are the same facility.")
            for s in collisions:
                a = s.account
                notes.append(
                    f"Name collision ignored: '{a['name']}' ({a['account_id']}) is in "
                    f"{a.get('billing_city')}, {a.get('billing_state')} — a different facility.")
            create = {
                "name": loc["name"], "parent_id": parent_id, "status": "Active",
                "billing_street": loc["street"], "billing_city": loc["city"],
                "billing_state": loc["state"], "billing_zip": loc["zip"],
                "care_type": mapped_care[0] if mapped_care else "",
                "phone": loc.get("phone", ""),
                "note": f"{tag} Created from Bellhaven website ({loc['url']}).",
            }
            add("create_account", slug=slug,
                title=f"Create account: {loc['name']}",
                summary=f"{loc['name']} ({loc['city']}, {loc['state']}) is on the Bellhaven website but has no CRM account.",
                confidence="medium" if near else "high",
                create=create,
                evidence={**loc_ev, "notes": notes,
                          "candidates": [{"account": _acc_summary(s.account), "rows": _evidence_rows(loc, s, len(contacts_by_acc.get(s.account['account_id'], [])))} for s in near + collisions]},
                fp_payload={"name": loc["name"], "street": N.norm_street(loc["street"]), "zip": loc["zip"]})
            status_row["classification"] = "new_location"
        else:
            # Pick the surviving account when several CRM rows describe this facility.
            def survivor_key(s: Signals):
                a = s.account
                return (
                    float(a.get("lifetime_revenue") or 0) > 0 or float(a.get("outstanding_ar") or 0) > 0,
                    a.get("parent_id") == parent_id,
                    s.admin_contact,
                    a.get("status") == "Active",
                    len(contacts_by_acc.get(a["account_id"], [])),
                    s.street_eq,
                    s.phone_eq,
                    s.name_sim,
                )
            ordered = sorted(matched, key=lambda s: (survivor_key(s), [-ord(c) for c in s.account["account_id"]]), reverse=True)
            surv = ordered[0]
            sacc = surv.account
            status_row["account_ids"] = [s.account["account_id"] for s in ordered]
            status_row["survivor_id"] = sacc["account_id"]
            matched_account_ids.update(status_row["account_ids"])
            surv_rows = _evidence_rows(loc, surv, len(contacts_by_acc.get(sacc["account_id"], [])))
            why = [
                f"Matched on {'street address' if surv.address_match else 'name + city (street on file differs)'}.",
            ]

            # 2a. duplicates
            for s in ordered[1:]:
                a = s.account
                reasons = [f"Same facility as {sacc['name']} ({sacc['account_id']}): "
                           f"{'same street address' if s.address_match else 'same name and city'}."]
                reasons.append(
                    "Survivor chosen by: billing history > already under Bellhaven > administrator is a contact > "
                    "Active > more contacts > exact address > phone > name similarity.")
                if float(a.get("lifetime_revenue") or 0) > 0 or float(a.get("outstanding_ar") or 0) > 0:
                    reasons.append("WARNING: this losing copy has billing history; check with billing before approving.")
                changes = {"duplicate_of_account": sacc["account_id"], "status": "Inactive"}
                add("mark_duplicate", account_id=a["account_id"], slug=slug,
                    title=f"Mark duplicate: {a['name']} → {sacc['name']}",
                    summary=f"'{a['name']}' ({a.get('parent_name') or 'no parent'}) duplicates the surviving account "
                            f"'{sacc['name']}' for {loc['name']}.",
                    confidence="high" if s.address_match else "medium",
                    changes=changes, before={k: a.get(k, "") for k in changes},
                    note_append=f"{tag} Duplicate of {sacc['account_id']} ({sacc['name']}); same facility as {loc['name']} on the Bellhaven website.",
                    evidence={**loc_ev, "account": _acc_summary(a), "survivor": _acc_summary(sacc),
                              "rows": _evidence_rows(loc, s, len(contacts_by_acc.get(a['account_id'], []))), "notes": reasons},
                    fp_payload=changes)

            # 2b. wrong parent
            moved_via_chow = False
            if sacc.get("parent_id") != parent_id:
                old_parent = sacc.get("parent_name") or "no parent"
                if _billing_locked(sacc):
                    moved_via_chow = True
                    create = {
                        "name": loc["name"], "parent_id": parent_id, "status": "Active",
                        "billing_street": loc["street"], "billing_city": loc["city"],
                        "billing_state": loc["state"], "billing_zip": loc["zip"],
                        "care_type": mapped_care[0] if mapped_care else sacc.get("care_type", ""),
                        "phone": loc.get("phone", ""),
                        "note": f"{tag} CHOW: replaces {sacc['account_id']} (formerly under {old_parent}); "
                                f"old account preserved for billing.",
                    }
                    add("chow", account_id=sacc["account_id"], slug=slug,
                        title=f"Change of ownership: {loc['name']} → new account under Bellhaven",
                        summary=f"'{sacc['name']}' is under {old_parent} but the facility is now Bellhaven's. It has revenue history "
                                f"AND outstanding AR, so per SOP the old account is left untouched, a new account is created under "
                                f"Bellhaven, and old.chow_current_account points to it.",
                        confidence="high" if surv.address_match else "medium",
                        create=create, changes={"chow_current_account": "<new account id>"},
                        before={"chow_current_account": sacc.get("chow_current_account", "")},
                        evidence={**loc_ev, "account": _acc_summary(sacc), "rows": surv_rows,
                                  "notes": why + [f"Billing lock: revenue ${float(sacc['lifetime_revenue']):,.0f} > 0 and AR ${float(sacc['outstanding_ar']):,.0f} > 0."]},
                        fp_payload={"parent_id": parent_id, "slug": slug})
                else:
                    changes = {"parent_id": parent_id}
                    add("reparent", account_id=sacc["account_id"], slug=slug,
                        title=f"Re-parent: {sacc['name']} → Bellhaven",
                        summary=f"'{sacc['name']}' is under {old_parent}; the Bellhaven website lists it as {loc['name']}. "
                                f"No billing lock (revenue ${float(sacc.get('lifetime_revenue') or 0):,.0f}, AR ${float(sacc.get('outstanding_ar') or 0):,.0f}), "
                                "so the existing account is moved directly.",
                        confidence="high" if surv.address_match else "medium",
                        changes=changes, before={"parent_id": sacc.get("parent_id", "")},
                        note_append=f"{tag} Re-parented from {old_parent} to Bellhaven Senior Living (listed on Bellhaven website as {loc['name']}).",
                        evidence={**loc_ev, "account": _acc_summary(sacc), "rows": surv_rows, "notes": why},
                        fp_payload=changes)

            # 2c. field fixes on the surviving account (skipped when the facility moves via CHOW:
            # the new account is created with website values and the old one stays as-is).
            if not moved_via_chow:
                changes: dict[str, Any] = {}
                reasons: list[str] = []
                if sacc.get("name", "").strip() != loc["name"].strip():
                    changes["name"] = loc["name"]
                    reasons.append(f"Name differs from the website (similarity {surv.name_sim:.2f}) — rebrand or outdated name.")
                acc_street = sacc.get("billing_street", "")
                if N.norm_street(acc_street) != N.norm_street(loc["street"]):
                    changes["billing_street"] = loc["street"]
                    reasons.append("Street on file is a PO Box; website lists the physical address."
                                   if N.is_po_box(acc_street) else "Street on file differs from the website.")
                if N.norm_city(sacc.get("billing_city", "")) != N.norm_city(loc["city"]):
                    changes["billing_city"] = loc["city"]
                    reasons.append("City differs from the website.")
                if (sacc.get("billing_state") or "").upper() != loc["state"]:
                    changes["billing_state"] = loc["state"]
                    reasons.append("State differs from the website.")
                if N.norm_zip(sacc.get("billing_zip", "")) != N.norm_zip(loc["zip"]):
                    changes["billing_zip"] = loc["zip"]
                    reasons.append(f"Zip {sacc.get('billing_zip')} differs from the website's {loc['zip']}.")
                if mapped_care and sacc.get("care_type") not in mapped_care:
                    changes["care_type"] = mapped_care[0]
                    reasons.append(f"Care type '{sacc.get('care_type')}' is not among the website's offerings.")
                if changes:
                    add("update_fields", account_id=sacc["account_id"], slug=slug,
                        title=f"Update {', '.join(k.replace('billing_', '') for k in changes)}: {sacc['name']}",
                        summary=f"Bring '{sacc['name']}' in line with the website listing for {loc['name']}.",
                        confidence="high" if surv.address_match and (surv.name_sim >= 0.6 or surv.phone_eq or surv.admin_contact) else "medium",
                        changes=changes, before={k: sacc.get(k, "") for k in changes},
                        evidence={**loc_ev, "account": _acc_summary(sacc), "rows": surv_rows, "notes": why + reasons},
                        fp_payload=changes)

            new = result.proposals[n_before:]
            status_row["classification"] = "match_needs_fix" if new else "confident_match"

        status_row["proposal_kinds"] = sorted({p["kind"] for p in result.proposals[n_before:]})
        result.location_status.append(status_row)

    # 3. Accounts under Bellhaven that are not on the website any more.
    for a in candidates:
        if a.get("parent_id") != parent_id or a["account_id"] in matched_account_ids:
            continue
        if a.get("status") == "Inactive":
            continue
        # Is there another live account at the same address under a different owner?
        succ = []
        for b in candidates:
            if b["account_id"] == a["account_id"] or b.get("parent_id") in ("", None, parent_id):
                continue
            pseudo_loc = {"name": a["name"], "street": a.get("billing_street", ""), "city": a.get("billing_city", ""),
                          "state": a.get("billing_state", ""), "zip": a.get("billing_zip", ""), "phone": "", "administrator": ""}
            s = _signals(pseudo_loc, b, contacts_by_acc)
            if s.address_match:
                succ.append(b)
        row = {"account_id": a["account_id"], "name": a["name"], "classification": "not_on_website", "proposal_kinds": [],
               "successor_id": succ[0]["account_id"] if succ else ""}
        result.account_status.append(row)
        base_notes = [f"Account is under Bellhaven but no community on the Bellhaven website matches it by address or by name + city "
                      f"(checked all {len(locations)} scraped communities)."]
        if succ:
            b = succ[0]
            base_notes.append(f"Another account exists at the same address under {b.get('parent_name')}: "
                              f"'{b['name']}' ({b['account_id']}) — the facility appears to have been sold.")
            if _billing_locked(a):
                changes = {"chow_current_account": b["account_id"]}
                add("departed", account_id=a["account_id"],
                    title=f"Sold: {a['name']} → {b['name']} ({b.get('parent_name')})",
                    summary=f"'{a['name']}' has revenue AND outstanding AR, so per SOP it is left exactly as is and "
                            f"chow_current_account points at the new owner's existing account '{b['name']}' "
                            "(no new account needed — one already exists).",
                    confidence="high", changes=changes, before={"chow_current_account": a.get("chow_current_account", "")},
                    evidence={"account": _acc_summary(a), "successor": _acc_summary(b), "notes": base_notes + [
                        f"Billing lock: revenue ${float(a['lifetime_revenue']):,.0f} and AR ${float(a['outstanding_ar']):,.0f}."]},
                    fp_payload=changes)
            else:
                changes = {"duplicate_of_account": b["account_id"], "status": "Inactive"}
                add("departed", account_id=a["account_id"],
                    title=f"Sold: {a['name']} → duplicate of {b['name']}",
                    summary=f"'{a['name']}' has no billing lock; the new owner's account '{b['name']}' already represents the "
                            "facility, so this copy is marked as its duplicate and Inactive.",
                    confidence="medium", changes=changes, before={k: a.get(k, "") for k in changes},
                    note_append=f"{tag} No longer on the Bellhaven website; facility now under {b.get('parent_name')} as {b['account_id']}.",
                    evidence={"account": _acc_summary(a), "successor": _acc_summary(b), "notes": base_notes},
                    fp_payload=changes)
        else:
            if a.get("status") == "Needs Review":
                continue
            changes = {"status": "Needs Review"}
            add("departed", account_id=a["account_id"],
                title=f"Not on website: {a['name']}",
                summary=f"'{a['name']}' ({a.get('billing_city')}, {a.get('billing_state')}) is under Bellhaven but is no longer "
                        "listed on the Bellhaven website, and no other CRM account shows a new owner. Flag it for a human "
                        "(status Needs Review + note) rather than guess a new parent or deactivate a possibly-live facility.",
                confidence="medium", changes=changes, before={"status": a.get("status", "")},
                note_append=f"{tag} Not listed on the Bellhaven website; ownership unconfirmed — verify new owner or closure.",
                evidence={"account": _acc_summary(a), "notes": base_notes + [
                    f"Billing: revenue ${float(a.get('lifetime_revenue') or 0):,.0f}, AR ${float(a.get('outstanding_ar') or 0):,.0f}."]},
                fp_payload=changes)
        row["proposal_kinds"] = [result.proposals[-1]["kind"]] if result.proposals and result.proposals[-1]["account_id"] == a["account_id"] else []

    return result
