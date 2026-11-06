"""Tests for the offline geo module (no map data required)."""

import pickle
import sys
import tempfile
from array import array
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "utilities"))

from mesh_master.geo import GeoStore, _norm, haversine  # noqa: E402


def _store(tmp_path):
    """A 5-node chain: 0-1-2-3-4 with two address streets."""
    lats = array("d", [31.7600, 31.7610, 31.7700, 31.7900, 31.8000])
    lons = array("d", [-106.4900, -106.4880, -106.4870, -106.4860, -106.4850])
    off = array("i", [0, 1, 3, 5, 7, 8])
    dst = array("i", [1, 0, 2, 1, 3, 2, 4, 3])
    wt = array("f", [100, 100, 150, 150, 1000, 1000, 1200, 1200])
    enm = array("i", [0, 0, 1, 1, 2, 2, 3, 3])
    blob = {
        "built_at": 0,
        "bounds": (31.0, -107.0, 32.0, -106.0),
        "lats": lats, "lons": lons,
        "off": off, "dst": dst, "wt": wt, "enm": enm,
        "streets": ["Olive Avenue", "Cotton Street", "Piedras Street", "Pershing Drive"],
        "addr": {"olive avenue": [(1200, 1), (1216, 0)], "cotton street": [(100, 2)]},
        "places": {"walmart": 4},
        "poi_lat": array("d", [31.7612]),
        "poi_lon": array("d", [-106.4879]),
        "poi_cat": ["fuel"],
        "poi_name": ["Shell"],
    }
    path = tmp_path / "geo.pkl"
    path.write_bytes(pickle.dumps(blob))
    return GeoStore(str(path))


def test_normalizes_street_suffixes():
    assert _norm("1216 N. Olive Ave.") == "1216 north olive avenue"


def test_exact_house_number_beats_interpolation(tmp_path):
    store = _store(tmp_path)
    hit = store.geocode("1216 Olive Avenue")
    assert hit["match"] == "exact"
    assert hit["node"] == 0


def test_interpolates_between_known_numbers(tmp_path):
    store = _store(tmp_path)
    hit = store.geocode("1208 Olive Avenue")
    assert hit["match"] == "interpolated"


def test_number_past_known_range_is_flagged_approximate(tmp_path):
    store = _store(tmp_path)
    assert store.geocode("9999 Olive Avenue")["match"] == "approximate"


def test_place_and_coordinate_lookups(tmp_path):
    store = _store(tmp_path)
    assert store.geocode("Walmart")["match"] == "place"
    assert store.geocode("31.76,-106.49")["match"] == "coords"
    assert store.geocode("Nowhere Road") is None


def test_route_reports_distance_and_streets(tmp_path):
    store = _store(tmp_path)
    route = store.route(0, 4)
    assert route is not None
    assert route["meters"] > 0
    assert [s["street"] for s in route["steps"]]


def test_unreachable_nodes_return_none(tmp_path):
    store = _store(tmp_path)
    assert store.route(0, 99) is None


def test_directions_render_and_respect_limit(tmp_path):
    store = _store(tmp_path)
    text = GeoStore.format_directions(store.route(0, 4), max_chars=120)
    assert len(text) <= 120
    assert "🧭" in text


def test_near_matches_category_aliases(tmp_path):
    store = _store(tmp_path)
    for cat in ("fuel", "gas", "petrol"):
        hits = store.nearest_pois(31.7610, -106.4880, cat)
        assert hits and hits[0]["name"] == "Shell"


def test_missing_file_is_not_loaded(tmp_path):
    assert GeoStore(str(tmp_path / "nope.pkl")).loaded is False


def test_street_with_no_house_numbers_still_resolves(tmp_path):
    """A named road with zero address points must not be "not found"."""
    store = _store(tmp_path)
    # "Piedras Street" exists as street id 2 on the graph but has no addr entry.
    hit = store.geocode("Piedras Street")
    assert hit is not None
    assert hit["match"] == "street"


def test_house_number_on_unnumbered_street_falls_back_to_street(tmp_path):
    store = _store(tmp_path)
    hit = store.geocode("3220 Piedras Street")
    assert hit is not None
    assert hit["match"] == "street"
    assert "3220" in hit["label"]


