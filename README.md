# Bellhaven CRM Sync

Keeps the CRM's picture of **which facilities Bellhaven Senior Living owns** in line with Bellhaven's public website.
Every day it scrapes the website, matches each community to a CRM account, and queues proposed fixes. A human reviews each
proposal with its evidence in a small local app. **Nothing is written to the CRM until a reviewer approves it.**

```
website ──scrape──► locations ─┐
                               ├─► matcher ──► proposals (SQLite queue) ──► review app ──approve──► CRM API
CRM API ──read────► accounts  ─┘                       ▲                          │
                    contacts                           └── decisions remembered ◄─┘
```

## Quick start

```bash
python -m venv .venv && .venv/Scripts/activate      # (source .venv/bin/activate on macOS/Linux)
pip install -r requirements.txt
cp .env.example .env                                 # set CRM_API_TOKEN (and optionally CRM_BROWSER_ACCOUNT_URL)

python -m bellhaven_sync run       # scrape + match + queue proposals (read-only on the CRM)
python -m bellhaven_sync serve     # review app at http://127.0.0.1:5000
python -m bellhaven_sync status    # queue summary in the terminal
python -m pytest -q                # 18 tests: matcher scenarios, SOP, idempotency, apply safety
```

## Layout

| File | What it does |
|---|---|
| `bellhaven_sync/scraper.py` | Crawls the website and parses each community page (name, street, city, state, zip, care offerings, plus administrator and phone, which are used as evidence only) |
| `bellhaven_sync/normalize.py` | Normalizes addresses, names and phones; maps website care offerings to the CRM picklist |
| `bellhaven_sync/matcher.py` | Pure function: (locations, accounts, contacts) → classifications + proposals |
| `bellhaven_sync/store.py` | SQLite queue, run snapshots and audit log; fingerprints that make re-runs idempotent |
| `bellhaven_sync/apply.py` | Writes an approved proposal back to the CRM, with safety re-checks |
| `bellhaven_sync/web.py` + `templates/` | Flask review app: queue, evidence, approve/reject, locations overview, audit log |
| `.github/workflows/daily-sync.yml`, `deploy/crontab` | Daily schedule (either one works) |

## How it works

### 1. Scraping: crawl the whole site, not only the directory
The homepage says Bellhaven runs **35** communities, but the paginated directory lists **34**. The newest community,
*Bellhaven Meadows of Findlay*, is linked only from a homepage banner. The scraper therefore crawls every same-site link
breadth-first. It treats any `/communities/<slug>` page that has a detail block as a location, and it records where each
location was found. A run summary compares the count found with the homepage's advertised count. If fewer than 5
locations are found (site down or markup changed), the run aborts. Without that guard, a broken page would flag every
Bellhaven account as "no longer on the website".

### 2. Matching
Every website location is scored against every live CRM account, across all parents, not only Bellhaven's.

* **Address match (strong):** the normalized street is the same (`Pike`/`Pk`, `Northwest`/`NW`, `Road West`/`Rd W`, …),
  or it has the same house number and a ≥ 0.75 similar street. The state must match, and the city or zip must match.
* **Name + city match:** the same state and city, and a name similarity ≥ 0.9. A ≥ 0.7 similarity also counts when the
  phone or the administrator corroborates it. This catches an account whose street on file is wrong (Ashtabula has a
  PO Box).
* **Never on name alone.** CRM "Amberly Manor" is in Colorado Springs, CO; the website's Amberly Manor is in Hudson, OH.
  Those are different facilities. "Bellhaven of Carlisle" (PA) is not "Bellhaven of New Carlisle" (OH).
* **Supporting signals:** phone match, and whether the website's administrator is an active CRM contact on the account.
* Accounts already resolved (`duplicate_of_account` or `chow_current_account` set) count as history and are never
  matched again. Parent accounts are excluded.

When several accounts match one location, one survives and the rest become duplicates. The survivor is chosen by:
billing history > already under Bellhaven > administrator is a contact > Active > more contacts > exact address > phone >
name similarity > account id. The order is deterministic and is shown on each card.

### 3. Classification and proposals

| Situation | Proposal | Write on approval |
|---|---|---|
| Confident match, nothing differs | none | none |
| Outdated name / street / zip / care type | `update_fields` | PATCH those fields on the survivor |
| Wrong parent, **no** billing lock | `reparent` | PATCH `parent_id` → Bellhaven, append note |
| Wrong parent, revenue **and** AR > 0 | `chow` | POST new account under Bellhaven (website data), then PATCH **only** `chow_current_account` on the old one |
| Extra CRM copy of the same facility | `mark_duplicate` | `duplicate_of_account` = survivor, `status` = Inactive, append note |
| On the website, no CRM account | `create_account` | POST new account under Bellhaven |
| Under Bellhaven, not on the website | `departed` | see below |

Each change is its own proposal, so a reviewer can, for example, approve a re-parent and reject a rename.

**Billing SOP.** `lifetime_revenue > 0 AND outstanding_ar > 0` means the account is billing-locked. A locked account
that must move parents goes through CHOW. The old account is otherwise left exactly as it is: no note, no status change.
The SOP is checked again at write time, so a `reparent` can never land on an account that has since picked up revenue and
AR.

**Not on the website.** The matcher looks for another live account at the same address under a different owner.
* **Successor found and the account is billing-locked:** set `chow_current_account` on it, pointing at the new owner's
  existing account. Nothing else changes. Creating another account would only produce a duplicate. (Sandusky → Millstone.)
