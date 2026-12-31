"""Broad map input for building requests: what is exact, what is a guess."""

import pytest
import pytest_asyncio

from fra_bot.db.database import Database
from fra_bot.db.repos import StateRepo
from fra_bot.geo.geocoder import GeocodeError, Geocoder
from fra_bot.geo.place_input import (
    find_place_input,
    is_map_host,
    parse_place_url,
    typed_place_name,
)

G = "https://www.google.com/maps"


@pytest.mark.parametrize("text,expected", [
    ("maps.app.goo.gl/AbC123", "https://maps.app.goo.gl/AbC123"),
    ("Here: https://maps.app.goo.gl/AbC?g_st=ic.", "https://maps.app.goo.gl/AbC?g_st=ic"),
    ("www.google.com/maps/place/X/@40.7,-74.0,17z",
     "https://www.google.com/maps/place/X/@40.7,-74.0,17z"),
    ("https://www.google.co.uk/maps/place/X/", "https://www.google.co.uk/maps/place/X/"),
    ("https://share.google/AbC", "https://share.google/AbC"),
    ("https://maps.apple/p/abc", "https://maps.apple/p/abc"),
    ("https://maps.apple.com/?ll=40.7,-74.0", "https://maps.apple.com/?ll=40.7,-74.0"),
    ("[url]https://maps.app.goo.gl/AbC[/url]", "https://maps.app.goo.gl/AbC"),
    ("40.7128, -74.0060", "40.712800, -74.006000"),
    ("40°42'46.0\"N 74°00'21.6\"W", "40.712778, -74.006000"),
    ("Mercy Hospital, Chicago", None),
    ("costs 12.50, 13.75 credits", None),
    ("https://waze.com/ul?ll=40.7123,-74.0123", None),
    ("https://evil.example/maps.app.goo.gl/x", None),
    ("https://notgoogle.com/maps/place/X", None),
])
def test_find_place_input(text, expected):
    assert find_place_input(text) == expected


@pytest.mark.parametrize("url,lat,lng,exact", [
    (f"{G}/place/X/@1.5,2.5,17z/data=!4m6!3d40.71!4d-74.01", 40.71, -74.01, True),
    (f"{G}/place/40%C2%B042'46.0%22N+74%C2%B000'21.6%22W/", 40.712778, -74.006, True),
    (f"{G}/search/40.7128,-74.0060", 40.7128, -74.006, True),
    (f"{G}/search/?api=1&query=40.7,-74.0", 40.7, -74.0, True),
    (f"{G}/dir/40.1,-73.1/41.8,-87.6/@1.5,2.5,9z", 41.8, -87.6, False),
    (f"{G}/dir/Home/Mercy+Hospital/@1.5,2.5,9z/data=!4m14!4m13!1m5!1m1!1s0x1:0x2"
     "!2m2!1d-88.1!2d42.1!1m5!1m1!1s0x3:0x4!2m2!1d-87.62!2d41.84!3e0",
     41.84, -87.62, False),
    ("https://maps.apple.com/?ll=40.7,-74.0&q=Mercy", 40.7, -74.0, True),
    ("https://maps.apple.com/place?coordinate=40.7,-74.0&name=Mercy", 40.7, -74.0, True),
])
def test_urls_with_coordinates(url, lat, lng, exact):
    place = parse_place_url(url)
    assert place.latitude == pytest.approx(lat, abs=1e-5)
    assert place.longitude == pytest.approx(lng, abs=1e-5)
    assert place.exact is exact


@pytest.mark.parametrize("url,text,exact", [
    (f"{G}/search/mercy+hospital/@40.7,-74.0,12z", "mercy hospital", False),
    (f"{G}/dir/Home/Mercy+Hospital/@40.7,-74.0,12z", "Mercy Hospital", False),
    (f"{G}/dir/?api=1&destination=Mercy+Hospital", "Mercy Hospital", False),
    ("https://www.google.com/search?q=mercy+hospital", "mercy hospital", False),
    ("https://maps.google.com/?q=Mercy,+2525+S+Michigan&ftid=0x1:0x2",
     "Mercy, 2525 S Michigan", True),
    ("https://maps.apple.com/search?query=mercy&center=40.7,-74.0", "mercy", False),
])
def test_map_centre_is_never_the_place(url, text, exact):
    place = parse_place_url(url)
    assert not place.has_coordinates
    assert (place.place_text, place.exact) == (text, exact)


