from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

LOG = logging.getLogger("apartment_bot")
HEADERS = {
    "User-Agent": "BerlinApartmentAlerts/1.0 (personal housing search; contact: local user)",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.6",
}

MAX_WARM_RENT = 800.0
MIN_AREA = 30.0

# These postcode groups are used as a fallback if an ad does not name its Ortsteil.
# Postcode boundaries do not always match Ortsteil boundaries, so textual place
# names take priority and postcode-only matches are intentionally broad.
ZIP_CODES = {
    "friedrichshain": {"10243", "10245", "10247", "10249"},
    "kreuzberg": {"10961", "10963", "10965", "10967", "10969", "10997", "10999"},
    "prenzlauer berg": {"10405", "10407", "10409", "10435", "10437", "10439"},
    "mitte": {"10115", "10117", "10119", "10178", "10179"},
    "moabit": {"10551", "10553", "10555", "10557", "10559"},
    "hansaviertel": {"10557"},
    "tiergarten": {"10785", "10787", "10789"},
    "wedding": {"13347", "13349", "13351", "13353", "13355", "13357"},
    "gesundbrunnen": {"13355", "13357", "13359"},
    "schöneberg": {"10777", "10779", "10781", "10783", "10823", "10825", "10827", "10829"},
    "friedenau": {"12159", "12161", "12163", "14197"},
    "tempelhof": {"12099", "12101", "12103", "12105", "12109"},
    "charlottenburg": {"10585", "10587", "10589", "10623", "10625", "10627", "10629"},
    "wilmersdorf": {"10707", "10709", "10711", "10713", "10715", "10717", "10719"},
    "neukölln": {"12043", "12045", "12047", "12049", "12051", "12053", "12055", "12057", "12059"},
}
TARGET_PLACES = set(ZIP_CODES)
TARGET_DISTRICTS = {
    "Friedrichshain-Kreuzberg", "Mitte", "Tempelhof-Schöneberg",
    "Charlottenburg-Wilmersdorf", "Neukölln",
}

SOURCES = [
    ("degewo", "https://www.degewo.de/immosuche"),
    ("GESOBAU", "https://www.gesobau.de/mieten/wohnungssuche/"),
    ("Gewobag", "https://www.gewobag.de/fuer-mietinteressentinnen/mietangebote/?objekttyp%5B0%5D=wohnung"),
    ("HOWOGE", "https://www.howoge.de/immobiliensuche/wohnungssuche.html"),
    ("WBM", "https://www.wbm.de/wohnungen-berlin/angebote"),
    ("HomesK", "https://www.homesk.de/Rent/RentalFlats"),
    ("Living in Berlin", "https://www.livinginberlin.de/blog/angebote/mieten"),
    ("Covivio", "https://www.covivio.immo/wohnen/immobilie-finden/"),
    ("Vonovia / Deutsche Wohnen", "https://www.vonovia.de/meine-stadt/wohnungen-in-berlin"),
    ("Adler Group", "https://www.adler-group.com/suche/wohnung"),
]


@dataclass
class Listing:
    source: str
    title: str
    url: str
    text: str
    location: str
    address: str | None
    rent: float
    area: float
    listing_id: str
    legacy_id: str
    map_query: str


def normalize(value: str) -> str:
    value = value.lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    return re.sub(r"[^a-z0-9]+", " ", value).strip()


def is_target_location(text: str) -> bool:
    normalized = normalize(text)
    # Match whole place names only: substring matching "Mitte" also matches
    # words such as "unmittelbarer", which caused out-of-area false positives.
    for place in TARGET_PLACES:
        if re.search(rf"\b{re.escape(normalize(place))}\b", normalized):
            return True
    if any(re.search(rf"\b{re.escape(normalize(district))}\b", normalized) for district in TARGET_DISTRICTS):
        return True
    zips = set(re.findall(r"\b\d{5}\b", text))
    return any(zip_code in zips for codes in ZIP_CODES.values() for zip_code in codes)
