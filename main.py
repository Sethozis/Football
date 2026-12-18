#!/usr/bin/env python3
"""Collect current-season football fixtures from ESPN's public JSON endpoints.

No API key is required. GitHub Actions runs this script every six hours and
commits the generated football_matches.json. For every competition the script
loads the current season (or current cup tournament), including matches that
have already been played.

Coverage:
  * FIFA World Cup and its UEFA qualifiers
  * UEFA European Championship and its qualifiers
  * UEFA Nations League
  * UEFA Champions League, Europa League and Conference League
  * AFC Champions League Elite
  * Premier League + FA Cup + EFL Cup
  * La Liga + Copa del Rey
  * Serie A + Coppa Italia
  * Bundesliga + DFB-Pokal
  * Ligue 1 + Coupe de France
  * Russian Premier League
  * Saudi Super Cup (from Arabic Wikipedia, because ESPN does not expose it)

ESPN does not expose a Russian Cup competition through these endpoints, so
that competition is omitted for now.

All kickoff times are normalised to UTC. The app can later convert them to the
user's time zone.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


ESPN_SITE = "https://site.api.espn.com/apis/site/v2/sports"
ESPN_CORE = "https://sports.core.api.espn.com/v2/sports"
DEFAULT_OUTPUT = "football_matches.json"
DEFAULT_DAYS = 365
DEFAULT_WORKERS = 24
HTTP_TIMEOUT = 20
USER_AGENT = "month-calendar-football-sync/3.0"

# slug: (display name, country, national team competition)
LEAGUES: Dict[str, Tuple[str, str, bool]] = {
    "fifa.world": ("FIFA World Cup", "World", True),
    "fifa.worldq.uefa": ("FIFA World Cup Qualifiers", "Europe", True),
    "uefa.euro": ("UEFA European Championship", "Europe", True),
    "uefa.euroq": ("UEFA Euro Qualifiers", "Europe", True),
    "uefa.nations": ("UEFA Nations League", "Europe", True),
    "conmebol.america": ("Copa América", "South America", True),
    "concacaf.gold": ("CONCACAF Gold Cup", "North America", True),
    "caf.nations": ("Africa Cup of Nations", "Africa", True),
    "afc.asian.cup": ("AFC Asian Cup", "Asia", True),
    "afc.champions": ("AFC Champions League Elite", "Asia", False),
    "uefa.champions": ("UEFA Champions League", "Europe", False),
    "uefa.europa": ("UEFA Europa League", "Europe", False),
    "uefa.europa.conf": ("UEFA Conference League", "Europe", False),
    "eng.1": ("Premier League", "England", False),
    "eng.2": ("EFL Championship", "England", False),
    "eng.fa": ("FA Cup", "England", False),
    "eng.league_cup": ("EFL Cup", "England", False),
    "esp.1": ("La Liga", "Spain", False),
    "esp.2": ("LaLiga 2", "Spain", False),
    "esp.copa_del_rey": ("Copa del Rey", "Spain", False),
    "ita.1": ("Serie A", "Italy", False),
    "ita.2": ("Serie B", "Italy", False),
    "ita.coppa_italia": ("Coppa Italia", "Italy", False),
    "ger.1": ("Bundesliga", "Germany", False),
    "ger.2": ("2. Bundesliga", "Germany", False),
    "ger.dfb_pokal": ("DFB-Pokal", "Germany", False),
    "fra.1": ("Ligue 1", "France", False),
    "fra.2": ("Ligue 2", "France", False),
    "fra.coupe_de_france": ("Coupe de France", "France", False),
    "rus.1": ("Russian Premier League", "Russia", False),
    "ksa.1": ("Saudi Pro League", "Saudi Arabia", False),
    "ksa.kings.cup": ("Saudi King's Cup", "Saudi Arabia", False),
}

_request_lock = threading.Lock()
_request_count = 0


def next_request_number() -> int:
    global _request_count
    with _request_lock:
        _request_count += 1
        return _request_count


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def get_json(url: str) -> Optional[Dict[str, Any]]:
    """Fetch JSON with retries. Returns None for 404/failures."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Accept-Encoding": "identity",
    }

    for attempt in range(3):
        next_request_number()
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                body = response.read().decode("utf-8")
                return json.loads(body)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            if error.code == 429:
                delay = 5 * (attempt + 1)
                logging.warning("ESPN rate limit for %s; sleeping %ss", url, delay)
                time.sleep(delay)
                continue
            logging.warning("ESPN HTTP %s for %s", error.code, url)
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            logging.warning("ESPN request failed for %s: %s", url, error)

        if attempt < 2:
            time.sleep(1.5 * (attempt + 1))

    return None


