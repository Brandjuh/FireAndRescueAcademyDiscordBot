"""What members paste when they mean "this place" — read broadly.

Building requests spend alliance credits, so this parser separates two
things :mod:`maps_links` does not:

* an EXACT place (a pin, a selected place, coordinates), and
* a GUESS (a search page, a route, a typed name) — the location still has
  to be looked up, and a human has to confirm the hit.

A search or route link carries ``@lat,lng`` too, but that is only the
centre of the map the member was looking at. It is never the place; it is
kept as ``near`` to steer the lookup.

Events and missions keep using :mod:`maps_links`: a rough area is fine there.
"""

from __future__ import annotations

import html as html_mod
import re
import urllib.parse
from dataclasses import dataclass

from .maps_links import _clean_place_text, _unwrap_redirect, _valid

_GOOGLE = r"google\.(?:com?\.)?[a-z]{2,3}"
_GOOGLE_HOST_RE = re.compile(rf"(?:[\w-]+\.)*{_GOOGLE}", re.IGNORECASE)
_APPLE_HOSTS = ("maps.apple.com", "maps.apple")
#: Hosts whose links say nothing by themselves: they must be opened.
_SHORT_HOSTS = (
    "maps.app.goo.gl", "goo.gl", "g.co", "g.page", "share.google", "maps.apple",
)

_TAIL = r"[^\s<>\"\[\]]*"
_LINK_RE = re.compile(
    r"(?<![\w@./-])(?:https?://)?(?:"
    rf"maps\.app\.goo\.gl/{_TAIL}"
    rf"|goo\.gl/maps/{_TAIL}"
    rf"|(?:share\.google|g\.co|g\.page|maps\.apple)/{_TAIL}"
    rf"|maps\.apple\.com[/?]{_TAIL}"
    rf"|(?:www\.)?{_GOOGLE}/(?:maps|search|url)\b{_TAIL}"
    rf"|maps\.{_GOOGLE}[/?]{_TAIL}"
    r")",
    re.IGNORECASE,
)
_ANY_URL_RE = re.compile(r"https?://|www\.", re.IGNORECASE)

_NUM = r"-?\d{1,3}\.\d+"
_PAIR_RE = re.compile(rf"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")
# Free text needs three decimals (about 100 m), so prices and scores in
# chatter never read as a location.
_TEXT_PAIR_RE = re.compile(
    r"(?<![\w.])(-?\d{1,2}\.\d{3,})\s*[,;\s]\s*(-?\d{1,3}\.\d{3,})(?![\w.]*\d)"
)
_DMS_PART = (
    r"(\d{1,3}(?:\.\d+)?)\s*°\s*"
    r"(?:(\d{1,2}(?:\.\d+)?)\s*['’′]\s*)?"
    r"(?:(\d{1,2}(?:\.\d+)?)\s*(?:\"|”|″|'')\s*)?"
)
_DMS_RE = re.compile(
    rf"{_DMS_PART}([NS])[\s,+]*{_DMS_PART}([EW])", re.IGNORECASE
)
_PIN_RE = re.compile(rf"!3d({_NUM})!4d({_NUM})")
_ROUTE_POINT_RE = re.compile(rf"!2m2!1d({_NUM})!2d({_NUM})")
_AT_RE = re.compile(rf"@({_NUM}),({_NUM})")


@dataclass(frozen=True)
class PlaceInput:
    """``exact``: the member pointed at one specific place. ``near``: the
    map centre of a search, only good for steering a name lookup."""

    latitude: float | None = None
    longitude: float | None = None
    place_text: str | None = None
    exact: bool = False
    near: tuple[float, float] | None = None

    @property
    def has_coordinates(self) -> bool:
        return self.latitude is not None and self.longitude is not None

    @property
    def usable(self) -> bool:
        return self.has_coordinates or bool(self.place_text)


def _host(url: str) -> str:
    return (urllib.parse.urlparse(url).hostname or "").lower()


def is_google_host(host: str) -> bool:
    return _GOOGLE_HOST_RE.fullmatch(host) is not None


def is_map_host(host: str) -> bool:
    """Hosts a link may be followed to. ``share.google`` can point at any
    page on the web, and the bot runs inside a home network."""
    return host in _SHORT_HOSTS or host in _APPLE_HOSTS or is_google_host(host)


def is_short(url: str) -> bool:
    return _host(url) in _SHORT_HOSTS


