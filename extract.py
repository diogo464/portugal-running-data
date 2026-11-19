#!/usr/bin/env python3
"""Extract event fields from saved HTML, without network calls or AI enrichment."""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from subevents import parse_subevents
from event_faq import faq_layout, page_faq
from http_client import validate_url


CATEGORY_MAP = {
    "corrida": ("run",),
    "caminhada": ("walk",),
    "corrida-10km": ("run", "10k"),
    "corrida-10-km": ("run", "10k"),
    "corrida-de-15-km": ("run", "15k"),
    "trail": ("trail",),
    "kids-trail": ("trail", "kids"),
    "trail-curto": ("trail",),
    "trail-longo": ("trail",),
    "trail-endurance": ("trail",),
    "trail-ultra": ("trail",),
    "sao-silvestre": ("saint-silvester",),
    "obstaculos": ("run",),
    "ocr-kids": ("run", "kids"),
    "corta-mato": ("run",),
    "backyard-2": ("run",),
    "meiamaratona": ("run", "half-marathon"),
    "maratona": ("run", "marathon"),
    "skyrunning": ("run",),
    "corridas-inferior-10": ("run",),
    "kids": ("kids",),
    "canicross": ("run",),
    "milha": ("run",),
    # Recognized source categories outside the old normalized category set.
    "hyrox": (),
    "ironman-triatlo": (),
    "outras": (),
    "estafetas": (),
}

PORTUGUESE_MONTHS = {
    "janeiro": 1, "fevereiro": 2, "março": 3, "abril": 4,
    "maio": 5, "junho": 6, "julho": 7, "agosto": 8,
    "setembro": 9, "outubro": 10, "novembro": 11, "dezembro": 12,
}

CIRCUIT_MAP = {
    "circuito-atrp": "atrp",
    "superhalfs": "super-halfs",
    "trofeu-de-almada": "trofeu-almada",
    "trofeu-atletismo-de-almada": "trofeu-atletismo-almada",
    "circuito-trail-madeira": "circuit-madeira-trail",
    "circuito-estrelas-de-portugal": "estrelas-de-portugal",
    "circuito-de-atletismo-do-barreiro": "atletismo-barreiro",
    "majors": "majors",
    "3-rios-trail-trophy": "rios-trail-trophy",
    "circuito-4-estacoes": "quatro-estacoes",
}


@dataclass
class HtmlPage:
    """Parse once; field extractors only read this shared input."""

    soup: BeautifulSoup
    event_root: Tag | None
    event_schema: dict[str, Any]
    faq_schemas: list[dict[str, Any]]


