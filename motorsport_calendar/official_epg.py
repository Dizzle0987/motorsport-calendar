from __future__ import annotations

import html
import json
import re
import logging
import unicodedata
from copy import deepcopy
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from html.parser import HTMLParser

from .model import Event, ROME

ORF_EPG = "https://tv.orf.at/program/orf1/index.html"
SERVUS_EPG = "https://www.servustv.com/de/epg"
TVHEUTE_BASE = "https://tvheute.at"
TVINFO_BASE = "https://www.tvinfo.de/tv-programm"
SKY_F1 = "https://programmi.sky.it/sport/motori/formula-1"
SKY_MOTOGP = "https://programmi.sky.it/sport/motori/motogp"
EPG_LOOKAHEAD_DAYS = 35

# Stable official Programmi Sky pages. Their contents are refreshed for the
# current edition, so the same URLs remain useful in later seasons.
SKY_GUIDES = {
    "Formula 1": {
        "dutch": f"{SKY_F1}/dove-vedere-f1-olanda-programmazione",
        "netherlands": f"{SKY_F1}/dove-vedere-f1-olanda-programmazione",
        "italian": f"{SKY_F1}/dove-vedere-f1-italia-programmazione",
        "monza": f"{SKY_F1}/dove-vedere-f1-italia-programmazione",
        "madrid": f"{SKY_F1}/dove-vedere-f1-madrid-programmazione",
        "azerbaijan": f"{SKY_F1}/dove-vedere-f1-azerbaijan-programmazione",
        "singapore": f"{SKY_F1}/dove-vedere-f1-singapore-programmazione",
        "united states": f"{SKY_F1}/dove-vedere-f1-stati-uniti-programmazione",
        "mexico": f"{SKY_F1}/dove-vedere-f1-messico-programmazione",
        "las vegas": f"{SKY_F1}/dove-vedere-f1-las-vegas-programmazione",
        "brazil": f"{SKY_F1}/dove-vedere-f1-brasile-programmazione",
        "qatar": f"{SKY_F1}/dove-vedere-f1-qatar-programmazione",
        "abu dhabi": f"{SKY_F1}/dove-vedere-f1-abu-dhabi-programmazione",
    },
    "MotoGP": {
        "aragon": f"{SKY_MOTOGP}/dove-vedere-orari-motogp-gp-aragon",
        "san marino": f"{SKY_MOTOGP}/dove-vedere-orari-motogp-gp-san-marino",
        "austria": f"{SKY_MOTOGP}/dove-vedere-orari-motogp-gp-austria",
        "japan": f"{SKY_MOTOGP}/dove-vedere-orari-motogp-gp-giappone",
        "indonesia": f"{SKY_MOTOGP}/dove-vedere-orari-motogp-gp-indonesia",
        "australia": f"{SKY_MOTOGP}/dove-vedere-orari-motogp-gp-australia",
        "malaysia": f"{SKY_MOTOGP}/dove-vedere-orari-motogp-gp-malesia",
        "portugal": f"{SKY_MOTOGP}/dove-vedere-orari-motogp-gp-portogallo",
        "valencia": f"{SKY_MOTOGP}/dove-vedere-orari-motogp-gp-valencia",
    },
}

ITALIAN_MONTHS = {
    "gennaio": 1, "febbraio": 2, "marzo": 3, "aprile": 4,
    "maggio": 5, "giugno": 6, "luglio": 7, "agosto": 8,
    "settembre": 9, "ottobre": 10, "novembre": 11, "dicembre": 12,
}

SKY_COUNTRY_NAMES = {
    "japan": "giappone", "china": "cina", "thailand": "thailandia",
    "argentina": "argentina", "brazil": "brasile", "spain": "spagna",
    "france": "francia", "italy": "italia", "germany": "germania",
    "netherlands": "olanda", "united kingdom": "gran-bretagna", "great britain": "gran-bretagna",
    "czech republic": "repubblica-ceca", "czechia": "repubblica-ceca",
    "hungary": "ungheria", "belgium": "belgio", "austria": "austria",
    "portugal": "portogallo", "malaysia": "malesia", "australia": "australia",
    "mexico": "messico", "united states": "stati-uniti", "usa": "stati-uniti",
    "saudi arabia": "arabia-saudita", "bahrain": "bahrain", "canada": "canada",
}