* **Successor found, no billing lock:** mark the account as a duplicate of the successor and set it Inactive.
* **No successor:** set `status = Needs Review` and add a note. The parent is left alone. Leaving the website doesn't
  tell us who the new owner is, or whether the facility closed. Guessing a parent, or deactivating an account that may
  still be live, is worse than flagging it for a human.

## What it found in the sandbox (run of 7 Dec 2026)

35 website locations, 121 CRM accounts → 12 confident matches, 19 matches needing a fix, 4 new locations, 3 Bellhaven
accounts not on the website, **31 proposals**.

* **Acquisitions (re-parent):** Bellhaven Crossings of Lima (Harborview; revenue but no AR → direct move),
  Cedar Trail of Zanesville (also renamed), Bellhaven Meadows of Findlay (no parent at all), and the Kettering survivor.
* **CHOW:** Bellhaven of Marietta ($51,250 revenue / $3,800 AR) and Bellhaven of Tiffin ($84,000 / $12,400), both under
  Cedar Trail.
* **Sold:** Bellhaven of Sandusky ($130,000 / $5,200 AR) is no longer on the website, and *Millstone Care of Sandusky*
  exists at the same address → CHOW pointer to the Millstone account.
* **Duplicates (7):** 3 accounts at 750 Stewart Rd, Monroe; 3 at 3313 Wilmington Pike, Kettering; pairs at Port Clinton,
  Erie (Harborview copies) and Owosso (the survivor is the one whose contact is the website's administrator).
* **Rebrands / outdated names (9):** Riverbend Manor Care Center → Bellhaven of Chagrin Falls, Sunny Acres Retirement
  Home → Bellhaven Willow Creek, Chesterton Senior Commons → Bellhaven of Chesterton, Ashland, Grove City, Dayton,
  Sycamore Ridge, …
* **Data fixes:** Portsmouth zip 45626 → 45662; Ashtabula street "PO Box 517" → 3156 W Prospect Rd.
* **New accounts:** Batavia, Carlisle, Amberly Manor (Hudson, OH), Bellhaven at Union Square.
* **Needs Review:** Bellhaven Care Center of Alliance, Bellhaven of Coldwater. No website listing and no evidence of a new owner.

### Judgment calls
* **Bellhaven at Union Square** (118 Union Square Dr, New Albany). CRM has *Union Square Senior Living* under Juniper
  Point, also in New Albany, but at 240 Market St. Every confirmed rebrand in this data kept its exact street address.
  Here the name overlaps but the address doesn't, so I don't auto-match. I propose a new account with medium
  confidence, and the card shows the near-miss so a reviewer who knows otherwise can reject it. Re-parenting a
  competitor's facility by mistake costs more than an extra account.
* **Kettering survivor.** None of the three accounts has billing history, contacts or a Bellhaven parent, so name
  similarity decides. The tiebreak is deterministic and stated on each card.
* **Phone is evidence, not synced.** Most website phones differ from the CRM, and the brief asks for name, address and
  care offerings. Phone is still used as a corroborating match signal.
* **Care type.** The CRM holds one value; the website can list several. The care type is only changed when the CRM value
  is none of the website's offerings. The API does **not** validate `care_type`, so the client validates the picklist
  itself.
* **Notes.** Every write except the CHOW pointer appends a dated `[bellhaven-sync YYYY-MM-DD]` line to `note`. Existing
  notes are never overwritten.
* **Contacts on duplicate accounts** are left where they are. Moving them to the survivor is an easy follow-up, since
  PATCH /contacts exists.

## Safety and idempotency

* **Read-only pipeline.** `run` only reads the website and the CRM. All writes go through `apply.py` from an approval.
* **Fingerprints.** Each proposal's id is a hash of (kind, account, location, target values). On every run:
  * approved or rejected fingerprints are **skipped, never re-proposed**;
  * pending ones get fresh evidence;
  * pending ones the matcher no longer produces become `superseded`, because the CRM or the website changed underneath
    them.

  After an approved write lands, the CRM itself no longer differs, so nothing new is generated either.
* **Drift check at write time.** Before a PATCH, the account is re-read. If any field about to change no longer has the
  value the reviewer saw, the write is refused (`failed`) and the reviewer is told to re-run.
* **Crash-safe CHOW.** The new account's id is saved before the old account is linked. A retry links the same account
  and never creates a second one. Creates also check first that no account already exists at that address under the
  target parent.
* **Audit log** of every decision: who, when, note, API result.

## Scheduling

* `deploy/crontab`: run daily at 06:30 on the same machine as the review app, so both share `data/sync.db`. This is
  the simplest real setup.
* `.github/workflows/daily-sync.yml`: daily at 10:30 UTC plus a manual trigger. It runs the tests, restores the SQLite
  state from an orphan `sync-state` branch, runs the pipeline, then saves the state back. Saving the state is what keeps
  re-runs idempotent on runners that start fresh each time. It needs the repo secret `CRM_API_TOKEN`. In production I'd
  replace SQLite with Postgres shared by the job and the review app.

## Limitations / next steps
* Matching is rule-based and tuned for US street addresses. A geocoder (or USPS normalization) would make the
  fuzzy-address tier more robust as data grows.
* The review app has no authentication (it runs locally); the reviewer name is free text.
* Possible additions: a "related-but-unmatched" queue for cases like Union Square, re-homing contacts from duplicates,
  and alerting when the website's advertised count and scraped count disagree.
