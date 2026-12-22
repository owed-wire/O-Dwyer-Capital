#!/usr/bin/env python3
"""
Entity & Cross-Sector Signal Tracker for O'Dwyer Capital.

Extracts canonical companies, agencies, and strategic technologies from brief
HTML pages + metadata, enriches articles_data.json with `entities`, and builds
a compact `search_index.json` for full-text search on thoughts.html.
"""

import html
import json
import os
import re
from collections import defaultdict
from typing import Dict, List, Tuple

# Canonical entity -> list of case-insensitive regex patterns
ENTITY_PATTERNS: Dict[str, List[str]] = {
    # Technology & Semiconductors
    "NVIDIA": [r"\bnvidia\b", r"\bnvda\b"],
    "TSMC": [r"\btsmc\b", r"\btaiwan semiconductor\b"],
    "Apple": [r"\bapple\b"],
    "Micron": [r"\bmicron\b"],
    "Intel": [r"\bintel\b"],
    "AMD": [r"\bamd\b"],
    "ASML": [r"\basml\b"],
    "Broadcom": [r"\bbroadcom\b"],
    "Qualcomm": [r"\bqualcomm\b"],
    "Microsoft": [r"\bmicrosoft\b"],
    "Amazon": [r"\bamazon\b", r"\baws\b"],
    "Google": [r"\bgoogle\b", r"\balphabet\b"],
    "Meta": [r"\bmeta\b"],
    "OpenAI": [r"\bopenai\b"],
    "Anthropic": [r"\banthropic\b"],
    "Samsung": [r"\bsamsung\b"],
    "SK Hynix": [r"\bsk hynix\b"],
    "Palantir": [r"\bpalantir\b"],
    "IBM": [r"\bibm\b"],

    # Energy, Nuclear & Grid
    "Constellation Energy": [r"\bconstellation energy\b"],
    "NextEra Energy": [r"\bnextera\b"],
    "First Solar": [r"\bfirst solar\b"],
    "Enphase": [r"\benphase\b"],
    "Oklo": [r"\boklo\b"],
    "NuScale": [r"\bnuscale\b"],
    "TerraPower": [r"\bterrapower\b"],
    "Commonwealth Fusion": [r"\bcommonwealth fusion\b"],
    "Helion": [r"\bhelion\b"],
    "GE Vernova": [r"\bge vernova\b"],
    "Tesla": [r"\btesla\b"],
    "BYD": [r"\bbyd\b"],
    "CATL": [r"\bcatl\b"],
    "Form Energy": [r"\bform energy\b"],
    "QuantumScape": [r"\bquantumscape\b"],

    # Space & Defense
    "NASA": [r"\bnasa\b"],
    "SpaceX": [r"\bspacex\b", r"\bstarlink\b", r"\bstarship\b"],
    "Rocket Lab": [r"\brocket lab\b", r"\brklb\b"],
    "Blue Origin": [r"\bblue origin\b"],
    "Intuitive Machines": [r"\bintuitive machines\b"],
    "AST SpaceMobile": [r"\bast spacemobile\b"],
    "Redwire": [r"\bredwire\b"],
    "Firefly Aerospace": [r"\bfirefly\b"],
    "Lockheed Martin": [r"\blockheed martin\b"],
    "Northrop Grumman": [r"\bnorthrop grumman\b"],
    "Boeing": [r"\bboeing\b"],
    "L3Harris": [r"\bl3harris\b"],
    "Anduril": [r"\banduril\b"],
    "ESA": [r"\besa\b", r"\beuropean space agency\b"],

    # Materials & Mining
    "MP Materials": [r"\bmp materials\b"],
    "Albemarle": [r"\balbemarle\b"],
    "Lithium Americas": [r"\blithium americas\b"],
    "Rio Tinto": [r"\brio tinto\b"],
    "Freeport-McMoRan": [r"\bfreeport-mcmoran\b", r"\bfreeport\b"],
    "BHP": [r"\bbhp\b"],
    "Lynas": [r"\blynas\b"],
    "Redwood Materials": [r"\bredwood materials\b"],

    # Agencies & Policy
    "DOE": [r"\bdoe\b", r"\bdepartment of energy\b"],
    "DOD": [r"\bdod\b", r"\bpentagon\b", r"\bdepartment of defense\b"],
    "NRC": [r"\bnrc\b", r"\bnuclear regulatory commission\b"],
    "FERC": [r"\bferc\b"],
    "CHIPS Act": [r"\bchips act\b"],
    "IRA": [r"\binflation reduction act\b"],

    # Strategic Technologies & Themes (Cross-Sector)
    "Data Centers": [r"\bdata centers?\b"],
    "SMRs": [r"\bsmrs?\b", r"\bsmall modular reactors?\b"],
    "Nuclear": [r"\bnuclear\b"],
    "Fusion": [r"\bfusion\b"],
    "Solid-State Batteries": [r"\bsolid-state\b"],
    "Grid Storage": [r"\bgrid storage\b", r"\bbattery storage\b", r"\bmegapack\b"],
    "Rare Earths": [r"\brare earths?\b"],
    "Lithium": [r"\blithium\b"],
    "Copper": [r"\bcopper\b"],
    "Uranium": [r"\buranium\b", r"\bhaleu\b"],
    "Semiconductors": [r"\bsemiconductors?\b", r"\bchip manufacturing\b", r"\bfoundry\b"],
    "Quantum Computing": [r"\bquantum computing\b", r"\bquantum\b"],
    "Robotics": [r"\brobotics\b", r"\bhumanoid\b"],
    "Direct Air Capture": [r"\bdirect air capture\b"],
    "Hydrogen": [r"\bhydrogen\b"],
    "Geothermal": [r"\bgeothermal\b"],
}