HEADERS = {
    "User-Agent": "MotorsportCalendar/1.0 (+https://dizzle0987.github.io/motorsport-calendar/)",
    "Accept-Language": "it-IT,it;q=0.9,de;q=0.8,en;q=0.7",
}


def _get(url: str) -> str:
    request = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(request, timeout=25) as response:
        return response.read().decode("utf-8", errors="replace")


class _OrfParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.programmes: list[dict] = []
        self.day_links: dict[str, str] = {}
        self.current: dict | None = None
        self.capture_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        href = values.get("href", "") or ""
        match = re.search(r"day-(\d{2})-(\d{2})-(\d{4})", href)
        if tag == "a" and match:
            self.day_links[f"{match[3]}-{match[2]}-{match[1]}"] = urllib.parse.urljoin(ORF_EPG, href)
        classes = (values.get("class", "") or "").split()
        if tag == "li" and "broadcast" in classes and values.get("data-start-time"):
            self.current = {
                "start": values["data-start-time"],
                "end": values.get("data-end-time", ""),
                "title": "",
            }
        if self.current is not None and tag == "div" and ({"series-title", "episode-title"} & set(classes)):
            self.capture_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "div":
            self.capture_title = False
        if tag == "li" and self.current is not None:
            self.programmes.append(self.current)
            self.current = None

    def handle_data(self, data: str) -> None:
        if self.current is not None and self.capture_title and data.strip():
            self.current["title"] += " " + data.strip()


def parse_orf_epg(text: str) -> tuple[list[dict], dict[str, str]]:
    parser = _OrfParser()
    parser.feed(text)
    return parser.programmes, parser.day_links


def parse_servus_epg(text: str) -> list[dict]:
    """Extract the official server-rendered ServusTV EPG cards."""
    # Next.js serialises the cards inside RSC strings. Limiting every match to
    # one object prevents a title from being paired with a later programme.
    pattern = re.compile(
        r'\\"title\\":\\"(?P<title>(?:[^\\]|\\.)*?)\\"(?:(?!\},\{).)*?'
        r'\\"start_time\\":\\"(?P<start>[^\\"]+)\\"(?:(?!\},\{).)*?'
        r'\\"end_time\\":\\"(?P<end>[^\\"]+)\\"', re.S,
    )
    rows: list[dict] = []
    for match in pattern.finditer(text):
        try:
            title = json.loads('"' + match["title"] + '"')
        except json.JSONDecodeError:
            title = html.unescape(match["title"].replace('\\"', '"'))
        rows.append({"title": title, "start": match["start"], "end": match["end"]})
    return rows


def _session_matches(event: Event, title: str) -> bool:
    value = title.casefold()
    if event.competition == "Formula 1" and not any(x in value for x in ("formel 1", "formula 1", "f1")):
        return False
    if event.competition == "MotoGP":
        if "motogp" not in value:
            return False
        # TV listings prefix every class with the weekend brand "MotoGP".
        # Reject an explicitly labelled Moto2/Moto3 programme so it cannot be
        # selected for a premier-class session.
        if re.search(r"\bmoto[23]\s*:", value):
            return False
    if event.session == "Sprint Qualifying":
        return "sprint" in value and any(x in value for x in ("qual", "shootout"))
    if event.session == "Sprint":
        return "sprint" in value and not any(x in value for x in ("qual", "shootout"))
    if event.session in {"Qualifiche", "Q1", "Q2"}:
        return any(x in value for x in ("qual", "q1", "q2")) and "sprint" not in value
    if event.session == "Gara":
        return any(x in value for x in ("rennen", "gara", "race", "grand prix", "gp "))
    if event.session in {"FP1", "FP2", "FP3", "Prove libere", "Practice"}:
        return any(x in value for x in ("training", "practice", "prove libere", event.session.casefold()))
    return False