def is_swap_listing(title: str, text: str) -> bool:
    combined = normalize(f"{title} {text}")
    return bool(re.search(r"\b(?:wohnungstausch|tauschwohnung|tauschboerse|tauschgesuch|tauschangebot|tausch|tausche|tauschen)\b", combined))


def is_part_time_listing(title: str, text: str) -> bool:
    combined = normalize(f"{title} {text}")
    return bool(re.search(r"\b(?:pendlerwohnung|teilzeit nur|(?:ca )?\d+ tage(?: berlin)? monat)\b", combined))


def labeled_number(text: str, labels: str, unit: str) -> float | None:
    pattern = rf"(?:{labels})\s*[:\-]?\s*([\d.]+(?:,\d+)?)\s*{unit}"
    match = re.search(pattern, text, flags=re.I)
    return float(match.group(1).replace(".", "").replace(",", ".")) if match else None


def extract_rent(text: str) -> float | None:
    # Do not guess that an unlabeled price is warm rent. Kleinanzeigen often
    # exposes cold rent in the result price field.
    amount = r"(?:ab\s*)?([\d.]+(?:,\d+)?)\s*(?:€|EUR)"
    label = re.search(
        rf"(?:Warmmiete|Gesamtmiete|Bruttomiete|Miete\s*warm)\s*[:|\-]?\s*{amount}",
        text,
        flags=re.I,
    )
    if label:
        return float(label.group(1).replace(".", "").replace(",", "."))
    reverse_label = re.search(
        rf"{amount}\s*(?:Warmmiete|Gesamtmiete|Bruttomiete)",
        text,
        flags=re.I,
    )
    if reverse_label:
        return float(reverse_label.group(1).replace(".", "").replace(",", "."))
    # Some private ads write the amount followed by an explicit "warm" marker.
    marker = re.search(r"([\d.]+(?:,\d+)?)\s*(?:€|EUR)\s*(?:warm|Warmmiete|inkl(?:usive)?\.?\s*Nebenkosten)", text, flags=re.I)
    return float(marker.group(1).replace(".", "").replace(",", ".")) if marker else None


def extract_gesobau_rent(text: str) -> float | None:
    """GESOBAU's result cards show the total rent without a text label."""
    match = re.search(r"(?<![\d.,])([\d.]+,\d{2})\s*€", text)
    return float(match.group(1).replace(".", "").replace(",", ".")) if match else None


def extract_area(text: str) -> float | None:
    match = re.search(r"([\d.]+(?:,\d+)?)\s*(?:m²|m2|qm)", text, flags=re.I)
    return float(match.group(1).replace(".", "").replace(",", ".")) if match else None


def extract_location(text: str) -> str:
    # Return a short matching place/postcode string for the Telegram card.
    normalized = normalize(text)
    for place in sorted(TARGET_PLACES, key=len, reverse=True):
        if re.search(rf"\b{re.escape(normalize(place))}\b", normalized):
            return place.title()
    for match in re.finditer(r"\b\d{5}\b", text):
        if is_target_location(match.group(0)):
            return match.group(0)
    return "Berlin (Ortsteil aus Anzeige)"
def extract_address(text: str) -> str | None:
    # Prefer the value after an explicit address label. Listing pages often
    # concatenate fields such as "Bezirk ... Adresse Prenzlauer Allee 124".
    labeled = re.search(r"\b(?:adresse|anschrift)\s*[:\-]?\s*(.+)", text, flags=re.I)
    address_text = labeled.group(1) if labeled else text
    match = re.search(
        r"\b([\wÄÖÜäöüß.'-]+(?:\s+[\wÄÖÜäöüß.'-]+){0,4}\s+(?:straße|strasse|str\.?|weg|platz|allee|damm|ufer|chaussee|ring|gasse|stieg|steig|promenade)\s+\d+[a-z]?(?:[-/]\d+[a-z]?)?(?:\s*,?\s*\d{5}\s+Berlin)?)(?=$|[,;/])",
        address_text,
        flags=re.I,
    )
    if not match:
        return None
    return " ".join(match.group(1).split()).rstrip(" ,;/")