def test_hosts_and_names():
    assert is_map_host("consent.google.com") and is_map_host("maps.google.co.uk")
    for host in ("192.168.1.1", "localhost", "google.com.evil.org", "evilgoogle.com"):
        assert not is_map_host(host)
    assert typed_place_name(" Mercy  Hospital ") == "Mercy Hospital"
    assert typed_place_name("https://bing.com/maps") is None
    assert typed_place_name("???") is None


@pytest_asyncio.fixture
async def geo(tmp_path):
    database = Database(tmp_path / "p.sqlite3")
    await database.connect()
    g = Geocoder(StateRepo(database))
    g.calls = []
    g.hits = {}

    async def nominatim(path, params):
        g.calls.append((path, params))
        if path == "/reverse":
            return {"display_name": "1 Main St", "type": "house"}
        return g.hits.get(params["q"], [])

    g._nominatim = nominatim
    yield g
    await g.close()
    await database.close()


def _hit(kind="hospital", name="Mercy Hospital, Chicago"):
    return {"lat": "41.84", "lon": "-87.62", "display_name": name, "type": kind}


def _opens(geo, url, body=None):
    async def fake(link):
        return url, body

    geo._open_map_link = fake


async def test_search_link_looks_up_the_name_near_the_map(geo):
    geo.hits["mercy hospital"] = [_hit("clinic", "Mercy Clinic"), _hit()]
    result = await geo.resolve_place(f"{G}/search/mercy+hospital/@41.8,-87.6,12z")
    assert (result.latitude, result.exact, result.place_type) == (41.84, False, "hospital")
    assert result.place_text is None  # the search words prove nothing
    assert geo.calls[0][1]["bounded"] == "1"


async def test_typed_name_is_a_guess(geo):
    geo.hits["Mercy Hospital, Chicago"] = [_hit()]
    result = await geo.resolve_place("Mercy Hospital, Chicago")
    assert result.exact is False


async def test_share_link_without_coordinates_uses_the_pin_in_the_page(geo):
    _opens(geo, "https://maps.google.com/?q=Mercy,+Chicago&ftid=0x1:0x2",
           "[[[9.0,5.1,52.1] ... !3d41.84!4d-87.62 ...")
    result = await geo.resolve_place("https://maps.app.goo.gl/AbC")
    assert (result.latitude, result.longitude, result.exact) == (41.84, -87.62, True)


async def test_share_link_falls_back_to_name_and_city(geo):
    geo.hits["Mercy Hospital, Chicago, IL 60616"] = [_hit()]
    _opens(geo, f"{G}/place/Mercy+Hospital,+2525+S+Michigan+Ave,+Chicago,+IL+60616/"
                "data=!4m2!3m1!1s0x1:0x2", "[[[9.0,5.1,52.1]")
    result = await geo.resolve_place("https://maps.app.goo.gl/AbC")
    assert (result.latitude, result.exact, result.place_text) == (41.84, True, None)


async def test_shared_search_page_stays_a_guess(geo):
    geo.hits["hospital"] = [_hit()]
    _opens(geo, f"{G}/search/hospital/@41.8,-87.6,12z", "!3d1.5!4d2.5")
    result = await geo.resolve_place("https://maps.app.goo.gl/AbC")
    assert (result.latitude, result.exact) == (41.84, False)


async def test_redirects_never_leave_the_map_hosts(geo):
    requested = []

    class Response:
        status = 302
        headers = {"Location": "http://192.168.1.1/admin"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Session:
        closed = False

        def get(self, url, **kwargs):
            requested.append(url)
            return Response()

        async def close(self):
            pass

    geo._session = Session()
    with pytest.raises(GeocodeError):
        await geo.resolve_place("https://share.google/AbC")
    assert requested == ["https://share.google/AbC"]