def apply_epg(
    events: list[Event], programmes: list[dict], broadcaster: str, source: str,
    *, only_missing: bool = False, allow_reassignment: bool = False,
) -> list[Event]:
    for event in events:
        if not event.is_timed:
            continue
        if not allow_reassignment and broadcaster.casefold() not in event.broadcaster_at.casefold():
            continue
        if only_missing and event.broadcast_time_at:
            continue
        candidates = []
        for row in programmes:
            if not _session_matches(event, row.get("title", "")):
                continue
            try:
                start = datetime.fromisoformat(row["start"].replace("Z", "+00:00")).astimezone(ROME)
                end = datetime.fromisoformat(row["end"].replace("Z", "+00:00")).astimezone(ROME)
            except (KeyError, ValueError):
                continue
            if start.date() == event.start_dt.date() and event.start_dt - timedelta(hours=2) <= start <= event.start_dt + timedelta(minutes=10) and end >= event.start_dt:
                candidates.append((start, row.get("source", source)))
        if candidates:
            start, selected_source = min(candidates, key=lambda item: item[0])
            if allow_reassignment:
                event.broadcaster_at = (
                    "ORF 1 / ORF ON" if broadcaster == "ORF"
                    else "ServusTV / ServusTV On"
                )
                event.broadcast_type_at = "diretta"
            event.broadcast_time_at = f"dalle {start:%H:%M}"
            event.broadcaster_at_url = selected_source
    return events


def fetch_orf_epg(events: list[Event], today: date) -> list[dict]:
    relevant = {
        e.start_dt.date().isoformat() for e in events
        if e.is_timed
        and today <= e.start_dt.date() <= today + timedelta(days=EPG_LOOKAHEAD_DAYS)
    }
    index = _get(ORF_EPG)
    current, links = parse_orf_epg(index)
    rows = list(current)
    for day in sorted(relevant):
        if day in links:
            try:
                parsed, _ = parse_orf_epg(_get(links[day]))
                rows.extend(parsed)
            except (OSError, ValueError) as exc:
                logging.warning("ORF day unavailable: %s (%s)", links[day], exc)
    return rows


def fetch_servus_epg() -> list[dict]:
    return parse_servus_epg(_get(SERVUS_EPG))


TVHEUTE_CATEGORIES = (
    "SPORT", "INFO", "SHOW", "SERIE", "DOKU", "FILM", "KIDS",
    "MAGAZIN", "UNTERHALTUNG", "NACHRICHTEN",
)


def parse_tvheute_epg(text: str, event_date: date, channel: str) -> list[dict]:
    """Parse one dated TVHeute channel page into local EPG intervals."""
    page = visible_text(text)
    categories = "|".join(TVHEUTE_CATEGORIES)
    channel_pattern = re.escape(channel)
    pattern = re.compile(
        rf"(?:^|\s){channel_pattern}\s+(?:(?:{categories})\s+)?"
        rf"(?P<start>\d{{2}}:\d{{2}})\s+(?P<end>\d{{2}}:\d{{2}})\s+"
        rf"\d+'\s+(?P<title>.*?)"
        rf"(?=(?:\s{channel_pattern}\s+(?:(?:{categories})\s+)?\d{{2}}:\d{{2}})|\Z)",
        re.I | re.S,
    )
    rows: list[dict] = []
    for match in pattern.finditer(page):
        start = datetime.combine(event_date, datetime.strptime(match["start"], "%H:%M").time(), ROME)
        end = datetime.combine(event_date, datetime.strptime(match["end"], "%H:%M").time(), ROME)
        if end <= start:
            end += timedelta(days=1)
        rows.append({
            "title": " ".join(match["title"].split()),
            "start": start.isoformat(),
            "end": end.isoformat(),
        })
    return rows