def extract_map_query(text: str, location: str) -> str:
    address = extract_address(text)
    query = address or f"{location}, Berlin"
    if "berlin" not in normalize(query):
        query += ", Berlin"
    return f"https://www.google.com/maps/search/?api=1&query={quote_plus(query)}"
def legacy_listing_id(url: str, title: str, text: str) -> str:
    path = urlparse(url).path.rstrip("/")
    match = re.search(r"(?:angebote|expose|exposee|immobilie|anzeige|wohnung)[/-]?([0-9]{5,})", path, re.I)
    if match:
        return f"{urlparse(url).netloc}:{match.group(1)}"
    digest = hashlib.sha256(f"{path}|{title}|{text[:160]}".encode("utf-8")).hexdigest()[:20]
    return f"{urlparse(url).netloc}:{digest}"


def listing_id(url: str, title: str, text: str) -> str:
    path = urlparse(url).path.rstrip("/")
    # Gewobag uses object codes such as 0100-01607-1302-0509 in its detail URL.
    # Repeated cards can carry different query strings or surrounding text.
    match = re.search(r"/(?:mietangebote|angebote)/((?:[0-9]{4,}-){2,}[0-9]{3,})/?$", path, re.I)
    if match:
        return f"{urlparse(url).netloc}:{match.group(1)}"
    return legacy_listing_id(url, title, text)


