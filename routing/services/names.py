"""Place-name normalisation shared by station geocoding and the start/finish lookup."""

import re

# Census "legal/statistical area" suffixes, e.g. "Abbeville city", "Abanda CDP".
_LSAD_SUFFIX = re.compile(
    r"\s+(city and borough|consolidated government.*|unified government.*|metro(politan)? government.*|"
    r"city \(balance\)|\(balance\)|charter township|township|city|town|village|cdp|borough|municipality|"
    r"plantation|gore|grant|location|purchase|unorganized territory|corporation|urban county|comunidad|zona urbana)$",
    re.IGNORECASE,
)


def normalize_place(name: str) -> str:
    """Canonical key: lower-case, common abbreviations expanded, no spaces/punctuation.

    "Mc Kees Rocks" and "McKees Rocks", "St. Louis" and "Saint Louis", "La Salle" and
    "LaSalle" all map to the same key.
    """
    s = name.lower().strip()
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r"\bsainte?\b|\bste?\b\.?", "st", s)
    s = re.sub(r"\bft\b\.?", "fort", s)
    s = re.sub(r"\bmt\b\.?", "mount", s)
    s = re.sub(r"^s\s+", "south ", s)
    s = re.sub(r"^n\s+", "north ", s)
    s = re.sub(r"^e\s+", "east ", s)
    s = re.sub(r"^w\s+", "west ", s)
    return re.sub(r"[^a-z0-9]", "", s)


def gazetteer_keys(census_name: str) -> list[str]:
    """All lookup keys for a Census Gazetteer NAME ("Athens-Clarke County unified government (balance)")."""
    stripped = _LSAD_SUFFIX.sub("", census_name)
    variants = [stripped, stripped.split("-")[0], census_name]
    keys: list[str] = []
    for v in variants:
        k = normalize_place(v)
        if k and k not in keys:
            keys.append(k)
    return keys


def display_name(census_name: str) -> str:
    """"New York city" -> "New York", "Abanda CDP" -> "Abanda"."""
    return _LSAD_SUFFIX.sub("", census_name).strip()