def clean_text(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Expected text, got {value!r}")
    return " ".join(value.split()) or None


def required_text(value: Any, field: str) -> str:
    value = clean_text(value)
    if not value:
        raise ValueError(f"Missing/empty {field}")
    return value


def meta_content(soup: BeautifulSoup, key: str) -> str | None:
    elements = soup.find_all("meta", attrs={"property": key}) + soup.find_all("meta", attrs={"name": key})
    values = {required_text(element.get("content"), f"meta {key}") for element in elements}
    if len(values) > 1:
        raise ValueError(f"Conflicting meta {key}: {sorted(values)!r}")
    return next(iter(values), None)


def http_url(value: Any, base: str = "") -> str | None:
    if value is None:
        return None
    value = required_text(value, "URL")
    try:
        url = urljoin(base, value)
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("expected an HTTP(S) URL with a hostname")
        if any(c.isspace() for c in url):
            raise ValueError("whitespace in URL")
        return url
    except ValueError as error:
        raise ValueError(f"Invalid URL {value!r}: {error}") from error


def canonical_url(soup: BeautifulSoup) -> str | None:
    elements = soup.select('link[rel~="canonical"]')
    urls = {http_url(required_text(element.get("href"), "canonical URL")) for element in elements}
    if len(urls) > 1:
        raise ValueError(f"Conflicting canonical URLs: {sorted(urls)!r}")
    return next(iter(urls), None) or http_url(meta_content(soup, "og:url"))


def schema_nodes(value: Any):
    """Visit JSON-LD lists and graphs, not nested offers or related events."""
    if isinstance(value, list):
        for item in value:
            yield from schema_nodes(item)
    elif isinstance(value, dict):
        yield value
        if "@graph" in value:
            if not isinstance(value["@graph"], list):
                raise ValueError("JSON-LD @graph must be an array")
            yield from schema_nodes(value["@graph"])
    else:
        raise ValueError(f"Expected a JSON-LD object or array, got {value!r}")


def read_schemas(soup: BeautifulSoup) -> tuple[list[dict], list[dict]]:
    events, faqs = [], []
    for index, script in enumerate(soup.select('script[type="application/ld+json"]'), 1):
        try:
            document = json.loads(script.get_text())
        except ValueError as error:
            raise ValueError(f"Invalid JSON-LD script #{index}: {error}") from error
        for node in schema_nodes(document):
            types = node.get("@type", [])
            types = [types] if isinstance(types, str) else types
            if not isinstance(types, list) or any(not isinstance(t, str) for t in types):
                raise ValueError(f"Invalid JSON-LD @type: {types!r}")
            if set(types) & {"Event", "SportsEvent"}:
                events.append(node)
            if "FAQPage" in types:
                faqs.append(node)
    return events, faqs


def find_event_schema(soup: BeautifulSoup, events: list[dict]) -> dict[str, Any]:
    if not events:
        return {}
    if len(events) == 1:
        return events[0]
    canonical = canonical_url(soup)
    matches = []
    if canonical:
        for event in events:
            urls = [http_url(event[key], canonical) for key in ("url", "@id") if event.get(key)]
            if any(url.split("#", 1)[0].rstrip("/") == canonical.rstrip("/") for url in urls):
                matches.append(event)
    if len(matches) == 1:
        return matches[0]
    raise ValueError(f"Ambiguous JSON-LD: {len(events)} events, {len(matches)} canonical matches")


def parse_html(html: str) -> HtmlPage:
    soup = BeautifulSoup(html, "html.parser")
    root = soup.select_one(".evo_event_content, article.type-ajde_events")
    events, faqs = read_schemas(soup)
    schema = find_event_schema(soup, events)
    if root is None and not schema:
        raise ValueError("No event content found (possibly an error/block page)")
    return HtmlPage(soup, root, schema, faqs)


def extract_id(page: HtmlPage) -> int | None:
    """Read the primary event container ID, then the WordPress API link."""
    if page.event_root is not None:
        match = re.fullmatch(r"post-(\d+)", str(page.event_root.get("id", "")))
        if match:
            return int(match[1])
        if page.event_root.get("id") is not None:
            raise ValueError(f"Unknown event container ID: {page.event_root['id']!r}")
        element = page.event_root
        if not element.has_attr("data-event_id"):
            element = element.select_one("[data-event_id]")
        if element is not None:
            value = element.get("data-event_id", "")
            if not str(value).isdigit():
                raise ValueError(f"Invalid data-event_id: {value!r}")
            return int(value)
    for link in page.soup.select("link[href]"):
        match = re.search(r"/wp-json/wp/v2/ajde_events/(\d+)(?:[/?#]|$)", link["href"])
        if match:
            return int(match[1])
    return None


def extract_url(page: HtmlPage) -> str | None:
    """Portugal Running's source URL, not the external registration URL."""
    return canonical_url(page.soup)


def extract_slug(page: HtmlPage) -> str | None:
    url = extract_url(page)
    if url:
        match = re.fullmatch(r"/eventos/([^/]+)/?", urlsplit(url).path)
        if not match:
            raise ValueError(f"Not an event URL: {url!r}")
        slug = unquote(match[1])
        if slug in {".", ".."} or any(c in slug for c in ("/", "\\", "\x00")):
            raise ValueError(f"Invalid slug: {slug!r}")
        return slug
    return None


def extract_title(page: HtmlPage) -> str | None:
    value = page.event_schema.get("name")
    title = required_text(value, "event name") if value is not None else None
    if title:
        return title
    if page.event_root is not None:
        element = page.event_root.select_one(".evcal_event_title, h1")
        if element:
            return required_text(element.get_text(" ", strip=True), "event heading")
    return None


def extract_displayed_date(page: HtmlPage) -> str | None:
    """Older pages expose day/month/year in the EventON date badge."""
    if page.event_root is None:
        return None
    badge = page.event_root.select_one(".evcal_cblock")
    if badge is None:
        return None
    if not badge.has_attr("data-syr") or not badge.has_attr("data-smon"):
        raise ValueError("Incomplete EventON date badge")
    day = badge.select_one(".evo_start .date")
    month = PORTUGUESE_MONTHS.get(str(badge["data-smon"]).strip().casefold())
    if day is None or month is None:
        raise ValueError(f"Invalid EventON date badge: {badge.get_text(' ', strip=True)!r}")
    return date(int(badge["data-syr"]), month, int(day.get_text(strip=True))).isoformat()


def calendar_date(value: Any) -> str | None:
    """Read the calendar day from an ISO date/datetime without timezone shifts."""
    if value is None:
        return None
    value = required_text(value, "ISO date")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T.+)?", value):
        raise ValueError(f"Invalid ISO date: {value!r}")
    if "T" in value:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    return date.fromisoformat(value).isoformat()