def test_zip_and_state_suffixes_are_ignored(tmp_path):
    store = _store(tmp_path)
    assert store.geocode("1216 Olive Avenue 79938")["match"] == "exact"
    assert store.geocode("1216 Olive Avenue, TX")["match"] == "exact"


def test_partial_street_name_matches(tmp_path):
    store = _store(tmp_path)
    hit = store.geocode("Piedras")
    assert hit is not None and hit["match"] == "street"


def test_approximate_matches_are_flagged_in_directions(tmp_path):
    store = _store(tmp_path)
    result = store.route_between("1216 Olive Avenue", "Piedras Street")
    assert result.get("error") is None
    text = GeoStore.format_directions(result, 320)
    assert "approx end" in text


def test_route_points_uses_raw_coordinates(tmp_path):
    """Radio-to-radio: both ends come from GPS, not the address index."""
    store = _store(tmp_path)
    result = store.route_points((31.7600, -106.4900), (31.8000, -106.4850),
                                "me", "Peer")
    assert result.get("error") is None
    assert result["from"]["label"] == "me"
    assert result["from"]["match"] == "gps"
    assert result["to"]["label"] == "Peer"
    assert result["meters"] > 0


def test_route_points_rejects_offmap_coordinates(tmp_path):
    store = _store(tmp_path)
    result = store.route_points((0.0, 0.0), (31.8, -106.48))
    assert "error" in result


def test_downtown_prefix_falls_back_to_city(tmp_path):
    """'downtown El Paso' should resolve to the El Paso place entry."""
    store = _store(tmp_path)
    store.places["el paso"] = 4
    hit = store.geocode("downtown el paso")
    assert hit is not None
    assert hit["match"] == "place"
    assert hit["node"] == 4


def test_unknown_place_returns_none(tmp_path):
    store = _store(tmp_path)
    store.places["el paso"] = 4
    assert store.geocode("atlantis") is None


def test_accents_fold_to_ascii():
    """'Ciudad Juárez' must normalize to 'ciudad juarez', not 'ciudad ju rez'."""
    assert _norm("Ciudad Juárez") == "ciudad juarez"
    assert _norm("Ciudad Juarez") == "ciudad juarez"


def test_accented_place_is_findable(tmp_path):
    store = _store(tmp_path)
    store.places[_norm("Ciudad Juárez")] = 4
    assert store.geocode("Ciudad Juarez")["node"] == 4
    assert store.geocode("ciudad juárez")["node"] == 4


def test_bearing_cardinal_directions():
    from mesh_master.geo import _bearing
    # El Paso: going north increases latitude, east increases longitude.
    assert _bearing(-106.48, 31.70, -106.48, 31.80) % 360 < 1       # north
    assert 80 < _bearing(-106.48, 31.75, -106.38, 31.75) < 100      # east
    assert 170 < _bearing(-106.48, 31.80, -106.48, 31.70) < 190     # south
    assert 260 < _bearing(-106.38, 31.75, -106.48, 31.75) < 280     # west


def test_turn_instruction_thresholds():
    from mesh_master.geo import _turn_instruction
    assert _turn_instruction(5) == "Continue"
    assert _turn_instruction(-10) == "Continue"
    assert _turn_instruction(30) == "Bear right"
    assert _turn_instruction(-30) == "Bear left"
    assert _turn_instruction(90) == "Turn right"
    assert _turn_instruction(-90) == "Turn left"
    assert _turn_instruction(175) == "Make a U-turn"
    # Wrap-around: 350 degrees left is really a 10 degree right.
    assert _turn_instruction(-350) == "Continue"


def test_directions_start_with_start_not_R(tmp_path):
    store = _store(tmp_path)
    text = GeoStore.format_directions(store.route(0, 4), 400)
    assert "R " not in text
    assert "Start on" in text or "Head" in text


def test_directions_include_real_turns(tmp_path):
    store = _store(tmp_path)
    text = GeoStore.format_directions(store.route(0, 4), 400)
    assert any(word in text for word in ("Turn left", "Turn right",
                                         "Bear left", "Bear right"))