def fetch_source(session: requests.Session, source: str, url: str) -> list[Listing]:
    response = session.get(url, headers=HEADERS, timeout=25)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    candidates: dict[str, Listing] = {}
    visited_links: set[str] = set()
    counts = {"links": 0, "cards": 0, "in_area": 0, "with_rent_area": 0, "matching": 0}
    for anchor in soup.select("a[href]"):
        href = urljoin(url, anchor.get("href", ""))
        parsed_href = urlparse(href)
        if parsed_href.scheme not in {"http", "https"} or not parsed_href.netloc:
            continue
        # Some Gewobag cards wrap their gallery photos in links. Those links
        # were mistaken for separate ads, producing duplicate alerts whose
        # "Anzeige öffnen" target was an image. Only accept Gewobag detail URLs.
        if source == "Gewobag" and not re.search(
            r"/(?:mietangebote|angebote)/(?:[0-9]{4,}-){2,}[0-9]{3,}/?$",
            parsed_href.path,
            re.I,
        ):
            continue
        if re.search(r"\.(?:jpe?g|png|gif|webp|avif|svg)(?:$)", parsed_href.path, re.I):
            continue
        href = parsed_href._replace(fragment="").geturl()
        if href in visited_links:
            continue
        visited_links.add(href)
        counts["links"] += 1
        title = " ".join(anchor.get_text(" ", strip=True).split())
        card = None
        for parent in anchor.parents:
            class_text = " ".join(parent.get("class", [])) if hasattr(parent, "get") else ""
            candidate_text = " ".join(parent.get_text(" ", strip=True).split()) if hasattr(parent, "get_text") else ""
            if len(candidate_text) > 1600:
                break
            if len(candidate_text) >= 50 and extract_area(candidate_text) is not None and "€" in candidate_text:
                card = parent
                break
        # degewo result cards can omit price and area even though the detail page
        # contains complete data. Keep detail links as candidates and inspect them.
        is_degewo_detail = source == "degewo" and "/immosuche/details/" in urlparse(href).path
        if card is None and not is_degewo_detail:
            continue
        if card is not None:
            counts["cards"] += 1
            text = " ".join(card.get_text(" ", strip=True).split())
        else:
            text = title
        if is_swap_listing(title, text) or is_part_time_listing(title, text):
            continue
        if not is_target_location(f"{title} {text} {href}"):
            continue
        counts["in_area"] += 1
        rent = extract_rent(text)
        if rent is None and source == "GESOBAU":
            rent = extract_gesobau_rent(text)
        area = extract_area(text)
        if (source in {"Kleinanzeigen", "WG-Gesucht", "Living in Berlin", "Covivio"} or is_degewo_detail) and (rent is None or area is None):
            try:
                detail_response = session.get(href, headers=HEADERS, timeout=20)
                detail_response.raise_for_status()
                detail_soup = BeautifulSoup(detail_response.text, "html.parser")
                detail_text = " ".join(detail_soup.get_text(" ", strip=True).split())
                text = detail_text
                # Never treat a per-room price as the whole apartment's rent.
                if not re.search(r"\b(?:pro\s+Zimmer|je\s+Zimmer|Zimmermiete)\b", detail_text, re.I):
                    rent = rent or extract_rent(detail_text)
                    area = area or extract_area(detail_text)
            except requests.RequestException as exc:
                LOG.debug("Could not inspect Kleinanzeigen detail page %s: %s", href, exc)
        if is_swap_listing(title, text) or is_part_time_listing(title, text):
            continue
        if re.search(r"\b(?:WBS erforderlich|WBS notwendig|nur mit WBS|WBS\s*\d{2,3})\b", text, re.I):
            continue
        if rent is not None and area is not None:
            counts["with_rent_area"] += 1
        if rent is None or area is None or rent > MAX_WARM_RENT or area < MIN_AREA:
            continue
        heading = card.find(["h1", "h2", "h3", "h4"])
        card_title = " ".join(heading.get_text(" ", strip=True).split()) if heading else title
        if len(card_title) < 5 or len(card_title) > 180:
            card_title = text[:160]
        key = listing_id(href, card_title, text)
        legacy_key = legacy_listing_id(href, card_title, text)
        location = extract_location(text)
        address = extract_address(text)
        if address:
            LOG.debug("%s: address found on listing card: %s", source, address)
        else:
            # Several providers show only the Ortsteil on result cards and put
            # the street address on the individual listing page. Inspect only
            # listings that already passed all user filters.
            try:
                detail_response = session.get(href, headers=HEADERS, timeout=12)
                detail_response.raise_for_status()
                detail_soup = BeautifulSoup(detail_response.text, "html.parser")
                detail_text = " ".join(detail_soup.get_text(" ", strip=True).split())
                address = extract_address(detail_text)
                if address:
                    LOG.info("%s: exact address found on detail page: %s", source, address)
            except requests.RequestException as exc:
                LOG.debug("%s: could not read detail page for address: %s", source, exc)
        candidates[key] = Listing(
            source=source,
            title=card_title[:180],
            url=href,
            text=text[:1200],
            location=location,
            address=address,
            rent=rent,
            area=area,
            listing_id=key,
            legacy_id=legacy_key,
            map_query=extract_map_query(text, location),
        )
    counts["matching"] = len(candidates)
    LOG.info("%s: %d links, %d listing cards, %d in target area, %d with rent+area, %d matching", source, counts["links"], counts["cards"], counts["in_area"], counts["with_rent_area"], counts["matching"])
    return list(candidates.values())


def read_state(path: Path) -> dict[str, int]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        LOG.warning("State file could not be read; starting with an empty seen list")
        return {}


