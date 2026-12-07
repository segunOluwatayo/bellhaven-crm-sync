"""Normalisation helpers for names, addresses, phones and care types."""
from __future__ import annotations

import re
from difflib import SequenceMatcher

STREET_ABBREV = {
    "street": "st", "str": "st",
    "avenue": "ave", "av": "ave",
    "road": "rd",
    "boulevard": "blvd",
    "drive": "dr",
    "lane": "ln",
    "pike": "pike", "pk": "pike", "pke": "pike",
    "court": "ct",
    "place": "pl",
    "parkway": "pkwy",
    "highway": "hwy",
    "circle": "cir",
    "terrace": "ter",
    "square": "sq",
    "trail": "trl",
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northwest": "nw", "northeast": "ne", "southwest": "sw", "southeast": "se",
    "suite": "ste",
}

NAME_SYNONYMS = {
    "&": "and",
    "rehab": "rehabilitation",
    "centre": "center",
    "ctr": "center",
    "healthcare": "health care",
    "snf": "skilled nursing",
}

# Words that say nothing about *which* facility it is. Used to find the
# distinctive part of a name ("Union Square", "Kettering", ...).
GENERIC_NAME_WORDS = {
    "the", "of", "at", "and", "bellhaven", "senior", "living", "care", "center",
    "health", "healthcare", "campus", "nursing", "rehabilitation", "home", "retirement",
    "community", "communities", "assisted", "memory", "skilled", "residence",
    "manor", "gardens", "garden", "village", "commons", "estates", "place", "court",
    "terrace", "woods", "meadows", "crossings", "shores", "arbors",
}

# Website care offering -> CRM care_type picklist value
CARE_TYPE_MAP = {
    "assisted living": "Assisted Living",
    "memory support": "Memory Care",
    "memory care": "Memory Care",
    "short-term rehabilitation & nursing": "Skilled Nursing",
    "short-term rehabilitation and nursing": "Skilled Nursing",
    "skilled nursing": "Skilled Nursing",
    "independent living": "Independent Living",
}

PO_BOX_RE = re.compile(r"\b(p\.?\s*o\.?\s*box|post office box)\b", re.I)


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+|&", (text or "").lower())


def norm_street(street: str) -> str:
    return " ".join(STREET_ABBREV.get(t, t) for t in _tokens(street))


def house_number(street: str) -> str:
    m = re.match(r"\s*(\d+)", street or "")
    return m.group(1) if m else ""


def is_po_box(street: str) -> bool:
    return bool(PO_BOX_RE.search(street or ""))


def norm_name(name: str) -> str:
    out: list[str] = []
    for t in _tokens(name):
        out.extend(NAME_SYNONYMS.get(t, t).split())
    return " ".join(out)


def distinctive_tokens(name: str) -> set[str]:
    return {t for t in norm_name(name).split() if t not in GENERIC_NAME_WORDS}


def norm_city(city: str) -> str:
    return " ".join(_tokens(city))


def norm_zip(z: str) -> str:
    return re.sub(r"\D", "", z or "")[:5]


def norm_phone(p: str) -> str:
    digits = re.sub(r"\D", "", p or "")
    return digits[-10:]


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def name_similarity(a: str, b: str) -> float:
    """Order-insensitive name similarity in [0, 1]."""
    na, nb = norm_name(a), norm_name(b)
    if not na or not nb:
        return 0.0
    plain = similarity(na, nb)
    sorted_ = similarity(" ".join(sorted(na.split())), " ".join(sorted(nb.split())))
    return max(plain, sorted_)


def street_similarity(a: str, b: str) -> float:
    return similarity(norm_street(a), norm_street(b))


def map_care_offerings(offerings: list[str]) -> list[str]:
    out: list[str] = []
    for o in offerings:
        mapped = CARE_TYPE_MAP.get(o.strip().lower())
        if mapped and mapped not in out:
            out.append(mapped)
    return out