_COMPILED_PATTERNS: Dict[str, List[re.Pattern]] = {
    name: [re.compile(p, re.IGNORECASE) for p in pats]
    for name, pats in ENTITY_PATTERNS.items()
}


def html_to_text(raw_html: str) -> str:
    """Strip HTML tags, scripts, styles, and collapse whitespace."""
    if not raw_html:
        return ""
    cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.DOTALL | re.IGNORECASE)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_brief_body_text(html_path: str) -> str:
    """Extract the main article body text from a rendered brief HTML file."""
    if not os.path.exists(html_path):
        return ""
    with open(html_path, "r", encoding="utf-8", errors="ignore") as f:
        page = f.read()
    # Try to isolate <main> or <article> to avoid nav/footer boilerplate
    m = re.search(r"<article[^>]*>(.*?)</article>", page, re.DOTALL | re.IGNORECASE)
    if not m:
        m = re.search(r"<main[^>]*>(.*?)</main>", page, re.DOTALL | re.IGNORECASE)
    fragment = m.group(1) if m else page
    # Drop related briefs & footer blocks if present inside main
    fragment = re.split(r'<section[^>]*class="related|<div[^>]*class="related-briefs"', fragment, maxsplit=1)[0]
    return html_to_text(fragment)


def extract_entities(text: str, limit: int = 8) -> List[str]:
    """Return top canonical entities ordered by mention count in `text`."""
    if not text:
        return []
    scores: List[Tuple[int, str]] = []
    for name, patterns in _COMPILED_PATTERNS.items():
        count = sum(len(pat.findall(text)) for pat in patterns)
        if count > 0:
            scores.append((count, name))
    scores.sort(key=lambda x: (-x[0], x[1]))
    return [name for _, name in scores[:limit]]


def compute_cross_sector_signals(briefs: List[Dict], min_sectors: int = 2) -> List[Dict]:
    """Find entities appearing across multiple research series."""
    entity_sectors: Dict[str, set] = defaultdict(set)
    entity_counts: Dict[str, int] = defaultdict(int)
    for b in briefs:
        slug = b.get("slug", "")
        for ent in b.get("entities", []):
            entity_sectors[ent].add(slug)
            entity_counts[ent] += 1

    signals = []
    for ent, sectors in entity_sectors.items():
        if len(sectors) >= min_sectors:
            signals.append({
                "entity": ent,
                "sectors": sorted(sectors),
                "sector_count": len(sectors),
                "brief_count": entity_counts[ent],
            })
    signals.sort(key=lambda s: (-s["sector_count"], -s["brief_count"], s["entity"]))
    return signals


def enrich_archive(base_dir: str = ".") -> Tuple[List[Dict], List[Dict]]:
    """Backfill `entities` on articles_data.json and build search_index.json."""
    articles_path = os.path.join(base_dir, "articles_data.json")
    with open(articles_path, "r", encoding="utf-8") as f:
        briefs = json.load(f)

    search_index: Dict[str, str] = {}
    for b in briefs:
        url = b.get("url", "")
        body_text = extract_brief_body_text(os.path.join(base_dir, url)) if url else ""
        combined = " ".join([
            b.get("headline", ""),
            b.get("title", ""),
            b.get("excerpt", ""),
            " ".join(b.get("themes", [])),
            body_text,
        ]).strip()

        b["entities"] = extract_entities(combined, limit=8)
        if url and body_text:
            # Keep a compact full-text snippet (up to 4000 chars) for fast client-side search
            search_index[url] = body_text[:4000]

    with open(articles_path, "w", encoding="utf-8") as f:
        json.dump(briefs, f, indent=2)

    index_path = os.path.join(base_dir, "search_index.json")
    with open(index_path, "w", encoding="utf-8") as f:
        json.dump(search_index, f, separators=(",", ":"))

    signals = compute_cross_sector_signals(briefs)
    return briefs, signals


if __name__ == "__main__":
    base = os.path.dirname(os.path.abspath(__file__))
    briefs, signals = enrich_archive(base)
    print(f"Enriched {len(briefs)} briefs in articles_data.json and built search_index.json")
    print(f"Found {len(signals)} cross-sector signals (appearing in 2+ series):")
    for s in signals[:15]:
        print(f"  - {s['entity']}: {s['sector_count']} sectors ({', '.join(s['sectors'])}) · {s['brief_count']} briefs")