def parse_kickoff(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None

    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"

    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def utc_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def team_code(team: Dict[str, Any]) -> str:
    raw = (
        team.get("abbreviation")
        or team.get("shortDisplayName")
        or team.get("displayName")
        or ""
    )
    letters = re.sub(r"[^A-Za-zА-Яа-яЁё0-9]", "", str(raw)).upper()
    if not letters:
        return "XXX"
    return letters[:3].ljust(3, "X")


def event_stage(event: Dict[str, Any], competition: Dict[str, Any]) -> str:
    for note in competition.get("notes") or []:
        headline = note.get("headline") or note.get("text")
        if headline:
            return str(headline)

    season_type = event.get("seasonType") or {}
    return str(
        season_type.get("name")
        or season_type.get("abbreviation")
        or ""
    )


def parse_event(
    summary: Dict[str, Any],
    slug: str,
    tournament: str,
    country: str,
    window_start: datetime,
    window_end: datetime,
) -> Optional[Dict[str, Any]]:
    header = summary.get("header") or {}
    competitions = header.get("competitions") or []
    if not competitions:
        return None
    competition = competitions[0]

    kickoff = parse_kickoff(competition.get("date") or header.get("date"))
    fixture_id = header.get("id") or competition.get("id")
    if kickoff is None or fixture_id is None:
        return None
    if kickoff < window_start or kickoff > window_end:
        return None

    home_team: Optional[Dict[str, Any]] = None
    away_team: Optional[Dict[str, Any]] = None

    for competitor in competition.get("competitors") or []:
        team = competitor.get("team") or {}
        if competitor.get("homeAway") == "home":
            home_team = team
        elif competitor.get("homeAway") == "away":
            away_team = team

    if not home_team or not away_team:
        return None

    season = header.get("season") or {}
    league = header.get("league") or {}
    return {
        "fixture_id": str(fixture_id),
        "kickoff_utc": utc_iso(kickoff),
        "tournament": tournament,
        "country": country,
        "stage": season.get("name") or "",
        "season": season.get("year"),
        "league_id": league.get("id"),
        "league_slug": slug,
        "home_team_id": home_team.get("id"),
        "home_team": home_team.get("displayName") or home_team.get("name") or "",
        "home_team_code": team_code(home_team),
        "away_team_id": away_team.get("id"),
        "away_team": away_team.get("displayName") or away_team.get("name") or "",
        "away_team_code": team_code(away_team),
    }


def league_url(slug: str) -> str:
    return (
        f"{ESPN_CORE}/soccer/leagues/{urllib.parse.quote(slug)}"
        "?lang=en&region=us"
    )


def load_current_season(
    slug: str,
) -> Optional[Tuple[datetime, datetime, Optional[int]]]:
    """Return current ESPN season window for a competition."""
    payload = get_json(league_url(slug))
    if not payload:
        return None

    season = payload.get("season") or {}
    start = parse_kickoff(season.get("startDate"))
    end = parse_kickoff(season.get("endDate"))
    if start is None or end is None or end <= start:
        return None

    year = season.get("year")
    return start, end, year if isinstance(year, int) else None


def events_url(slug: str, start: datetime, end: datetime, page: int) -> str:
    dates = f"{start.strftime('%Y%m%d')}-{end.strftime('%Y%m%d')}"
    return (
        f"{ESPN_CORE}/soccer/leagues/{urllib.parse.quote(slug)}/events"
        f"?dates={dates}&limit=1000&page={page}"
    )


def load_event_references(
    slug: str,
    start: datetime,
    end: datetime,
) -> List[str]:
    """Load references in short date chunks.

    Some ESPN competitions reject a range longer than a few months with
    HTTP 400, so a full season is split into 90-day windows.
    """
    references: List[str] = []
    seen: Set[str] = set()
    cursor = start
    chunk_size = timedelta(days=90)

    while cursor <= end:
        chunk_end = min(cursor + chunk_size, end)
        page = 1

        while True:
            payload = get_json(events_url(slug, cursor, chunk_end, page))
            if not payload:
                break

            items = payload.get("items") or []
            for item in items:
                reference = item.get("$ref")
                if isinstance(reference, str) and reference:
                    normalized = reference.replace("http://", "https://", 1)
                    if normalized not in seen:
                        seen.add(normalized)
                        references.append(normalized)

            page_count = int(payload.get("pageCount") or 1)
            if page >= page_count:
                break
            page += 1

        cursor = chunk_end + timedelta(days=1)

    return references


def load_event(slug: str, event_id: str) -> Optional[Dict[str, Any]]:
    url = (
        f"{ESPN_SITE}/soccer/{urllib.parse.quote(slug)}/summary"
        f"?event={urllib.parse.quote(event_id)}"
    )
    return get_json(url)


def short_team_code(team: Dict[str, Any]) -> str:
    raw = (
        team.get("abbreviation")
        or team.get("shortDisplayName")
        or team.get("displayName")
        or ""
    )
    letters = re.sub(r"[^A-Za-zА-Яа-яЁё0-9]", "", str(raw)).upper()
    return letters[:3].ljust(3, "X") if letters else "XXX"


NATIONAL_REGIONS = {
    "Europe",
    "South America",
    "North America",
    "Africa",
    "Asia",
    "Oceania",
}

NATIONAL_TEAM_REGIONS: Dict[str, str] = {
    # Europe
    "Albania": "Europe", "Andorra": "Europe", "Armenia": "Europe",
    "Austria": "Europe", "Azerbaijan": "Europe", "Belarus": "Europe",
    "Belgium": "Europe", "Bosnia-Herzegovina": "Europe",
    "Bulgaria": "Europe", "Croatia": "Europe", "Cyprus": "Europe",
    "Czechia": "Europe", "Denmark": "Europe", "England": "Europe",
    "Estonia": "Europe", "Faroe Islands": "Europe", "Finland": "Europe",
    "France": "Europe", "Georgia": "Europe", "Germany": "Europe",
    "Gibraltar": "Europe", "Greece": "Europe", "Hungary": "Europe",
    "Iceland": "Europe", "Israel": "Europe", "Italy": "Europe",
    "Kazakhstan": "Europe", "Kosovo": "Europe", "Latvia": "Europe",
    "Liechtenstein": "Europe", "Lithuania": "Europe",
    "Luxembourg": "Europe", "Malta": "Europe", "Moldova": "Europe",
    "Montenegro": "Europe", "Netherlands": "Europe",
    "North Macedonia": "Europe", "Northern Ireland": "Europe",
    "Norway": "Europe", "Poland": "Europe", "Portugal": "Europe",
    "Republic of Ireland": "Europe", "Romania": "Europe",
    "Russia": "Europe", "San Marino": "Europe", "Scotland": "Europe",
    "Serbia": "Europe", "Slovakia": "Europe", "Slovenia": "Europe",
    "Spain": "Europe", "Sweden": "Europe", "Switzerland": "Europe",
    "Türkiye": "Europe", "Turkey": "Europe", "Ukraine": "Europe",
    "Wales": "Europe",
    # South America
    "Argentina": "South America", "Bolivia": "South America",
    "Brazil": "South America", "Chile": "South America",
    "Colombia": "South America", "Ecuador": "South America",
    "Paraguay": "South America", "Peru": "South America",
    "Uruguay": "South America", "Venezuela": "South America",
    # North and Central America, Caribbean
    "Canada": "North America", "Costa Rica": "North America",
    "Cuba": "North America", "Curaçao": "North America",
    "Dominican Republic": "North America", "El Salvador": "North America",
    "Guatemala": "North America", "Haiti": "North America",
    "Honduras": "North America", "Jamaica": "North America",
    "Mexico": "North America", "Nicaragua": "North America",
    "Panama": "North America", "Puerto Rico": "North America",
    "Trinidad and Tobago": "North America",
    "United States": "North America",
    # Africa
    "Algeria": "Africa", "Angola": "Africa", "Benin": "Africa",
    "Botswana": "Africa", "Burkina Faso": "Africa", "Burundi": "Africa",
    "Cameroon": "Africa", "Cape Verde": "Africa",
    "Central African Republic": "Africa", "Chad": "Africa",
    "Comoros": "Africa", "Congo": "Africa", "Congo DR": "Africa",
    "Djibouti": "Africa", "Egypt": "Africa", "Equatorial Guinea": "Africa",
    "Eritrea": "Africa", "Eswatini": "Africa", "Ethiopia": "Africa",
    "Gabon": "Africa", "Gambia": "Africa", "Ghana": "Africa",
    "Guinea": "Africa", "Guinea-Bissau": "Africa",
    "Ivory Coast": "Africa", "Kenya": "Africa", "Lesotho": "Africa",
    "Liberia": "Africa", "Libya": "Africa", "Madagascar": "Africa",
    "Malawi": "Africa", "Mali": "Africa", "Mauritania": "Africa",
    "Mauritius": "Africa", "Morocco": "Africa", "Mozambique": "Africa",
    "Namibia": "Africa", "Niger": "Africa", "Nigeria": "Africa",
    "Rwanda": "Africa", "Sao Tome and Principe": "Africa",
    "Senegal": "Africa", "Seychelles": "Africa", "Sierra Leone": "Africa",
    "Somalia": "Africa", "South Africa": "Africa",
    "South Sudan": "Africa", "Sudan": "Africa", "Tanzania": "Africa",
    "Togo": "Africa", "Tunisia": "Africa", "Uganda": "Africa",
    "Zambia": "Africa", "Zimbabwe": "Africa",
    # Asia
    "Afghanistan": "Asia", "Australia": "Asia", "Bahrain": "Asia",
    "Bangladesh": "Asia", "Bhutan": "Asia", "Brunei": "Asia",
    "Cambodia": "Asia", "China": "Asia", "Chinese Taipei": "Asia",
    "Guam": "Asia", "Hong Kong": "Asia", "India": "Asia",
    "Indonesia": "Asia", "Iran": "Asia", "Iraq": "Asia",
    "Japan": "Asia", "Jordan": "Asia", "Kuwait": "Asia",
    "Kyrgyzstan": "Asia", "Laos": "Asia", "Lebanon": "Asia",
    "Macau": "Asia", "Malaysia": "Asia", "Maldives": "Asia",
    "Mongolia": "Asia", "Myanmar": "Asia", "Nepal": "Asia",
    "North Korea": "Asia", "Oman": "Asia", "Pakistan": "Asia",
    "Palestine": "Asia", "Philippines": "Asia", "Qatar": "Asia",
    "Saudi Arabia": "Asia", "Singapore": "Asia", "South Korea": "Asia",
    "Sri Lanka": "Asia", "Syria": "Asia", "Tajikistan": "Asia",
    "Thailand": "Asia", "Timor-Leste": "Asia", "Turkmenistan": "Asia",
    "United Arab Emirates": "Asia", "Uzbekistan": "Asia",
    "Vietnam": "Asia", "Yemen": "Asia",
    # Oceania
    "American Samoa": "Oceania", "Cook Islands": "Oceania",
    "Fiji": "Oceania", "New Caledonia": "Oceania",
    "New Zealand": "Oceania", "Papua New Guinea": "Oceania",
    "Samoa": "Oceania", "Solomon Islands": "Oceania",
    "Tahiti": "Oceania", "Tonga": "Oceania", "Vanuatu": "Oceania",
}

def is_placeholder_team_name(name: str) -> bool:
    value = (name or "").strip().lower()
    if not value:
        return True

    if value in {"tbd", "to be determined", "unknown"}:
        return True
    if "group" in value and any(
        word in value for word in ("winner", "runner", "place")
    ):
        return True
    if "round of" in value:
        return True
    if "winner" in value or "runner-up" in value:
        return True
    if re.search(r"\b(?:1st|2nd|3rd|4th)\s+place\b", value):
        return True
    return False


def merge_team(
    directory: Dict[str, Dict[str, Any]],
    team: Dict[str, Any],
    country: str,
    is_national: bool,
    region: str = "",
) -> None:
    team_id = team.get("id")
    if team_id is None:
        return

    key = str(team_id)
    name = team.get("displayName") or team.get("name") or ""
    if is_placeholder_team_name(name):
        return
    code = short_team_code(team)
    row = {
        "id": key,
        "name": name,
        "code": code,
        "country": country,
        "region": region,
        "is_national": bool(is_national),
    }

    if key not in directory:
        directory[key] = row
        return

    existing = directory[key]
    if not existing.get("country") and country:
        existing["country"] = country
    if not existing.get("region") and region:
        existing["region"] = region
    if not existing.get("name") and name:
        existing["name"] = name
    if not existing.get("code") and code:
        existing["code"] = code
    existing["is_national"] = bool(existing.get("is_national")) or bool(is_national)


def collect_event_teams(
    event: Dict[str, Any],
    slug: str,
    directory: Dict[str, Dict[str, Any]],
    unknown_context: Dict[str, Tuple[str, int]],
) -> None:
    tournament, league_country, is_national = LEAGUES[slug]
    del tournament

    header = event.get("header") or {}
    competitions = header.get("competitions") or []
    if not competitions:
        return
    competition = competitions[0]
    season = (header.get("season") or {}).get("year")
    venue = (
        competition.get("venue")
        or (event.get("gameInfo") or {}).get("venue")
        or {}
    )
    venue_country = (venue.get("address") or {}).get("country") or ""

    for competitor in competition.get("competitors") or []:
        team = competitor.get("team") or {}
        region = ""
        if is_national:
            country = team.get("displayName") or team.get("name") or ""
            if league_country in NATIONAL_REGIONS:
                region = league_country
            else:
                region = NATIONAL_TEAM_REGIONS.get(country, "")
        elif league_country not in {
            "Europe",
            "World",
            "Asia",
            "North America",
            "South America",
            "Africa",
            "Oceania",
        }:
            country = league_country
        elif competitor.get("homeAway") == "home" and venue_country:
            country = venue_country
        else:
            country = ""

        merge_team(directory, team, country, is_national, region)

        team_id = team.get("id")
        if (
            not is_national
            and country == ""
            and team_id is not None
            and isinstance(season, int)
        ):
            unknown_context.setdefault(
                str(team_id),
                (slug, season),
            )


def load_team_country(slug: str, season: int, team_id: str) -> str:
    url = (
        f"{ESPN_CORE}/soccer/leagues/{urllib.parse.quote(slug)}"
        f"/seasons/{season}/teams/{urllib.parse.quote(team_id)}"
        "?lang=en&region=us"
    )
    payload = get_json(url)
    if not payload:
        return ""
    venue = payload.get("venue") or {}
    return (venue.get("address") or {}).get("country") or ""


WIKIPEDIA_API = "https://ar.wikipedia.org/w/api.php"
SAUDI_SUPER_CUP_LEAGUE_SLUG = "ksa.super_cup"
ARABIC_MONTHS = {
    "يناير": 1, "فبراير": 2, "مارس": 3, "أبريل": 4,
    "مايو": 5, "يونيو": 6, "يوليو": 7, "أغسطس": 8,
    "سبتمبر": 9, "أكتوبر": 10, "نوفمبر": 11, "ديسمبر": 12,
    "كانون الثاني": 1, "شباط": 2, "آذار": 3, "نيسان": 4,
    "أيار": 5, "حزيران": 6, "تموز": 7, "آب": 8,
    "أيلول": 9, "تشرين الأول": 10, "تشرين الثاني": 11,
    "كانون الأول": 12,
}
SAUDI_SUPER_CUP_TEAM_ALIASES = {
    "القادسية": "Al Qadsiah",
    "الأهلي": "Al Ahli",
    "النصر": "Al Nassr",
    "الخلود": "Al Kholood",
}


def wikipedia_wikitext(title: str) -> str:
    query = urllib.parse.urlencode({
        "action": "parse",
        "page": title,
        "prop": "wikitext",
        "format": "json",
        "redirects": "1",
    })
    payload = get_json(f"{WIKIPEDIA_API}?{query}")
    if not payload:
        return ""
    parse = payload.get("parse")
    if not isinstance(parse, dict):
        return ""
    wikitext = parse.get("wikitext")
    if not isinstance(wikitext, dict):
        return ""
    value = wikitext.get("*")
    return value if isinstance(value, str) else ""


def normalize_team_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def arabic_link_text(value: str) -> str:
    match = re.search(r"\[\[([^\]]+)\]\]", value)
    if not match:
        return value.strip()
    inner = match.group(1)
    if "|" in inner:
        inner = inner.rsplit("|", 1)[1]
    return inner.strip()


def parse_arabic_date(value: str) -> Optional[date]:
    match = re.search(
        r"(\d{1,2})\s+([^\d\s]+)\s+(\d{4})",
        value,
    )
    if not match:
        return None
    month = ARABIC_MONTHS.get(match.group(2))
    if month is None:
        return None
    try:
        return date(
            int(match.group(3)),
            month,
            int(match.group(1)),
        )
    except ValueError:
        return None


def collect_saudi_super_cup_matches(
    now: datetime,
    horizon: datetime,
    team_directory: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Read the Saudi Super Cup schedule from Arabic Wikipedia.

    ESPN does not publish this competition, but its fixtures are listed in
    {{صندوق كرة قدم}} boxes on the Arabic Wikipedia page.
    """
    teams_by_name = {
        normalize_team_name(row.get("name", "")): row
        for row in team_directory.values()
    }
    result: List[Dict[str, Any]] = []

    for page_year in [now.year - 1, now.year, now.year + 1]:
        wikitext = wikipedia_wikitext(f"كأس السوبر السعودي {page_year}")
        if not wikitext:
            continue

        blocks: List[List[str]] = []
        current: Optional[List[str]] = None
        for line in wikitext.splitlines():
            stripped = line.strip()
            if stripped.startswith("{{صندوق كرة قدم"):
                current = []
                continue
            if current is not None:
                if stripped == "}}":
                    blocks.append(current)
                    current = None
                else:
                    current.append(line)

        for index, block in enumerate(blocks):
            fields: Dict[str, str] = {}
            for line in block:
                stripped = line.strip()
                if not stripped.startswith("|") or "=" not in stripped:
                    continue
                key, value = stripped[1:].split("=", 1)
                fields[key.strip()] = value.strip()

            home_text = arabic_link_text(fields.get("فريق1", ""))
            away_text = arabic_link_text(fields.get("فريق2", ""))
            home_alias = SAUDI_SUPER_CUP_TEAM_ALIASES.get(home_text)
            away_alias = SAUDI_SUPER_CUP_TEAM_ALIASES.get(away_text)
            if not home_alias or not away_alias:
                continue

            home_row = teams_by_name.get(
                normalize_team_name(home_alias)
            )
            away_row = teams_by_name.get(
                normalize_team_name(away_alias)
            )
            if not home_row or not away_row:
                continue

            game_date = parse_arabic_date(fields.get("تاريخ", ""))
            time_match = re.search(
                r"(\d{1,2}):(\d{2})",
                fields.get("وقت", ""),
            )
            if game_date is None or time_match is None:
                continue

            # Matches are listed in Saudi local time (UTC+3).
            kickoff = datetime(
                game_date.year,
                game_date.month,
                game_date.day,
                int(time_match.group(1)),
                int(time_match.group(2)),
                tzinfo=timezone(timedelta(hours=3)),
            ).astimezone(timezone.utc)
            if kickoff < now - timedelta(days=45) or kickoff > horizon:
                continue

            stage = "Final" if index >= 2 else "Semi-final"
            result.append({
                "fixture_id": (
                    f"wikipedia-saudi-super-cup-"
                    f"{page_year}-{index + 1}"
                ),
                "kickoff_utc": utc_iso(kickoff),
                "tournament": "Saudi Super Cup",
                "country": "Saudi Arabia",
                "stage": stage,
                "season": page_year,
                "league_id": SAUDI_SUPER_CUP_LEAGUE_SLUG,
                "league_slug": SAUDI_SUPER_CUP_LEAGUE_SLUG,
                "home_team_id": home_row["id"],
                "home_team": home_row["name"],
                "home_team_code": home_row.get("code", "XXX"),
                "away_team_id": away_row["id"],
                "away_team": away_row["name"],
                "away_team_code": away_row.get("code", "XXX"),
            })

    logging.info(
        "Saudi Super Cup: %s matches from Wikipedia",
        len(result),
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch upcoming football fixtures from ESPN."
    )
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        help=(
            "How many days ahead to include within the current season "
            "(default: 365). Past matches from the current season are "
            "always included."
        ),
    )
    parser.add_argument(
        "--output",
        default=DEFAULT_OUTPUT,
        help="Output JSON path.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help="Number of parallel ESPN requests (default: 24).",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
    )

    now = datetime.now(timezone.utc)
    horizon = now + timedelta(days=args.days)
    output_path = Path(args.output)

    references: List[Tuple[str, str]] = []
    season_windows: Dict[str, Tuple[datetime, datetime]] = {}
    seen_events: Set[str] = set()

    for slug in LEAGUES:
        season = load_current_season(slug)
        if season is None:
            logging.warning(
                "%s: current season metadata unavailable; using future window",
                slug,
            )
            window_start = now
            window_end = horizon
        else:
            window_start, season_end, season_year = season
            if season_end < now:
                logging.info(
                    "%s: current ESPN season ended %s; skipping",
                    slug,
                    season_end.date().isoformat(),
                )
                continue

            window_end = min(season_end, horizon)
            if season_year is not None:
                logging.info(
                    "%s: current season %s (%s — %s)",
                    slug,
                    season_year,
                    window_start.date().isoformat(),
                    window_end.date().isoformat(),
                )
            else:
                logging.info(
                    "%s: current season window %s — %s",
                    slug,
                    window_start.date().isoformat(),
                    window_end.date().isoformat(),
                )

        if window_end < window_start:
            logging.info("%s: no current-season matches in window", slug)
            continue

        season_windows[slug] = (window_start, window_end)
        logging.info("Loading event list for %s", slug)
        refs = load_event_references(slug, window_start, window_end)
        logging.info("%s: %s event references", slug, len(refs))
        for reference in refs:
            marker = "/events/"
            if marker not in reference:
                continue
            event_id = reference.split(marker, 1)[1].split("?", 1)[0]
            if event_id in seen_events:
                continue
            seen_events.add(event_id)
            references.append((slug, event_id))

    logging.info("Fetching %s event details", len(references))

    matches: List[Dict[str, Any]] = []
    team_directory: Dict[str, Dict[str, Any]] = {}
    unknown_team_context: Dict[str, Tuple[str, int]] = {}
    successful_details = 0
    completed = 0
    workers = max(1, min(args.workers, 48))

    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_map = {
            executor.submit(load_event, slug, event_id): slug
            for slug, event_id in references
        }

        for future in as_completed(future_map):
            slug = future_map[future]
            completed += 1
            try:
                event = future.result()
            except Exception as error:  # keep other events usable
                logging.warning("Event request failed: %s", error)
                event = None

            if not event:
                continue
            successful_details += 1

            collect_event_teams(
                event,
                slug,
                team_directory,
                unknown_team_context,
            )

            tournament, country, _ = LEAGUES[slug]
            window_start, window_end = season_windows[slug]
            parsed = parse_event(
                event,
                slug,
                tournament,
                country,
                window_start,
                window_end,
            )
            if parsed is not None:
                matches.append(parsed)

            if completed % 250 == 0:
                logging.info(
                    "Events: %s/%s, matches: %s",
                    completed,
                    len(references),
                    len(matches),
                )

    missing_team_ids = [
        team_id
        for team_id, row in team_directory.items()
        if not row.get("country") and team_id in unknown_team_context
    ]

    if missing_team_ids:
        logging.info(
            "Fetching countries for %s teams",
            len(missing_team_ids),
        )

        def resolve_country(team_id: str) -> Tuple[str, str]:
            slug, season = unknown_team_context[team_id]
            return team_id, load_team_country(slug, season, team_id)

        with ThreadPoolExecutor(max_workers=16) as executor:
            for team_id, country in executor.map(
                resolve_country,
                missing_team_ids,
            ):
                if country:
                    team_directory[team_id]["country"] = country

    if not matches and successful_details == 0:
        logging.error("No successful ESPN requests; keeping the previous JSON.")
        return 1

    matches.extend(
        collect_saudi_super_cup_matches(
            now,
            horizon,
            team_directory,
        )
    )

    matches.sort(
        key=lambda item: (
            item["kickoff_utc"],
            item["tournament"] or "",
            item["fixture_id"],
        )
    )

    output = {
        "generated_at": utc_iso(now),
        "timezone": "UTC",
        "source": "ESPN + Wikipedia",
        "upcoming_days": args.days,
        "include_past": True,
        "season_only": True,
        "teams": sorted(
            team_directory.values(),
            key=lambda row: row.get("name") or "",
        ),
        "matches": matches,
    }

    write_json(output_path, output)
    logging.info(
        "Wrote %s matches to %s (requests: %s)",
        len(matches),
        output_path,
        _request_count,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