def fetch_tvheute_epg(events: list[Event], today: date, broadcaster: str) -> tuple[list[dict], str]:
    """Fetch the dated Austrian TV guide used only as a resilient fallback."""
    if broadcaster == "ORF":
        channel, slug = "ORF1", "orf1-programm"
    else:
        channel, slug = "ServusTV", "servustv-programm"
    dates = sorted({
        event.start_dt.date() for event in events
        if event.is_timed
        and today <= event.start_dt.date() <= today + timedelta(days=EPG_LOOKAHEAD_DAYS)
        and not event.broadcast_time_at
    })
    rows: list[dict] = []
    for event_date in dates:
        url = f"{TVHEUTE_BASE}/{slug}/{event_date:%d-%m-%Y}-im-tv"
        try:
            parsed = parse_tvheute_epg(_get(url), event_date, channel)
            for row in parsed:
                row["source"] = url
            rows.extend(parsed)
        except (OSError, ValueError) as exc:
            logging.warning("Austrian fallback unavailable: %s (%s)", url, exc)
            continue
    return rows, f"{TVHEUTE_BASE}/{slug}/heute-im-tv"


class _TvInfoParser(HTMLParser):
    """Collect table rows; TVinfo places each of four dates in one column."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self.row: list[str] | None = None
        self.cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self.row = []
        elif tag in {"td", "th"} and self.row is not None:
            self.cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self.row is not None and self.cell is not None:
            self.row.append(" ".join(" ".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.row:
                self.rows.append(self.row)
            self.row = None

    def handle_data(self, data: str) -> None:
        if self.cell is not None and data.strip():
            self.cell.append(data.strip())


def parse_tvinfo_epg(text: str, event_date: date) -> list[dict]:
    """Read the requested date column of a TVinfo channel page."""
    parser = _TvInfoParser()
    parser.feed(text)
    rows: list[dict] = []
    column_dates: dict[int, date] = {}
    for table_row in parser.rows:
        if not table_row:
            continue
        # A dated TVinfo URL still returns a four-day grid.  The requested
        # date can be in any column (for example Sunday is commonly second),
        # and the date header is repeated between parts of the schedule.
        header_dates: list[tuple[int, int, int]] = []
        for column, value in enumerate(table_row):
            match = re.search(r"\b(?:Mo|Di|Mi|Do|Fr|Sa|So)\s+(\d{1,2})\.(\d{1,2})\.", value, re.I)
            if match:
                header_dates.append((column, int(match.group(1)), int(match.group(2))))
        if len(header_dates) >= 2:
            column_dates = {}
            for column, day, month in header_dates:
                candidates = []
                for year in (event_date.year - 1, event_date.year, event_date.year + 1):
                    try:
                        candidates.append(date(year, month, day))
                    except ValueError:
                        pass
                if candidates:
                    column_dates[column] = min(candidates, key=lambda value: abs(value - event_date))
            continue
        cells = (
            ((column, table_row[column]) for column in column_dates if column < len(table_row))
            if column_dates else ((0, table_row[0]),)
        )
        for column, cell in cells:
            # TVinfo sometimes joins its HDTV badge directly to the time in
            # the server-rendered text (for example ``10:40HDTV``).
            markers = list(re.finditer(
                r"(?:^|\s)(?P<start>\d{1,2}:\d{2})(?:HDTV)?(?=\s)", cell,
                re.I,
            ))
            for index, marker in enumerate(markers):
                title_start = marker.end()
                title_end = markers[index + 1].start() if index + 1 < len(markers) else len(cell)
                title = cell[title_start:title_end].strip()
                if not title:
                    continue
                programme_day = column_dates.get(column, event_date)
                programme_time = datetime.strptime(marker["start"], "%H:%M").time()
                # The column header is the calendar date, including the
                # early-morning listings displayed at the bottom of the grid.
                if programme_day != event_date:
                    continue
                start = datetime.combine(programme_day, programme_time, ROME)
                rows.append({
                    "title": title,
                    "start": start.isoformat(),
                    # A listing page does not expose the end consistently.
                    # Three hours covers the pre-show plus matching window.
                    "end": (start + timedelta(hours=3)).isoformat(),
                })
    return rows


def fetch_tvinfo_epg(events: list[Event], today: date, broadcaster: str) -> tuple[list[dict], str]:
    """Fetch server-rendered Austrian listings, one requested date at a time."""
    slug = "orf1" if broadcaster == "ORF" else "servustv"
    dates = sorted({
        event.start_dt.date() for event in events
        if event.is_timed
        and today <= event.start_dt.date() <= today + timedelta(days=EPG_LOOKAHEAD_DAYS)
    })
    rows: list[dict] = []
    for event_date in dates:
        url = f"{TVINFO_BASE}/{slug}/{event_date:%d.%m.%Y}"
        try:
            parsed = parse_tvinfo_epg(_get(url), event_date)
            for row in parsed:
                row["source"] = url
            rows.extend(parsed)
        except (OSError, ValueError) as exc:
            logging.warning("Austrian fallback unavailable: %s (%s)", url, exc)
            continue
    return rows, f"{TVINFO_BASE}/{slug}"


class _VisibleTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hidden = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self.hidden += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"} and self.hidden:
            self.hidden -= 1

    def handle_data(self, data: str) -> None:
        if not self.hidden and data.strip():
            self.parts.append(data.strip())


def visible_text(text: str) -> str:
    if "<" not in text:
        return " ".join(text.split())
    parser = _VisibleTextParser()
    parser.feed(text)
    return " ".join(parser.parts)


def _sky_session_matches(event: Event, context: str) -> bool:
    value = context.casefold()
    if event.session == "Sprint Qualifying":
        return "sprint" in value and "qual" in value
    if event.session == "Sprint":
        return "sprint" in value and "qual" not in value
    if event.session in {"Qualifiche", "Q1", "Q2"}:
        return "qualific" in value and "sprint" not in value
    if event.session == "Gara":
        return any(x in value for x in ("gara lunga", "la gara", "gran premio"))
    if event.session in {"FP1", "Prove libere"}:
        return any(x in value for x in ("prima sessione di prove", "prime prove libere", "prove libere 1"))
    if event.session == "Practice":
        return "pre-qualific" in value or "practice" in value
    if event.session == "FP2":
        return any(x in value for x in (
            "fp2", "prove libere 2", "seconda sessione di prove", "seconde prove libere",
        ))
    if event.session == "FP3":
        return any(x in value for x in (
            "fp3", "prove libere 3", "terza sessione di prove", "terze prove libere",
            "ultima sessione di prove", "ultime prove libere",
        ))
    return False


def valid_sky_airtime(event: Event, value: str, *, lead_minutes: int = 120) -> bool:
    """A live programme must start before the session, within its pre-show window."""
    match = re.fullmatch(r"dalle ([01]\d|2[0-3]):([0-5]\d)", value)
    if not event.is_timed or not match:
        return False
    minute = int(match[1]) * 60 + int(match[2])
    # Airtimes currently store no separate broadcast date. Never reinterpret
    # a much later time on the listed date as the previous night's pre-show.
    lead = event.start_dt.hour * 60 + event.start_dt.minute - minute
    return 0 <= lead <= lead_minutes


def sky_time_for_event(event: Event, page: str) -> str:
    """Read a session time only from the dated official Sky guide text."""
    text = visible_text(page)
    lowered = text.casefold()
    day_pattern = re.compile(
        r"(?:venerd[iì]|sabato|domenica)\s+(\d{1,2})(?:\s+([a-zà]+))?",
        re.I,
    )
    markers = list(day_pattern.finditer(lowered))
    for index, marker in enumerate(markers):
        day = int(marker.group(1))
        month_name = (marker.group(2) or "").casefold()
        month = ITALIAN_MONTHS.get(month_name, event.start_dt.month)
        if day != event.start_dt.day or month != event.start_dt.month:
            continue
        end = markers[index + 1].start() if index + 1 < len(markers) else min(len(lowered), marker.end() + 700)
        segment = lowered[marker.end():end]
        time_matches = list(re.finditer(r"(?:ore|alle|dalle)\s+(\d{1,2})(?:[:.]([0-5]\d))?", segment))
        for time_index, time_match in enumerate(time_matches):
            value = f"dalle {int(time_match.group(1)):02d}:{time_match.group(2) or '00'}"
            # This page lists sessions, not long pre-shows. Reject inconsistent
            # published times and nearby labels belonging to another session.
            if not valid_sky_airtime(event, value, lead_minutes=40 if event.session == "Q2" else 10):
                continue
            previous_end = time_matches[time_index - 1].end() if time_index else 0
            next_start = time_matches[time_index + 1].start() if time_index + 1 < len(time_matches) else len(segment)
            before = segment[max(previous_end, time_match.start() - 85):time_match.start()]
            after = segment[time_match.end():min(next_start, time_match.end() + 105)]
            if (_sky_session_matches(event, after)
                    or _sky_session_matches(event, before)
                    or _sky_session_matches(event, f"{before} {after}")):
                return value
    return ""


def sky_guide_for_event(event: Event) -> str:
    value = f"{event.grand_prix} {event.circuit} {event.location} {event.country}".casefold()
    if "portuguese" in value or "portimao" in value or "portimão" in value:
        value += " portugal"
    for token, url in SKY_GUIDES.get(event.competition, {}).items():
        if token in value:
            return url
    return ""


def sky_round_page_for_event(event: Event) -> str:
    guide = sky_guide_for_event(event).rsplit("/", 1)[-1]
    if not guide:
        return ""
    token = re.sub(r"^dove-vedere-(?:orari-motogp-gp-|f1-)", "", guide)
    token = re.sub(r"-programmazione$", "", token)
    category = "formula-1" if event.competition == "Formula 1" else "motogp"
    return f"https://sport.sky.it/{category}/gp/{event.start_dt.year}/granpremio-{token}"


def sky_round_time_for_event(event: Event, page: str) -> str:
    """Read one explicitly labelled dated session from the official race hub."""
    labels = {
        "FP1": r"prove libere 1", "Prove libere": r"prove libere 1",
        "FP2": r"prove libere 2", "FP3": r"prove libere 3",
        "Practice": r"(?:practice|pre-qualifiche)",
        "Qualifiche": r"qualifiche(?: 1)?", "Q1": r"qualifiche(?: 1)?", "Q2": r"qualifiche(?: 1)?",
        "Sprint": r"(?:sprint|sprint race)", "Sprint Qualifying": r"qualifiche sprint",
        "Warm Up": r"warm up", "Gara": r"gara",
    }
    label = labels.get(event.session)
    if not label:
        return ""
    for item in re.findall(r"<li\b[^>]*>(.*?)</li>", page, re.I | re.S):
        text = visible_text(item).casefold()
        match = re.fullmatch(
            rf"{label}\s*:\s*(?:venerd[iì]|sabato|domenica)\s+(\d{{1,2}})"
            rf"(?:\s+([a-zà]+))?\s+ore\s+(\d{{1,2}})[.:]([0-5]\d)", text,
        )
        if not match or int(match[1]) != event.start_dt.day:
            continue
        if ITALIAN_MONTHS.get(match[2] or "", event.start_dt.month) != event.start_dt.month:
            continue
        value = f"dalle {int(match[3]):02d}:{match[4]}"
        if valid_sky_airtime(event, value, lead_minutes=40 if event.session == "Q2" else 10):
            return value
    return ""


def sky_programme_time_for_event(event: Event, page: str) -> str:
    """Find the dated session and its preceding pre-show in a Sky article."""
    programme_day = None
    entries: list[tuple[int, str]] = []
    day_pattern = re.compile(
        r"(?:luned[iì]|marted[iì]|mercoled[iì]|gioved[iì]|venerd[iì]|sabato|domenica)"
        r"\s+(\d{1,2})(?:\s+([a-zà]+))?", re.I,
    )
    for block in re.finditer(r"<(h[2-4]|p|li)\b[^>]*>(.*?)</\1>", page, re.I | re.S):
        tag, content = block.group(1).lower(), visible_text(block.group(2))
        dates = list(day_pattern.finditer(content))
        if dates and len(content) < 100 and tag != "li":
            marker = dates[-1]  # "Notte sabato 24-domenica 25 ottobre"
            programme_day = (
                int(marker[1]), ITALIAN_MONTHS.get((marker[2] or "").casefold(), event.start_dt.month),
            )
            continue
        if tag.startswith("h"):
            programme_day = None
        if tag != "li" or programme_day != (event.start_dt.day, event.start_dt.month):
            continue
        match = re.match(r"Ore\s+(\d{1,2})(?:[.:]([0-5]\d))?\s*:\s*(.+)", content, re.I)
        if match:
            entries.append((int(match[1]) * 60 + int(match[2] or 0), match[3]))
    session_minute = event.start_dt.hour * 60 + event.start_dt.minute
    for index, (minute, title) in enumerate(entries):
        value = title.casefold()
        if re.search(r"\bmoto[23]\b|\bf1 academy\b", value):
            continue
        matches = _sky_session_matches(event, title)
        if event.session == "Gara":
            matches = bool(re.search(r"\b(?:f1|motogp)\s*[-–—:]\s*gara\b", value))
        elif event.session == "Warm Up":
            matches = "warm up" in value and "motogp" in value
        tolerance = 40 if event.session == "Q2" else 10
        if not matches or not -tolerance <= minute - session_minute <= 10:
            continue
        start = minute
        for pre_minute, pre_title in reversed(entries[:index]):
            pre_value = pre_title.casefold()
            if not any(word in pre_value for word in ("paddock live", "grid", "pre gara", "pre-gara")):
                break
            if "post" in pre_value or not minute - 120 <= pre_minute <= start:
                break
            start = pre_minute
        value = f"dalle {start // 60:02d}:{start % 60:02d}"
        if valid_sky_airtime(event, value):
            return value
    return ""


def sky_programme_articles(event: Event, index_page: str) -> list[str]:
    """Discover current full programme articles linked by Sky's sport desk."""
    guide = sky_guide_for_event(event).rsplit("/", 1)[-1]
    token = re.sub(r"^dove-vedere-(?:orari-motogp-gp-|f1-)", "", guide)
    token = re.sub(r"-programmazione$", "", token)
    tokens = [token] if token else []
    translated = SKY_COUNTRY_NAMES.get(event.country.casefold())
    if translated:
        tokens.append(translated)
    # Discover articles even for new rounds without a preconfigured marketing
    # guide. Circuit/location names are independent of the translated GP name.
    for place in (event.location, event.country):
        slug = unicodedata.normalize("NFKD", place).encode("ascii", "ignore").decode().lower()
        slug = re.sub(r"[^a-z0-9]+", "-", slug).strip("-")
        if len(slug) >= 4:
            tokens.append(slug)
    if token == "stati-uniti":
        tokens.extend(("austin", "usa"))
    category = "formula-1" if event.competition == "Formula 1" else "motogp"
    result = set()
    for href in re.findall(r'href=["\x27]([^"\x27]+)', index_page):
        url = urllib.parse.urljoin(f"https://sport.sky.it/{category}/", html.unescape(href))
        parsed = urllib.parse.urlparse(url)
        match = re.match(rf"/{category}/(\d{{4}})/(\d{{2}})/(\d{{2}})/(.+)", parsed.path)
        if parsed.netloc != "sport.sky.it" or not match:
            continue
        try:
            published = date(int(match[1]), int(match[2]), int(match[3]))
        except ValueError:
            continue
        if (0 <= (event.start_dt.date() - published).days <= 14
                and "orari" in match[4] and any(token in match[4] for token in tokens)):
            result.add(url)
    return sorted(result, reverse=True)