def extract_date_start(page: HtmlPage) -> str | None:
    """Prefer JSON-LD startDate, then the explicit EventON start-date badge."""
    return calendar_date(page.event_schema.get("startDate")) or extract_displayed_date(page)


def extract_date_end(page: HtmlPage) -> str | None:
    """Read the published endDate; never assume the event ends on its start day."""
    end = calendar_date(page.event_schema.get("endDate"))
    start = extract_date_start(page)
    if start and end and end < start:
        raise ValueError(f"End date {end} precedes start date {start}")
    return end


def extract_date(page: HtmlPage) -> str | None:
    """Preserve the existing date field as the event start date."""
    return extract_date_start(page)


def introduction_paragraphs(description: Tag) -> list[Tag]:
    """Select the 'Sobre …' section, or direct paragraphs in older plain layouts."""
    heading_names = ("h1", "h2", "h3", "h4", "h5", "h6")
    heading = None
    for candidate in description.find_all(heading_names):
        title = normalized_label(candidate.get_text(" "))
        if title == "sobre" or title.startswith("sobre "):
            heading = candidate
            break
    if heading is not None:
        paragraphs = []
        in_introduction = False
        for element in heading.parent.find_all((*heading_names, "p")):
            if element is heading:
                in_introduction = True
                continue
            if not in_introduction:
                continue
            if element.name in heading_names:
                break
            if element.name == "p":
                paragraphs.append(element)
        return paragraphs
    # Do not pull paragraphs out of nested technical, FAQ, or results modules.
    return description.find_all("p", recursive=False)


def known_nonintro(description: Tag) -> bool:
    if any(clean_text(s) for s in description.find_all(string=True, recursive=False)):
        return False
    blocks = [t for t in description.find_all(recursive=False) if clean_text(t.get_text())]
    if len(blocks) != 1:
        return False
    block = blocks[0]
    if block.name == "div" and set(block.get("class", [])) & {"pr-expired-notice", "pr-past-evergreen-notice"}:
        return True
    rows = block.find_all(recursive=False)
    return (block.name == "ul" and bool(rows)
            and not any(clean_text(s) for s in block.find_all(string=True, recursive=False))
            and all(t.name == "li" and re.match(r"(?:corrida|caminhada|caminahda|mini-trail)\b", t.get_text(strip=True), re.I)
                    and re.search(r"\d\s*kms?\b", t.get_text(strip=True), re.I) for t in rows))


def extract_faq(page: HtmlPage) -> list[dict[str, str]]:
    return page_faq(page.event_root, page.faq_schemas)


def extract_description(page: HtmlPage) -> str | None:
    """Introductory prose only, with paragraph breaks and original punctuation."""
    if page.event_root is None:
        return None
    element = page.event_root.select_one(".eventon_desc_in")
    if element is None:
        return None
    description = copy.deepcopy(element)
    region, _ = faq_layout(description)
    for part in region:
        part.decompose()
    for unwanted in description.select("script, style, noscript, svg"):
        unwanted.decompose()
    for line_break in description.select("br"):
        line_break.replace_with(" ")
    paragraphs = []
    for paragraph in introduction_paragraphs(description):
        # Inline tags must not add spaces before punctuation: <strong>name</strong>,
        text = clean_text(paragraph.get_text())
        if text:
            paragraphs.append(text)
    if not paragraphs and clean_text(description.get_text()):
        if description.select_one(".pr-results-module") is None and not known_nonintro(description):
            raise ValueError("Description content exists but its introduction layout is unknown")
    return "\n\n".join(paragraphs) or None