def find_place_link(text: str) -> str | None:
    """The first map link in a text, with ``https://`` added if missing."""
    match = _LINK_RE.search(html_mod.unescape(text or ""))
    if match is None:
        return None
    link = match.group(0).rstrip(".,;:!)>*_'")
    return link if re.match(r"https?://", link, re.IGNORECASE) else f"https://{link}"


def parse_coordinates(text: str) -> tuple[float, float] | None:
    """Decimal or degrees/minutes/seconds coordinates written in a text."""
    match = _DMS_RE.search(text or "")
    if match:
        d1, m1, s1, ns, d2, m2, s2, ew = match.groups()
        lat = float(d1) + float(m1 or 0) / 60 + float(s1 or 0) / 3600
        lng = float(d2) + float(m2 or 0) / 60 + float(s2 or 0) / 3600
        lat = -lat if ns.upper() == "S" else lat
        lng = -lng if ew.upper() == "W" else lng
        return (lat, lng) if _valid(lat, lng) else None
    match = _TEXT_PAIR_RE.search(text or "")
    if match:
        lat, lng = float(match.group(1)), float(match.group(2))
        return (lat, lng) if _valid(lat, lng) else None
    return None


def find_place_input(text: str) -> str | None:
    """The link or coordinates in a text — what a request stores as its
    ``link`` — or None. Typed names are not picked up here."""
    link = find_place_link(text)
    if link:
        return link
    if _ANY_URL_RE.search(text or ""):
        return None  # numbers inside some other site's link are not a pin
    coords = parse_coordinates(html_mod.unescape(text or ""))
    return f"{coords[0]:.6f}, {coords[1]:.6f}" if coords else None


def typed_place_name(text: str) -> str | None:
    """A typed name to look up, or None for other links and noise."""
    name = " ".join((text or "").split())
    if _ANY_URL_RE.search(name) or len(re.findall(r"[^\W\d_]", name)) < 4:
        return None
    return name[:200]


def _pair(value: str | None) -> tuple[float, float] | None:
    match = _PAIR_RE.match(value or "")
    if not match:
        return None
    lat, lng = float(match.group(1)), float(match.group(2))
    return (lat, lng) if _valid(lat, lng) else None


def _found(regex: re.Pattern, text: str) -> tuple[float, float] | None:
    match = regex.search(text)
    if not match:
        return None
    lat, lng = float(match.group(1)), float(match.group(2))
    return (lat, lng) if _valid(lat, lng) else None


def _at(coords: tuple[float, float], text: str | None = None, *,
        exact: bool = True) -> PlaceInput:
    return PlaceInput(coords[0], coords[1], text, exact=exact)


def _named(value: str | None, *, exact: bool,
           near: tuple[float, float] | None = None) -> PlaceInput:
    """A name — unless the "name" is itself a set of coordinates."""
    text = _clean_place_text(value or "")
    if not text:
        return PlaceInput()
    coords = _pair(text) or parse_coordinates(text)
    if coords:
        return _at(coords)
    return PlaceInput(place_text=text, exact=exact, near=near)


def _parse_apple(url: str) -> PlaceInput:
    parsed = urllib.parse.urlparse(url)
    query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
    path = parsed.path.rstrip("/").lower()
    label = query.get("name") or query.get("q")
    near = _pair(query.get("center")) or _pair(query.get("sll"))

    target = query.get("destination") or query.get("daddr")
    if target:
        found = _named(target, exact=False)
        return (_at((found.latitude, found.longitude), exact=False)
                if found.has_coordinates else found)
    if path == "/search":
        return _named(query.get("query") or query.get("q"), exact=False, near=near)
    coords = _pair(query.get("coordinate")) or _pair(query.get("ll"))
    if coords:
        return _at(coords, _clean_place_text(label or ""))
    if query.get("address"):
        text = ", ".join(t for t in (label, query["address"]) if t)
        return _named(text, exact=True)
    if label:
        return _named(label, exact=False, near=near)
    return _at(near) if near and path == "/frame" else PlaceInput()


