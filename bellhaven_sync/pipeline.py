"""Daily pipeline: scrape -> read CRM -> match -> queue proposals. Never writes to the CRM."""
from __future__ import annotations

import logging

from .config import Settings, get_settings
from .crm import CRMClient
from .matcher import build_proposals
from .scraper import scrape
from .store import Store

log = logging.getLogger("bellhaven_sync")


class PipelineError(RuntimeError):
    pass


def find_parent_id(accounts: list[dict], parent_name: str) -> str:
    hits = [a for a in accounts if a.get("name", "").strip().lower() == parent_name.strip().lower()]
    if len(hits) != 1:
        raise PipelineError(f"Expected exactly one parent account named {parent_name!r}, found {len(hits)}")
    return hits[0]["account_id"]


def run(settings: Settings | None = None, min_locations: int = 5) -> dict:
    settings = settings or get_settings()
    store = Store(settings.db_path)
    crm = CRMClient(settings.crm_base_url, settings.api_token)
    run_id = store.start_run()

    log.info("Scraping %s", settings.website_url)
    locations, crawl = scrape(settings.website_url)
    # Safety valve: if the site is down or its markup changed, we would otherwise
    # flag every Bellhaven account as "no longer on the website".
    if len(locations) < min_locations:
        raise PipelineError(f"Only {len(locations)} locations scraped (min {min_locations}); aborting without changes.")
    if crawl.get("advertised_count") and crawl["advertised_count"] != len(locations):
        log.warning("Website advertises %s communities but %s were found", crawl["advertised_count"], len(locations))

    accounts = crm.list_accounts()
    contacts = crm.list_contacts()
    parent_id = find_parent_id(accounts, settings.parent_account_name)
    loc_dicts = [l.to_dict() for l in locations]

    result = build_proposals(loc_dicts, accounts, contacts, parent_id)
    counts = store.upsert_proposals(run_id, result.proposals)
    store.save_run_snapshot(run_id, result.location_status, loc_dicts, result.account_status)

    by_class: dict[str, int] = {}
    for row in result.location_status + result.account_status:
        by_class[row["classification"]] = by_class.get(row["classification"], 0) + 1
    stats = {
        "crawl": crawl, "accounts": len(accounts), "contacts": len(contacts), "parent_id": parent_id,
        "classification": by_class, "proposals_generated": len(result.proposals), "queue": counts,
    }
    store.finish_run(run_id, stats)
    log.info("Run %s done: %s", run_id, stats)
    return {"run_id": run_id, **stats}