def extract_short_description(page: HtmlPage) -> str | None:
    """The site's summary, not the old AI-generated one-line description."""
    value = page.event_schema.get("description")
    if value is not None:
        return required_text(value, "event summary")
    return meta_content(page.soup, "description")


def extract_images(page: HtmlPage) -> list[str]:
    """Keep every JSON-LD event image, falling back to the Open Graph image."""
    images = page.event_schema.get("image")
    if images is None:
        images = []
    if not isinstance(images, list):
        images = [images]
    urls = []
    for image in images:
        if isinstance(image, dict):
            image = image.get("contentUrl") or image.get("url")
        url = http_url(required_text(image, "event image URL"), extract_url(page) or "")
        if url and url not in urls:
            urls.append(url)
    if not urls:
        fallback = http_url(meta_content(page.soup, "og:image"))
        if fallback:
            urls.append(fallback)
    return urls


def extract_image(page: HtmlPage) -> str | None:
    """The first event image; the full list is also preserved separately."""
    images = extract_images(page)
    return images[0] if images else None


def taxonomy_slugs(page: HtmlPage, prefix: str) -> list[str]:
    """Only inspect the main event, never recommended-event cards."""
    if page.event_root is None:
        return []
    classes = page.event_root.get("class", [])
    slugs = {name[len(prefix):] for name in classes if name.startswith(prefix)}
    if "" in slugs:
        raise ValueError(f"Empty taxonomy slug for {prefix}")
    return sorted(slugs)


def extract_category_slugs(page: HtmlPage) -> list[str]:
    return taxonomy_slugs(page, "event_type-")


def extract_categories(page: HtmlPage) -> list[str]:
    """Normalize known categories; new source slugs require an explicit decision."""
    slugs = extract_category_slugs(page)
    unknown = set(slugs) - CATEGORY_MAP.keys()
    if unknown:
        raise ValueError(f"Unknown category slugs: {sorted(unknown)}")
    return sorted({category for slug in slugs for category in CATEGORY_MAP[slug]})


def extract_circuit_slugs(page: HtmlPage) -> list[str]:
    return taxonomy_slugs(page, "event_type_5-")


def extract_circuits(page: HtmlPage) -> list[str]:
    slugs = extract_circuit_slugs(page)
    unknown = set(slugs) - CIRCUIT_MAP.keys()
    if unknown:
        raise ValueError(f"Unknown circuit slugs: {sorted(unknown)}")
    return sorted({CIRCUIT_MAP[slug] for slug in slugs})


def snapshot_field(page: HtmlPage, label: str) -> str | None:
    """Read an explicitly labelled row in the event's technical summary."""
    label = normalized_label(label)
    values = []
    if page.event_root is not None:
        for row in page.event_root.select(".pr-tech-snapshot-item"):
            heading = row.select_one(".pr-tech-snapshot-label")
            if heading is None:
                raise ValueError("Technical-summary row has no label")
            if normalized_label(heading.get_text(" ")) == label:
                value = row.select_one(".pr-tech-snapshot-val")
                values.append(required_text(value.get_text(" ", strip=True) if value else None, label))
    if len(values) > 1:
        raise ValueError(f"Duplicate technical-summary field: {label}")
    return values[0] if values else None


def extract_terrain_profile(page: HtmlPage) -> str | None:
    """Course profile and relief, as described by the source."""
    return snapshot_field(page, "Perfil & Relevo")


def extract_surface_type(page: HtmlPage) -> str | None:
    """Running surfaces, without inferring standardized categories."""
    return snapshot_field(page, "Tipo de Piso")


def extract_logistics_support(page: HtmlPage) -> str | None:
    """Practical arrangements, facilities, and support provided at the event."""
    return snapshot_field(page, "Logística & Apoio")