def apply_sky_guides(events: list[Event], today: date) -> list[Event]:
    pages: dict[str, str] = {}

    def page(url: str) -> str:
        if url not in pages:
            try:
                pages[url] = _get(url)
            except OSError as exc:
                logging.warning("Sky schedule unavailable: %s (%s)", url, exc)
                pages[url] = ""
        return pages[url]

    for event in events:
        if not event.is_timed or not (today <= event.start_dt.date() <= today + timedelta(days=EPG_LOOKAHEAD_DAYS)):
            continue
        if "Sky Sport" not in event.broadcaster_it:
            continue
        if event.broadcast_time_it and not valid_sky_airtime(event, event.broadcast_time_it):
            logging.warning("Rejected inconsistent saved Sky airtime for %s %s: %s",
                            event.grand_prix, event.session, event.broadcast_time_it)
            event.broadcast_time_it = ""
        round_url = sky_round_page_for_event(event)
        round_time = sky_round_time_for_event(event, page(round_url)) if round_url else ""
        if round_time and (not event.broadcast_time_it or event.broadcaster_it_url.startswith(SKY_F1)
                          or event.broadcaster_it_url.startswith(SKY_MOTOGP)):
            event.broadcast_time_it = round_time
            event.broadcaster_it_url = round_url
        url = sky_guide_for_event(event)
        programme_time = sky_time_for_event(event, page(url)) if url else ""
        # A shorter marketing page must not replace a verified full programme
        # retained from the previous run when its article is temporarily absent.
        if programme_time and not event.broadcast_time_it:
            event.broadcast_time_it = programme_time
            event.broadcaster_it_url = url
        # The marketing guide lists sporting starts. The sport desk publishes
        # the full dated schedule, including the pre-show, in linked articles.
        category = "formula-1" if event.competition == "Formula 1" else "motogp"
        index_url = f"https://sport.sky.it/{category}"
        articles = sky_programme_articles(event, page(index_url))
        # Revisit the saved source even after it disappears from the homepage.
        saved = event.broadcaster_it_url
        if re.match(rf"https://sport\.sky\.it/{category}/{event.start_dt.year}/\d{{2}}/\d{{2}}/", saved):
            if saved not in articles:
                articles.append(saved)
        for article_url in articles:
            programme_time = sky_programme_time_for_event(event, page(article_url))
            if programme_time:
                event.broadcast_time_it = programme_time
                event.broadcaster_it_url = article_url
                break
    return events


