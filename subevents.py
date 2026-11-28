"""Strict parsers for the event page's race cards and registration price phases.

Unknown layouts and malformed calendar dates are errors. Non-calendar pricing
conditions remain source text with null boundaries; no deadlines are invented.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, time
from typing import Any

from bs4 import Tag


MONTHS = {
    "jan": 1, "janeiro": 1, "fev": 2, "fevereiro": 2,
    "mar": 3, "marco": 3, "abr": 4, "abril": 4,
    "mai": 5, "maio": 5, "jun": 6, "junho": 6,
    "jul": 7, "julho": 7, "ago": 8, "agosto": 8,
    "set": 9, "setembro": 9, "out": 10, "outubro": 10,
    "nov": 11, "novembro": 11, "dez": 12, "dezembro": 12,
}


def normalized(value: str) -> str:
    value = unicodedata.normalize("NFKD", value.casefold())
    return " ".join("".join(c for c in value if not unicodedata.combining(c)).split())


def text(element: Tag) -> str:
    return " ".join(element.get_text(" ", strip=True).split())


def parse_date_parts(value: str) -> tuple[int, int, int | None]:
    """Read day, month, and optional year; validate the date after resolving its year."""
    source = value
    value = normalized(value)
    iso = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", value)
    if iso:
        year, month, day = map(int, iso.groups())
        return day, month, year
    numeric = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{4}))?", value)
    written = re.fullmatch(r"(\d{1,2}) (?:de )?([a-z]+)\.?(?: (?:de )?(\d{4}))?", value)
    if numeric:
        day, month, year = numeric.groups()
        month = int(month)
    elif written:
        day, month_name, year = written.groups()
        if month_name not in MONTHS:
            raise ValueError(f"Unknown month in {source!r}")
        month = MONTHS[month_name]
    else:
        raise ValueError(f"Unsupported date {source!r}")
    return int(day), month, int(year) if year is not None else None


def parse_portuguese_date(value: str, reference: date | None, *, deadline: bool = False) -> str:
    """Resolve yearless race dates in the event year, deadlines on/before the race.

    A yearless deadline uses its most recent occurrence on/before the reference date.
    An explicit year is always retained. No date ranges or natural-language guesses.
    """
    day, month, year = parse_date_parts(value)
    if year is None:
        if reference is None:
            raise ValueError(f"Date {value!r} has no year and no event date for context")
        year = reference.year
        if deadline and (month, day) > (reference.month, reference.day):
            year -= 1
    return date(year, month, day).isoformat()


def parse_pricing_clock(value: str) -> str:
    """Validate clock precision in pricing conditions, not free-text race starts."""
    match = re.fullmatch(r"(\d{1,2})[:h](\d{2})", value.strip())
    if not match:
        raise ValueError(f"Unsupported pricing time {value!r}")
    hour, minute = map(int, match.groups())
    return time(hour, minute).strftime("%H:%M")


def extract_subevent_name(info: Tag) -> str:
    names = info.find_all("strong", recursive=False)
    if len(names) != 1 or not text(names[0]):
        raise ValueError(f"Expected one nonempty race name: {text(info)!r}")
    return text(names[0])


SCHEDULE_FIELDS = {
    "📅": "date", "⏰ Partida:": "time", "⏰ Partidas:": "time",
    "⏱️ Limite:": "time_limit", "💧 Abastecimentos:": "aid_stations",
    "🎒 Material Obrigatório:": "required_equipment",
}


def is_schedule_prose(value: str) -> bool:
    """A description in a recognized schedule, not another (possibly malformed) field."""
    value = value.removeprefix("⛰️ ")
    if not value or not value[0].isalnum() or not any(c.isalpha() for c in value):
        return False
    if (any(c in value for c in ":📅⏰⏱💧🎒€$£") or "D+" in value
            or looks_like_calendar_date(value)
            or re.match(r"(?:\d+h\d*\b|(?:partidas?|data|hora)\s+(?:às\b|\d))", value, re.I)
            or re.match(r"(?:Ultra Trail|Trail Longo|Trail Curto)\s*/", value)):
        return False
    depth = 0
    for char in value:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def is_elevation_annotation(value: str) -> bool:
    """Recognize source elevation formats without converting them to numbers."""
    value = value.removeprefix("⛰️ ")
    metres = r"[+~]?(?:\d+|\d{1,3}(?: \d{3})+)(?:[.,]\d+)?\s*m"
    gain = rf"{metres} D\+"
    patterns = (
        rf"(?:{metres}\s*/\s*)?{gain}(?:\s*/\s*volta| / Grau [1-9]\d*(?: ATRP)?| acumulado)?",
        rf"{metres} a {gain}", rf"{gain} \| {gain}",
        rf"{gain} \({gain} GPX\)", rf"(?:Até|<) {gain}", rf"D\+\s*{metres}", r"\d+D\+",
    )
    if any(re.fullmatch(pattern, value) for pattern in patterns):
        return True
    elevation, sep, route = value.partition(" / ")
    return bool(sep and re.fullmatch(gain, elevation) and route[:1].isupper()
                and not route.startswith("Grau") and is_schedule_prose(route))


def schedule_note_kind(value: str) -> str | None:
    if value == "Percurso Urbano em Asfalto":
        return "course surface"
    if value == "Familiar e Inclusivo":
        return "audience"
    if value in {"Circuito Jovem", "Circuito Jovem por Escalões"}:
        return "circuit"
    if re.fullmatch(r"(?:Ultra Trail|Trail Longo|Trail Curto) / [1-9][0-9]*h limite", value):
        return "course limit"
    if re.fullmatch(r"Limite: [1-9]\d*(?:\.\d{3})* vagas", value):
        return "capacity"
    if is_elevation_annotation(value):
        return "elevation"
    if value.startswith("⛰️ Dificuldade "):
        return "difficulty"
    return None


def schedule_components(info: Tag) -> list[str]:
    """Only split schedule elements after the name, not the name, badge or pricing."""
    if any(value.strip() for value in info.find_all(string=True, recursive=False)):
        raise ValueError(f"Unparsed text outside race-heading fields: {text(info)!r}")
    components = []
    name_seen = False
    for element in info.find_all(recursive=False):
        if element.name == "strong":
            name_seen = True
            continue
        if not name_seen:
            if element.name != "span":
                raise ValueError(f"Unknown race heading element: {element.name}")
            continue
        if element.name not in {"span", "div"} or element.find(lambda t: t.name not in {"strong", "b", "em", "span"}):
            raise ValueError(f"Unknown schedule element: {element.name}")
        components.extend(part.strip() for part in text(element).split("•"))
    return components


def read_schedule(info: Tag) -> tuple[dict[str, str], list[str]]:
    components = schedule_components(info)
    anchored = any(s.startswith(("📅", "⏰ Partida:", "⏰ Partidas:")) for s in components)
    parts: dict[str, str] = {}
    notes: list[str] = []
    seen_kinds: set[str] = set()
    for component in components:
        for prefix, key in SCHEDULE_FIELDS.items():
            if component.startswith(prefix):
                value = component[len(prefix):].strip()
                if not value or key in parts:
                    raise ValueError(f"Empty/duplicate schedule component {component!r}")
                parts[key] = value
                if key not in {"date", "time"}:
                    notes.append(component)  # Keep the source label as well as its value.
                break
        else:
            kind = schedule_note_kind(component)
            if kind is not None:
                if kind in seen_kinds:
                    raise ValueError(f"Duplicate {kind} note: {component!r}")
                seen_kinds.add(kind)
            elif not (anchored and is_schedule_prose(component)):
                raise ValueError(f"Unknown schedule component {component!r}")
            notes.append(component)
    return parts, notes


def extract_subevent_date(schedule: dict[str, str], reference: date | None) -> str | None:
    if "date" not in schedule:
        return None
    return parse_portuguese_date(schedule["date"], reference)


def extract_schedule_dates(schedule: dict[str, str], reference: date | None) -> dict[str, Any]:
    value = schedule.get("date")
    pair = re.fullmatch(r"(.+?) (a|e) (.+)", normalized(value)) if value else None
    if pair is None and value:
        dashed = re.fullmatch(r"(\d{1,2})\s*[-–]\s*(\d{1,2} (?:de )?[a-z].*)", normalized(value))
        if dashed:
            start, end = date_range_bounds(*dashed.groups(), reference, deadline=False)
            return {"date": start, "date_end": end}
        weekday = re.fullmatch(r"(.+) \((seg|ter|qua|qui|sex|sab|dom)\)", normalized(value))
        if weekday:
            day = parse_portuguese_date(weekday[1], reference)
            if date.fromisoformat(day).weekday() != ("seg", "ter", "qua", "qui", "sex", "sab", "dom").index(weekday[2]):
                raise ValueError(f"Weekday disagrees with date: {value!r}")
            return {"date": day}
    if pair is None:
        return {"date": extract_subevent_date(schedule, reference)}
    start, end = date_range_bounds(pair[1], pair[3], reference, deadline=False)
    result: dict[str, Any] = {"date": start, "date_end": end}
    if pair[2] == "e":
        result["dates"] = [start, end]
    return result


def extract_subevent_time(schedule: dict[str, str]) -> str | None:
    """Preserve the source start-time text; consumers may interpret it later."""
    return schedule.get("time")


def date_range_bounds(start_text: str, end_text: str, reference: date | None, *, deadline: bool) -> tuple[str, str]:
    """Resolve explicit/shared-month endpoints, using race or pricing year semantics."""
    start_text = re.sub(r"^de\s+", "", normalized(start_text))
    end_day, end_month, end_year = parse_date_parts(end_text)
    if re.fullmatch(r"\d{1,2}", start_text):
        start_day, start_month, start_year = int(start_text), end_month, end_year
        if start_day > end_day:
            raise ValueError(f"Reversed shared-month range: {start_text!r} a {end_text!r}")
    else:
        start_day, start_month, start_year = parse_date_parts(start_text)
    if not deadline and start_year is None and end_year is None:
        if reference is None:
            raise ValueError("Race dates have no year and no event date for context")
        start_year = reference.year
        end_year = start_year + ((end_month, end_day) < (start_month, start_day))
    if end_year is None:
        if start_year is not None:
            # An explicit start year anchors a yearless end, including New Year.
            end_year = start_year
            if (end_month, end_day) < (start_month, start_day):
                end_year += 1
        else:
            end_year = date.fromisoformat(parse_portuguese_date(end_text, reference, deadline=True)).year
    if start_year is None:
        # An explicit/resolved end year anchors the nearest preceding start.
        start_year = end_year
        if (start_month, start_day) > (end_month, end_day):
            start_year -= 1
    start = date(start_year, start_month, start_day)
    end = date(end_year, end_month, end_day)
    if start > end:
        raise ValueError(f"Reversed pricing range: {start_text!r} a {end_text!r}")
    return start.isoformat(), end.isoformat()


def parse_pricing_range(start_text: str, end_text: str, reference: date | None) -> dict[str, Any]:
    start, end = date_range_bounds(start_text, end_text, reference, deadline=True)
    return {"after": start, "until": end, "after_inclusive": True}


def parse_pricing_condition(value: str, reference: date | None, *, name: str | None = None) -> dict[str, Any]:
    """Accept explicit cutoffs/ranges; a cutoff may also be written in the label."""
    condition = normalized(value)
    boundary = re.fullmatch(r"(ate|apos) (.+)", condition)
    date_range = re.fullmatch(r"(.+?) a (.+)", condition)
    label_core, _ = pricing_label_core(name)
    label_text = label_core or (normalized(name) if name else "")
    label_boundary = re.fullmatch(r"(ate|apos) (.+)", label_text)
    label_range = re.fullmatch(r"(.+?) a (.+)", label_core) if label_core and not label_boundary else None
    if boundary:
        key = "until" if boundary[1] == "ate" else "after"
        result = {key: parse_portuguese_date(boundary[2], reference, deadline=True)}
    elif date_range:
        result = parse_pricing_range(date_range[1], date_range[2], reference)
    elif label_boundary or label_range:
        # A bare note date repeats the labelled cutoff (or the end of a labelled range).
        key = "after" if label_boundary and label_boundary[1] == "apos" else "until"
        result = {key: parse_portuguese_date(value, reference, deadline=True)}
    else:
        raise ValueError(f"Unsupported pricing condition: {value!r}")
    if label_boundary:
        key = "until" if label_boundary[1] == "ate" else "after"
        if key not in result or (key == "after" and result.get("after_inclusive")):
            raise ValueError(f"Conflicting pricing cutoff: {name!r} and {value!r}")
        label_date = parse_portuguese_date(label_boundary[2], date.fromisoformat(result[key]), deadline=True)
        if label_date != result[key]:
            raise ValueError(f"Conflicting pricing dates: {name!r} and {value!r}")
    elif label_range:
        if "after" in result and not result.get("after_inclusive"):
            raise ValueError(f"Conflicting pricing cutoff: {name!r} and {value!r}")
        anchor = date.fromisoformat(result["until"])
        bounds = parse_pricing_range(label_range[1], label_range[2], anchor)
        for key in ("after", "until"):
            if key in result and result[key] != bounds[key]:
                raise ValueError(f"Conflicting pricing dates: {name!r} and {value!r}")
        result = bounds
    return result


def split_pricing_label(value: str) -> tuple[str | None, str]:
    """Separate an optional phase label without splitting note or clock colons."""
    depth = 0
    for index, character in enumerate(value):
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif character == ":" and depth == 0:
            if re.search(r"\b(?:as|pelas) \d+$", normalized(value[:index])) and re.match(r"\d", value[index + 1:]):
                continue  # Clock precision in a cutoff label is not the price separator.
            return value[:index].strip(), value[index + 1:].strip()
    return None, value.strip()


def trailing_pricing_note(value: str) -> tuple[str, str | None]:
    """Split only the final outer parentheses, retaining nested notes intact."""
    depth = 0
    start = None
    for index, character in enumerate(value):
        if character == "(":
            if depth == 0:
                start = index
            depth += 1
        elif character == ")":
            depth -= 1
            if depth < 0:
                raise ValueError(f"Unbalanced pricing parentheses: {value!r}")
    if depth:
        raise ValueError(f"Unbalanced pricing parentheses: {value!r}")
    if value.endswith(")") and start is not None:
        return value[:start].strip(), value[start + 1:-1].strip()
    return value, None


def looks_like_calendar_date(value: str) -> bool:
    """Distinguish date syntax from relative/capacity conditions before parsing."""
    value = normalized(value)
    if re.match(r"\d{4}-|\d{1,2}/", value):
        return True
    written = re.match(r"\d{1,2} (?P<de>de )?(?P<month>[a-z]+)\.?(?P<year> (?:de )?\d{4})?", value)
    if not written:
        return False
    # A known month or explicit date grammar distinguishes dates from "20 atletas".
    return written["month"] in MONTHS or bool(written["de"] or written["year"])


def has_calendar_condition(value: str, name: str | None) -> bool:
    condition = normalized(value)
    boundary = re.fullmatch(r"(?:ate|apos) (.+)", condition)
    if boundary:
        return looks_like_calendar_date(boundary[1])
    if condition.endswith(" a") and looks_like_calendar_date(condition[:-2]):
        return True
    if " a " in condition:
        start, end = condition.split(" a ", 1)
        return looks_like_calendar_date(re.sub(r"^de\s+", "", start)) or looks_like_calendar_date(end)
    if condition.startswith("a ") and looks_like_calendar_date(condition[2:]):
        return True  # An incomplete explicit range is invalid, not an undated offer.
    label_core, _ = pricing_label_core(name)
    return bool(label_core and looks_like_calendar_date(condition))


def pricing_date_prefix(value: str, *, shared_day: bool = False, end_of_day: bool = False) -> tuple[str, str]:
    if shared_day and re.fullmatch(r"\d{1,2}", value):
        return value, ""
    pattern = (r"\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}(?:/\d{4})?"
               r"|\d{1,2} (?:de )?[a-z]+\.?(?: (?:de )?\d{4})?")
    match = re.match(rf"(?:{pattern})(?=$|[\s(])", value)
    if match is None:
        raise ValueError(f"Unsupported date {value!r}")
    suffix = value[match.end():].strip()
    parenthesized_clock = re.fullmatch(r"\((\d+[:h][^()]*)\)", suffix)
    if parenthesized_clock and not (end_of_day and parenthesized_clock[1] == "24:00"):
        parse_pricing_clock(parenthesized_clock[1])
    if suffix == "a" or re.match(r"a \d", suffix):
        raise ValueError(f"Incomplete or ambiguous pricing range: {value!r}")
    if re.fullmatch(r"(?:as|pelas) \d{1,2}", suffix):
        raise ValueError(f"Incomplete pricing time: {value!r}")
    for clock in re.finditer(r"\b(?:as|pelas) (\d+(?::\d+|h\d*))", suffix):
        # Validate hours-only precision too, without publishing an invented time.
        if end_of_day and clock[1] == "24:00":
            continue  # Exact end of the stated day, not midnight at its start.
        parse_pricing_clock(clock[1] + "00" if clock[1].endswith("h") else clock[1])
    return match[0], suffix


def pricing_condition_core(value: str) -> tuple[str, bool]:
    """Validate calendar syntax separately from additional text/precision."""
    value = normalized(value)
    boundary = re.fullmatch(r"(ate|apos) (.+)", value)
    if boundary:
        day, suffix = pricing_date_prefix(boundary[2], end_of_day=boundary[1] == "ate")
        return f"{boundary[1]} {day}", bool(suffix)
    if " a " in value:
        start, end = value.split(" a ", 1)
        start, extra_start = pricing_date_prefix(re.sub(r"^de\s+", "", start), shared_day=True)
        end, extra_end = pricing_date_prefix(end)
        return f"{start} a {end}", bool(extra_start or extra_end)
    day, suffix = pricing_date_prefix(value)
    return day, bool(suffix)


def pricing_label_core(name: str | None) -> tuple[str | None, bool]:
    """Recognize a leading cutoff/range without discarding the full source label."""
    if not name:
        return None, False
    value = normalized(name)
    cutoff = re.fullmatch(r"(?:ate|apos) (.+)", value)
    if cutoff:
        if not looks_like_calendar_date(cutoff[1]):
            return None, False
    else:
        date_range = re.fullmatch(r"(.+?) a (.*)", value)
        if date_range is None:
            return None, False
        start = re.sub(r"^de\s+", "", date_range[1])
        if not (looks_like_calendar_date(start) or re.fullmatch(r"\d{1,2}", start)):
            return None, False
        if not (looks_like_calendar_date(start) or looks_like_calendar_date(date_range[2])):
            return None, False
    return pricing_condition_core(value)


def is_qualified_registration_note(note: str, reference: date | None) -> bool:
    """Validate named registration milestones; none alone defines a price window."""
    value = normalized(note)
    opening = re.fullmatch(r"abertura a (.+?) \(([^()]+)\)", value)
    if opening:
        parse_portuguese_date(opening[1], reference, deadline=True)
        parse_pricing_clock(opening[2])
        return True
    slot = re.fullmatch(r"a partir de (.+?) ou esgotar [1-9]\d*o slot", value)
    if slot:
        parse_portuguese_date(slot[1], reference, deadline=True)
        return True
    ballot = re.fullmatch(r"(?:sorteio|candidaturas): (\d.*?) a (.+?)(?: \| resultados: (.+))?", value)
    if ballot:
        _, end = date_range_bounds(ballot[1], ballot[2], reference, deadline=True)
        if ballot[3] and parse_portuguese_date(ballot[3], reference, deadline=True) < end:
            raise ValueError("Draw results precede application deadline")
        return True
    milestone = re.fullmatch(r"(?:sorteio: resultados a|presencial a|prazo limite de registo a|inscricao no sorteio ate) (.+)", value)
    if milestone:
        parse_portuguese_date(milestone[1], reference, deadline=True)
        return True
    qualified_day = re.fullmatch(r"(.+?) \((?:sujeito a vagas|no secretariado)\)", value)
    if qualified_day:
        parse_portuguese_date(qualified_day[1], reference, deadline=True)
        return True
    return False


def ambiguous_shirt_phase(name: str | None, price: str, note: str, reference: date | None) -> bool:
    # After-cutoff kit condition and a bare event-day annotation, not two labelled cutoffs.
    if not (name and normalized(name).startswith("apos ") and normalized(price).endswith(" (sem t-shirt)")
            and re.fullmatch(r"\d{2}/\d{2}/\d{4}", note) and reference):
        return False
    day = parse_portuguese_date(note, reference)
    start = parse_portuguese_date(normalized(name)[5:], reference, deadline=True)
    return day == reference.isoformat() and day > start


def parse_pricing_phase(value: str, reference: date | None) -> dict[str, Any]:
    """Parse explicit calendar windows; otherwise retain the entire price/note."""
    trailing_pricing_note(value.strip())  # Validate parentheses in the label too.
    name, price_text = split_pricing_label(value.strip())
    name = name or None  # The source sometimes renders an absent label as ": 16 €".
    price, note = trailing_pricing_note(price_text)
    if not price_text:
        raise ValueError(f"Empty pricing text: {value!r}")
    label_core, label_has_extra_text = pricing_label_core(name)
    if note and ambiguous_shirt_phase(name, price, note, reference):
        return {"name": name, "price": price_text, "until": None, "after": None,
                "review_reason": "unlabelled_event_day_after_kit_cutoff"}
    if note and not label_core and is_qualified_registration_note(note, reference):
        if not price:
            raise ValueError(f"Empty pricing text: {value!r}")
        return {"name": name, "price": price_text, "until": None, "after": None}
    if note is not None and has_calendar_condition(note, name):
        if not price:
            raise ValueError(f"Empty pricing text: {value!r}")
        core, has_extra_text = pricing_condition_core(note)
        condition = parse_pricing_condition(core, reference, name=name)
        if not has_extra_text and not label_has_extra_text:
            return {"name": name, "price": price, **condition}
        # A day-only boundary cannot express all qualifiers/time precision. Keep all text.
        return {"name": name, "price": price_text, "until": None, "after": None}
    # Validate a labelled calendar window even when the note is non-temporal/absent.
    if label_core:
        condition = parse_pricing_condition(label_core, reference)
        if note is None and not label_has_extra_text:
            return {"name": name, "price": price_text, **condition}
    return {"name": name, "price": price_text, "until": None, "after": None}


def split_pricing_rows(value: str) -> list[str]:
    """A pipe inside a parenthetical note is text, not another pricing phase."""
    trailing_pricing_note(value)
    if re.fullmatch(r"[\d.,]+ USD Internacional \| [\d.,]+ USD EUA(?: \(.+\))?", value):
        return [value]  # Residency alternatives within one offer, not successive phases.
    parts = []
    depth = start = 0
    for index, character in enumerate(value):
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif character == "|" and depth == 0:
            parts.append(value[start:index].strip())
            start = index + 1
    parts.append(value[start:].strip())
    return parts


def extract_subevent_pricing(pricing: Tag | None, reference: date | None) -> list[dict[str, Any]]:
    if pricing is None:
        return []
    rows = pricing.find_all(recursive=False)
    if rows and all(row.name == "div" for row in rows):
        if any(value.strip() for value in pricing.find_all(string=True, recursive=False)):
            raise ValueError(f"Unparsed text outside pricing rows: {text(pricing)!r}")
    if not rows or any(row.name != "div" for row in rows):
        rows = [pricing]  # Older cards put pipe-separated phases in one text block.
    phases = []
    for row in rows:
        for part in split_pricing_rows(text(row)):
            phases.append(parse_pricing_phase(part.strip(), reference))
    return phases


def parse_subevent(card: Tag, reference: date | None) -> dict[str, Any]:
    if any(value.strip() for value in card.find_all(string=True, recursive=False)):
        raise ValueError(f"Unparsed text outside race-card columns: {text(card)!r}")
    columns = card.find_all(recursive=False)
    if len(columns) not in (1, 2) or any(col.name != "div" for col in columns):
        raise ValueError(f"Unknown race-card layout: {text(card)!r}")
    info = columns[0]
    name = extract_subevent_name(info)
    try:
        schedule, notes = read_schedule(info)
        dates = extract_schedule_dates(schedule, reference)
        race_time = extract_subevent_time(schedule)
        pricing_reference = date.fromisoformat(dates["date"]) if dates["date"] else reference
        pricing = extract_subevent_pricing(columns[1] if len(columns) == 2 else None, pricing_reference)
    except ValueError as error:
        raise ValueError(f"{name!r}: {error}") from error
    race = {"name": name, **dates, "time": race_time, "pricing": pricing}
    if notes:
        race["schedule_notes"] = notes
    return race


def parse_subevents(root: Tag | None, event_date: str | None) -> list[dict[str, Any]]:
    if root is None:
        return []
    headings = []
    for element in root.find_all(["strong", "h2", "h3", "h4"]):
        label = normalized(text(element))
        if "programa de provas" in label or "sub-eventos" in label:
            if label not in {"🏃 programa de provas & sub-eventos", "programa de provas & sub-eventos"}:
                raise ValueError(f"Unknown race-program heading {text(element)!r}")
            headings.append(element)
    if not headings:
        return []
    if len(headings) != 1:
        raise ValueError("Multiple race programs found")
    grid = headings[0].find_next_sibling()
    if grid is None or grid.name != "div":
        raise ValueError("Race program is missing its card grid")
    if grid.find_next_sibling() is not None:
        raise ValueError("Unexpected extra elements after race-program grid")
    if any(value.strip() for value in grid.find_all(string=True, recursive=False)):
        raise ValueError("Unparsed text outside race-program cards")
    cards = grid.find_all(recursive=False)
    if not cards or any(card.name != "div" for card in cards):
        raise ValueError("Empty or unknown race-program grid")
    reference = date.fromisoformat(event_date) if event_date else None
    return [parse_subevent(card, reference) for card in cards]
