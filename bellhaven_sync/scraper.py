"""Scrape every Bellhaven community from the public website.

We crawl the whole site (breadth-first over same-host links) instead of only
walking the paginated directory: at the time of writing the directory lists 34
communities while the homepage advertises 35, and the newest community
(Findlay) is only linked from a homepage banner. Any page whose path looks like
/communities/<slug> and contains a detail block is treated as a location.
"""
from __future__ import annotations

import re
from collections import deque
from dataclasses import asdict, dataclass, field
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

DETAIL_PATH_RE = re.compile(r"^/communities/[^/?#]+/?$")
ADDRESS_LINE2_RE = re.compile(r"^\s*(?P<city>.+?),\s*(?P<state>[A-Z]{2})\s+(?P<zip>\d{5}(?:-\d{4})?)\s*$")


@dataclass
class Location:
    slug: str
    url: str
    name: str
    street: str
    city: str
    state: str
    zip: str
    care_offerings: list[str] = field(default_factory=list)
    administrator: str = ""
    phone: str = ""
    found_via: list[str] = field(default_factory=list)
    listed_in_directory: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def _fetch(session: requests.Session, url: str) -> str | None:
    for _ in range(3):
        try:
            r = session.get(url, timeout=30)
        except requests.RequestException:
            continue
        if r.status_code == 200 and "text/html" in r.headers.get("content-type", ""):
            return r.text
        if r.status_code in (404, 410):
            return None
    return None


def parse_detail(html: str, url: str) -> Location | None:
    soup = BeautifulSoup(html, "html.parser")
    dl = soup.select_one("dl.detail")
    h1 = soup.find("h1")
    if not dl or not h1:
        return None
    fields: dict[str, object] = {}
    for dt in dl.find_all("dt"):
        dd = dt.find_next_sibling("dd")
        if dd is None:
            continue
        label = dt.get_text(strip=True).lower()
        if label == "address":
            lines = [s.strip() for s in dd.stripped_strings]
            fields["street"] = lines[0] if lines else ""
            m = ADDRESS_LINE2_RE.match(lines[-1]) if len(lines) > 1 else None
            if m:
                fields.update(city=m["city"].strip(), state=m["state"], zip=m["zip"])
        elif label.startswith("care"):
            badges = [b.get_text(strip=True) for b in dd.select(".badge")]
            fields["care_offerings"] = badges or [dd.get_text(strip=True)]
        elif label == "administrator":
            fields["administrator"] = dd.get_text(strip=True)
        elif label == "phone":
            fields["phone"] = dd.get_text(strip=True)
    path = urlparse(url).path.rstrip("/")
    return Location(
        slug=path.rsplit("/", 1)[-1],
        url=url,
        name=h1.get_text(" ", strip=True),
        street=str(fields.get("street", "")),
        city=str(fields.get("city", "")),
        state=str(fields.get("state", "")),
        zip=str(fields.get("zip", "")),
        care_offerings=list(fields.get("care_offerings", [])),  # type: ignore[arg-type]
        administrator=str(fields.get("administrator", "")),
        phone=str(fields.get("phone", "")),
    )


def scrape(base_url: str, max_pages: int = 500) -> tuple[list[Location], dict]:
    """Return (locations, crawl_stats)."""
    base_url = base_url.rstrip("/")
    host = urlparse(base_url).netloc
    session = requests.Session()
    session.headers["User-Agent"] = "bellhaven-crm-sync/1.0 (daily ownership sync)"

    queue: deque[tuple[str, str]] = deque([(base_url + "/", "")])
    seen: set[str] = set()
    found_via: dict[str, set[str]] = {}
    directory_links: set[str] = set()
    locations: dict[str, Location] = {}
    advertised_count: int | None = None

    while queue and len(seen) < max_pages:
        url, referrer = queue.popleft()
        if url in seen:
            continue
        seen.add(url)
        html = _fetch(session, url)
        if html is None:
            continue
        path = urlparse(url).path
        if DETAIL_PATH_RE.match(path):
            loc = parse_detail(html, url)
            if loc:
                locations[url] = loc
        soup = BeautifulSoup(html, "html.parser")
        if advertised_count is None:
            m = re.search(r"serve\s+(\d+)\s+communities", soup.get_text(" "))
            if m:
                advertised_count = int(m.group(1))
        for a in soup.find_all("a", href=True):
            target = urljoin(url, a["href"]).split("#", 1)[0]
            parsed = urlparse(target)
            if parsed.netloc != host or parsed.path.startswith("/api"):
                continue
            if DETAIL_PATH_RE.match(parsed.path):
                target = f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"
                found_via.setdefault(target, set()).add(path + (f"?{urlparse(url).query}" if urlparse(url).query else ""))
                if path.rstrip("/") == "/communities":
                    directory_links.add(target)
            if target not in seen:
                queue.append((target, url))

    out: list[Location] = []
    for url, loc in sorted(locations.items(), key=lambda kv: kv[1].slug):
        loc.found_via = sorted(found_via.get(url, set()))
        loc.listed_in_directory = url in directory_links
        out.append(loc)
    stats = {
        "pages_crawled": len(seen),
        "locations_found": len(out),
        "listed_in_directory": sum(1 for l in out if l.listed_in_directory),
        "advertised_count": advertised_count,
    }
    return out, stats