def write_state(path: Path, state: dict[str, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def send_telegram(token: str, chat_id: str, item: Listing) -> None:
    message = (
        f"🏠 <b>{escape_html(item.title)}</b>\n"
        f"📍 {escape_html(item.address or item.location)} · {item.area:g} m²\n"
        f"💶 {item.rent:.2f} € warm\n"
        f"🔎 {escape_html(item.source)}\n"
        f"<a href=\"{escape_html(item.map_query)}\">📍 In Google Maps öffnen</a>\n"
        f"<a href=\"{escape_html(item.url)}\">Anzeige öffnen</a>"
    )
    response = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": message, "parse_mode": "HTML", "disable_web_page_preview": True},
        timeout=20,
    )
    response.raise_for_status()
    if not response.json().get("ok"):
        raise RuntimeError("Telegram rejected the message")


def escape_html(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def discover_chat(token: str, notify_chat: bool = False) -> None:
    result = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=20)
    result.raise_for_status()
    updates = result.json().get("result", [])
    ids = [str(update["message"]["chat"]["id"]) for update in updates if update.get("message", {}).get("chat", {}).get("id") is not None]
    if not ids:
        print("Noch keine Nachricht gefunden. Öffne deinen Bot in Telegram, sende /start und führe den Befehl erneut aus.")
        return
    chat_id = ids[-1]
    if notify_chat:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": f"Kiezradar-Einrichtung: Deine Chat-ID lautet {chat_id}. Hinterlege sie in GitHub als Secret TELEGRAM_CHAT_ID."},
            timeout=20,
        )
        response.raise_for_status()
        print("Chat-ID wurde dir per Telegram geschickt.")
        return
    print("Chat-ID: " + chat_id)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--discover-chat", action="store_true", help="Find chat ID(s) from recent messages to this bot")
    parser.add_argument("--notify-chat-id", action="store_true", help="Send the discovered chat ID to that Telegram chat")
    args = parser.parse_args()
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    configured_chat_ids = os.getenv("TELEGRAM_CHAT_IDS", "").strip() or os.getenv("TELEGRAM_CHAT_ID", "").strip()
    chat_ids = list(dict.fromkeys(value.strip() for value in configured_chat_ids.split(",") if value.strip()))
    if not token:
        LOG.error("Set TELEGRAM_BOT_TOKEN")
        return 2
    if args.discover_chat:
        discover_chat(token, notify_chat=args.notify_chat_id)
        return 0
    if not chat_ids:
        LOG.error("Set TELEGRAM_CHAT_IDS or TELEGRAM_CHAT_ID")
        return 2

    session = requests.Session()
    retry = Retry(
        total=2,
        connect=2,
        read=2,
        status=2,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.mount("http://", HTTPAdapter(max_retries=retry))
    state_path = Path(os.getenv("BOT_STATE_FILE", "state/seen.json"))
    seen = read_state(state_path)
    now = int(time.time())
    sent_count = 0
    for source, url in SOURCES:
        try:
            for item in fetch_source(session, source, url):
                if item.listing_id in seen or item.legacy_id in seen:
                    continue
                for recipient_chat_id in chat_ids:
                    recipient_key = f"recipient:{recipient_chat_id}:{item.listing_id}"
                    if recipient_key in seen:
                        continue
                    send_telegram(token, recipient_chat_id, item)
                    seen[recipient_key] = now
                    write_state(state_path, seen)
                    LOG.info("Telegram notification sent to configured chat: %s (%s)", item.title, item.source)
                    time.sleep(1)
                # Retain shared keys for compatibility with the existing state
                # file and so completed listings are skipped before recipient checks.
                seen[item.listing_id] = now
                if item.legacy_id != item.listing_id:
                    seen[item.legacy_id] = now
                sent_count += 1
        except requests.RequestException as exc:
            LOG.warning("Could not fetch/send source %s: %s", source, exc)
        except Exception:
            LOG.exception("Unexpected problem with %s", source)
    # Retain only 120 days of IDs to keep the state file small.
    seen = {key: timestamp for key, timestamp in seen.items() if isinstance(timestamp, int) and timestamp >= now - 120 * 86400}
    state_path.parent.mkdir(parents=True, exist_ok=True)
    write_state(state_path, seen)
    LOG.info("New notifications sent in this run: %d", sent_count)
    return 0


if __name__ == "__main__":
    sys.exit(main())