def parse_place_url(url: str) -> PlaceInput:
    """Read a map URL (short links must be opened first)."""
    url = _unwrap_redirect(url)
    host = _host(url)
    if host in _APPLE_HOSTS:
        return _parse_apple(url)
    if not is_google_host(host):
        return PlaceInput()

    parsed = urllib.parse.urlparse(url)
    query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
    decoded = urllib.parse.unquote(url)
    path = parsed.path
    if path.rstrip("/") == "/search":  # a normal Google search page
        return _named(query.get("q"), exact=False)

    pin = _found(_PIN_RE, decoded)
    centre = _found(_AT_RE, decoded)

    if path.startswith("/maps/dir"):
        # Only the destination counts, never the start or the map centre.
        stops = []
        for part in path[len("/maps/dir"):].split("/"):
            if part.startswith(("@", "data=", "am=")):
                break
            if part:
                stops.append(urllib.parse.unquote_plus(part))
        target = query.get("destination") or (stops[-1] if len(stops) > 1 else None)
        if target is None and stops:
            target = stops[0]
        found = _named(target, exact=False)
        if found.has_coordinates:
            return _at((found.latitude, found.longitude), exact=False)
        points = _ROUTE_POINT_RE.findall(decoded)
        # One point per stop, or the last one may not be the destination.
        if found.place_text and points and len(points) == len(stops):
            lng, lat = (float(v) for v in points[-1])
            if _valid(lat, lng):
                return _at((lat, lng), exact=False)
        return found

    match = re.search(r"/maps/search/([^/@?]+)", path)
    is_search = path.startswith("/maps/search")
    if is_search:
        if pin:  # a result was opened; the text is still the search term
            return _at(pin)
        term = urllib.parse.unquote_plus(match.group(1)) if match else query.get("query")
        return _named(term, exact=False, near=centre)

    match = re.search(r"/maps/place/([^/@?]+)", path)
    name = _clean_place_text(urllib.parse.unquote_plus(match.group(1))) if match else None
    if pin:
        return _at(pin, name)
    if name:
        found = _named(name, exact=True)
        if found.has_coordinates:
            return found
        return _at(centre, name) if centre else found
    if centre:
        return _at(centre)

    for key in ("q", "ll", "query", "center", "destination", "daddr"):
        coords = _pair(query.get(key))
        if coords:
            return _at(coords)
    # ftid/cid name one specific listing; a bare ?q= is just a search.
    listing = "ftid" in query or "cid" in query
    return _named(query.get("q") or query.get("query") or query.get("destination"),
                  exact=listing)


def needs_opening(url: str) -> bool:
    """Links that only identify the place on Google's or Apple's side."""
    return is_short(url) or not parse_place_url(url).usable


def is_google_maps_share(url: str) -> bool:
    """A link made by the Share button of one place in Google Maps."""
    parsed = urllib.parse.urlparse(url)
    return (
        _host(url) == "maps.app.goo.gl"
        or (_host(url) == "goo.gl" and parsed.path.startswith("/maps"))
        or _host(url) == "g.page"
        or "cid" in urllib.parse.parse_qs(parsed.query)
    )


def is_search_page(url: str) -> bool:
    """A results or route page: shared or not, no single place was chosen."""
    path = urllib.parse.urlparse(_unwrap_redirect(url)).path
    return path.startswith(("/maps/search", "/maps/dir", "/search"))


def is_listing_page(url: str) -> bool:
    """A page about ONE place (not a results page, list or custom map)."""
    parsed = urllib.parse.urlparse(_unwrap_redirect(url))
    query = urllib.parse.parse_qs(parsed.query)
    return (
        parsed.path.startswith("/maps/place/") or "cid" in query or "ftid" in query
    )


def pin_from_html(page_html: str) -> tuple[float, float] | None:
    """The pin of the place a page is about.

    Deliberately NOT the page's initial map view: that can simply be the
    area Google guesses the bot itself is in."""
    return _found(_PIN_RE, urllib.parse.unquote(html_mod.unescape(page_html)))


def place_queries(text: str) -> list[str]:
    """Shorter lookups for "Name, street, city, state": OSM often knows the
    name and the city but not Google's exact address line."""
    parts = [p.strip() for p in text.split(",") if p.strip()]
    queries = []
    if len(parts) >= 3:
        queries.append(f"{parts[0]}, {parts[-2]}, {parts[-1]}")
    if len(parts) >= 4:
        queries.append(f"{parts[0]}, {parts[-3]}, {parts[-2]}")
    if len(parts) >= 3:
        queries.append(f"{parts[0]}, {parts[-1]}")
    return list(dict.fromkeys(q for q in queries if q != text))