def extract_organizer(page: HtmlPage) -> str | None:
    organizer = page.event_schema.get("organizer")
    if isinstance(organizer, dict):
        organizer = required_text(organizer.get("name"), "organizer name")
    if organizer is not None:
        return required_text(organizer, "organizer")
    return snapshot_field(page, "entidade organizadora")


def extract_organizer_slugs(page: HtmlPage) -> list[str]:
    return taxonomy_slugs(page, "event_organizer-")


def extract_location(page: HtmlPage) -> dict[str, Any] | None:
    """Extract explicit location fields only; no geocoding or district inference."""
    location = page.event_schema.get("location")
    if isinstance(location, str):
        return {"name": required_text(location, "location name")}
    if isinstance(location, dict):
        address = location.get("address", {})
        if isinstance(address, str):
            address = {"streetAddress": address}
        if not isinstance(address, dict):
            raise ValueError(f"Unknown location address structure: {address!r}")
        country = address.get("addressCountry")
        if isinstance(country, dict):
            country = required_text(country.get("name"), "country name")
        result = {
            "name": clean_text(location.get("name")),
            "street_address": clean_text(address.get("streetAddress")),
            "locality": clean_text(address.get("addressLocality")),
            "region": clean_text(address.get("addressRegion")),
            "country": clean_text(country),
        }
        if not any(result.values()):
            raise ValueError(f"Location object contains no supported fields: {location!r}")
        return result
    if location is not None:
        raise ValueError(f"Unknown location structure: {location!r}")
    if page.event_root is not None:
        element = page.event_root.select_one(".event_location_attrs")
        if element:
            name = clean_text(element.get("data-location_name"))
            address = clean_text(element.get("data-location_address"))
            if not name and not address:
                raise ValueError("EventON location attributes have no name or address")
            return {"name": name, "street_address": address}
    return None


def normalized_label(value: str) -> str:
    value = unicodedata.normalize("NFKD", value.casefold())
    return " ".join("".join(c for c in value if not unicodedata.combining(c)).split())


def regulation_href(value: str) -> str:
    if not isinstance(value, str) or value != value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("Invalid whitespace in regulation link")
    parts = urlsplit(value)
    if parts.username is not None or parts.password is not None:
        raise ValueError("Embedded credentials in regulation link")
    _ = parts.port
    if any(c.isspace() for c in parts.netloc + parts.query + parts.fragment + parts.path.replace(' ', '')):
        raise ValueError("Invalid whitespace outside regulation path")
    return parts._replace(path=parts.path.replace(' ', '%20')).geturl()


def find_action_link(page: HtmlPage, labels: tuple[str, ...], *, regulation=False) -> str | None:
    if page.event_root is None:
        return None
    # Prefer the dedicated action buttons over links in the article text.
    action_box = page.event_root.select_one("#event_extra2")
    containers = [action_box, page.event_root] if action_box is not None else [page.event_root]
    for container in containers:
        for link in container.select("a[href]"):
            label = normalized_label(link.get_text(" ", strip=True))
            if any(label.startswith(prefix) for prefix in labels):
                href = regulation_href(link['href']) if regulation else required_text(link.get("href"), "action URL")
                if href.startswith("#"):
                    continue  # Recognized in-page navigation, not an external action URL.
                url = http_url(href, extract_url(page) or "")
                if url:
                    return url
    return None


def extract_event_url(page: HtmlPage) -> str | None:
    """Official site only; do not silently substitute a results page."""
    return find_action_link(page, ("site oficial", "website oficial", "pagina oficial"))


def extract_registration_url(page: HtmlPage) -> str | None:
    return find_action_link(page, ("inscrever", "inscricao oficial", "inscricoes"))


def extract_results_url(page: HtmlPage) -> str | None:
    labels = ("ver classificacoes", "ver resultados", "classificacoes", "resultados")
    return find_action_link(page, labels)


def extract_regulations_url(page: HtmlPage) -> str | None:
    """Official race rules, preferring the dedicated Ver Regulamento button."""
    labels = (
        "ver regulamento", "abrir regulamento", "consultar regulamento",
        "📄 abrir regulamento", "📄 consultar regulamento",
    )
    return find_action_link(page, labels, regulation=True)