def apply_official_epgs(events: list[Event], today: date) -> list[Event]:
    # Fetch fresh evidence separately from retained programmes. A saved airtime
    # must neither prevent a new lookup nor count as a successful current match.
    fresh = [deepcopy(event) for event in events if event.is_timed
             and today <= event.start_dt.date() <= today + timedelta(days=EPG_LOOKAHEAD_DAYS)]
    for event in fresh:
        event.broadcast_time_at = ""
    # Scan both Austrian channels instead of trusting the provisional seasonal
    # assignment. An exact date/session match can therefore repair a moved GP.
    # Fallback guides are applied first; the broadcasters' own EPGs override
    # them below when they contain the requested programme.
    for broadcaster in ("ORF", "ServusTV"):
        fallback, source = fetch_tvinfo_epg(fresh, today, broadcaster)
        apply_epg(
            fresh, fallback, broadcaster, source,
            allow_reassignment=True,
        )
        fallback, source = fetch_tvheute_epg(fresh, today, broadcaster)
        apply_epg(
            fresh, fallback, broadcaster, source,
            only_missing=True, allow_reassignment=True,
        )
    try:
        apply_epg(
            fresh, fetch_orf_epg(fresh, today), "ORF", ORF_EPG,
            allow_reassignment=True,
        )
    except (OSError, ValueError) as exc:
        logging.warning("ORF EPG unavailable: %s", exc)
    try:
        apply_epg(
            fresh, fetch_servus_epg(), "ServusTV", SERVUS_EPG,
            allow_reassignment=True,
        )
    except (OSError, ValueError) as exc:
        logging.warning("ServusTV EPG unavailable: %s", exc)
    verified = {event.key: event for event in fresh if event.broadcast_time_at}
    for event in events:
        if event.key in verified:
            current = verified[event.key]
            event.broadcaster_at = current.broadcaster_at
            event.broadcast_type_at = current.broadcast_type_at
            event.broadcast_time_at = current.broadcast_time_at
            event.broadcaster_at_url = current.broadcaster_at_url
    apply_sky_guides(events, today)
    return events