def extract_modified_at(page: HtmlPage) -> str | None:
    """HTML modification metadata, not the former sitemap lastmod value."""
    for key in ("article:modified_time", "og:updated_time"):
        value = meta_content(page.soup, key)
        if value:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
    return None


def results_only_report(page: HtmlPage) -> bool:
    desc = page.event_root.select_one('.eventon_desc_in') if page.event_root else None
    if desc is None or desc.select_one(':scope > .pr-results-module') is None:
        return False
    if any(clean_text(s) for s in desc.find_all(string=True, recursive=False)):
        return False
    for child in desc.find_all(recursive=False):
        if 'pr-results-module' in child.get('class', []):
            continue
        if child.name == 'p' and not clean_text(child.get_text()):
            continue
        heading = child.find('h2')
        if not (child.name == 'div' and heading and normalized_label(heading.get_text()) == 'estatisticas oficiais & resultados do pelotao'):
            return False
    return True


def results_source_offers(page: HtmlPage) -> list[dict]:
    offers = page.event_schema['offers']
    offers = offers if isinstance(offers, list) else [offers]
    for offer in offers:
        if not isinstance(offer, dict) or offer.get('@type') != 'Offer':
            raise ValueError('Expected a JSON-LD Offer in the results report')
        for key in ('name', 'price', 'priceCurrency'):
            required_text(offer.get(key), f'JSON-LD offer {key}')
        for key in ('url', 'availability'):
            if key in offer:
                validate_url(offer[key])
        calendar_date(offer.get('validFrom'))
    return offers


def extract_subevents(page: HtmlPage) -> list[dict[str, Any]]:
    for key in ("offers", "subEvent"):
        value = page.event_schema.get(key)
        if value is not None and not isinstance(value, (dict, list)):
            raise ValueError(f"Unknown JSON-LD {key} structure: {value!r}")
    result = parse_subevents(page.event_root, extract_date_start(page))
    if not result and (page.event_schema.get("offers") or page.event_schema.get("subEvent")):
        if page.event_schema.get('subEvent') or not results_only_report(page):
            raise ValueError("JSON-LD advertises offers/subevents but no supported HTML race program was found")
    return result


def extract_event(html: str) -> dict[str, Any]:
    page = parse_html(html)
    fields = {
        "id": extract_id,
        "slug": extract_slug,
        "url": extract_url,
        "title": extract_title,
        "date": extract_date,
        "date_start": extract_date_start,
        "date_end": extract_date_end,
        "description": extract_description,
        "faq": extract_faq,
        "short_description": extract_short_description,
        "image": extract_image,
        "images": extract_images,
        "categories": extract_categories,
        "category_slugs": extract_category_slugs,
        "circuits": extract_circuits,
        "circuit_slugs": extract_circuit_slugs,
        "organizer": extract_organizer,
        "organizer_slugs": extract_organizer_slugs,
        "location": extract_location,
        "terrain_profile": extract_terrain_profile,
        "surface_type": extract_surface_type,
        "logistics_support": extract_logistics_support,
        "event_url": extract_event_url,
        "registration_url": extract_registration_url,
        "results_url": extract_results_url,
        "regulations_url": extract_regulations_url,
        "modified_at": extract_modified_at,
        "subevents": extract_subevents,
    }

    data = {}
    for field, extractor in fields.items():
        try:
            data[field] = extractor(page)
        except ValueError as error:
            raise ValueError(f"{field}: {error}") from error
    if not data['subevents'] and page.event_schema.get('offers'):
        data['source_offers'] = {'source': 'json-ld', 'offers': results_source_offers(page)}
    return data


def extract_file(path: Path) -> dict[str, Any]:
    data = extract_event(path.read_text(encoding="utf-8"))
    destination = path.with_name("data.json")
    temporary = destination.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(destination)
    return data


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", nargs="?", type=Path, default=Path("events"))
    args = parser.parse_args()
    pages = sorted(args.directory.rglob("page.html"))
    if not pages:
        parser.error(f"No page.html files found in {args.directory}")
    for path in pages:
        try:
            extract_file(path)
            print(path.with_name("data.json"))
        except (OSError, ValueError) as error:
            print(f"{path}: {error}", file=sys.stderr)
            return 1
    print(f"Extracted {len(pages)}/{len(pages)} pages; 0 failures.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
