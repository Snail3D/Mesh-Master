"""Offline geocoding, routing and points-of-interest for Mesh Master.

Data is built once by ``scripts/build_geo.py`` from OpenStreetMap extracts and
stored as a single pickle, so answering a query needs no network access.

The on-disk layout is deliberately flat (arrays, not Python objects): a
city-sized graph loads in well under a second and a metro corridor stays in
the tens of megabytes, which is what makes this viable on a Raspberry Pi.

Concepts
--------
``GeoStore``   loaded graph + indexes; every public method is thread-safe and
               returns plain dicts/lists so the radio command layer can format
               them without knowing anything about the internals.
"""

from __future__ import annotations

import math
import pickle
import unicodedata
import re
import threading
import time
from array import array
from typing import Any, Dict, List, Optional, Sequence, Tuple

EARTH_R = 6371000.0
METERS_PER_MILE = 1609.344

# Road classes worth routing over. Footways/cycleways are excluded on purpose:
# directions for a vehicle should not cut through a park path.
ROUTABLE_HIGHWAYS = {
    "motorway", "trunk", "primary", "secondary", "tertiary",
    "residential", "unclassified", "service", "living_street",
    "motorway_link", "trunk_link", "primary_link", "secondary_link",
    "tertiary_link",
}

# POI classes exposed by /near, mapped to the words users actually type.
POI_CATEGORIES: Dict[str, Tuple[str, ...]] = {
    "fuel": ("fuel", "gas", "gasoline", "petrol", "diesel"),
    "food": ("restaurant", "fast_food", "cafe", "food", "eat", "diner", "pizza"),
    "store": ("supermarket", "convenience", "store", "grocery", "shop", "market"),
    "pharmacy": ("pharmacy", "chemist", "drugstore"),
    "hospital": ("hospital", "clinic", "er", "emergency"),
    "lodging": ("hotel", "motel", "lodging", "camp_site", "campground", "rv"),
    "atm": ("atm", "bank"),
    "park": ("park", "recreation", "trail"),
    "water": ("drinking_water", "water", "spring"),
}

# Reverse map: an OSM tag value -> the category it belongs to.
_TAG_TO_CATEGORY: Dict[str, str] = {}
for _cat, _aliases in POI_CATEGORIES.items():
    for _alias in _aliases:
        _TAG_TO_CATEGORY.setdefault(_alias, _cat)


def haversine(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Great-circle distance in meters."""
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R * math.asin(math.sqrt(a))


def _bearing(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Initial compass bearing from point 1 to point 2, in degrees (0 = north)."""
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _turn_instruction(delta: float) -> str:
    """Map a bearing change to a driving instruction."""
    d = (delta + 180.0) % 360.0 - 180.0   # normalise to -180..180
    if abs(d) < 18:
        return "Continue"
    if abs(d) < 50:
        return "Bear right" if d > 0 else "Bear left"
    if abs(d) < 135:
        return "Turn right" if d > 0 else "Turn left"
    return "Make a U-turn"


def _norm(text: str) -> str:
    """Normalize a street/place name for matching.

    Accents are folded to ASCII first, otherwise "Ciudad Juárez" became
    "ciudad ju rez" and could never match a query typed without accents.
    """
    s = unicodedata.normalize("NFKD", (text or ""))
    s = s.encode("ascii", "ignore").decode("ascii").lower().strip()
    s = re.sub(r"\b(street|st)\.?\b", "street", s)
    s = re.sub(r"\b(avenue|ave)\.?\b", "avenue", s)
    s = re.sub(r"\b(boulevard|blvd)\.?\b", "boulevard", s)
    s = re.sub(r"\b(drive|dr)\.?\b", "drive", s)
    s = re.sub(r"\b(road|rd)\.?\b", "road", s)
    s = re.sub(r"\b(lane|ln)\.?\b", "lane", s)
    s = re.sub(r"\b(court|ct)\.?\b", "court", s)
    s = re.sub(r"\b(place|pl)\.?\b", "place", s)
    s = re.sub(r"\b(north|n)\.?\b", "north", s)
    s = re.sub(r"\b(south|s)\.?\b", "south", s)
    s = re.sub(r"\b(east|e)\.?\b", "east", s)
    s = re.sub(r"\b(west|w)\.?\b", "west", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


class GeoStore:
    """Loaded offline map: road graph, address index and POI list."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self.loaded = False
        self.built_at = 0
        self.bounds: Tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
        # Spatial index for snapping coordinates to the graph; built on demand.
        self._grid: Optional[Dict[Tuple[int, int], List[int]]] = None
        self._grid_cell: float = 0.02
        # normalized street name -> graph node ids, built on demand. Needed
        # because many streets have no address points at all, and those still
        # have to be findable ("Bell Point Drive" exists but has no numbers).
        self._street_nodes: Optional[Dict[str, List[int]]] = None

        # Graph (CSR layout: neighbour slice for node i is off[i]:off[i+1])
        self.lats: array = array("d")
        self.lons: array = array("d")
        self.off: array = array("i")
        self.dst: array = array("i")
        self.wt: array = array("f")
        self.enm: array = array("i")
        self.streets: List[str] = []

        # Address index: normalized street -> sorted [(housenumber, node_id)]
        self.addr: Dict[str, List[Tuple[int, int]]] = {}
        # Place index: normalized name -> node_id (for "to Walmart" style targets)
        self.places: Dict[str, int] = {}

        # POIs: parallel arrays for compactness
        self.poi_lat: array = array("d")
        self.poi_lon: array = array("d")
        self.poi_cat: List[str] = []
        self.poi_name: List[str] = []

        self._load()

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------

    def _load(self) -> None:
        try:
            with open(self.path, "rb") as fh:
                blob = pickle.load(fh)
        except FileNotFoundError:
            return
        except Exception:
            return

        self.built_at = int(blob.get("built_at") or 0)
        self.bounds = tuple(blob.get("bounds") or (0.0, 0.0, 0.0, 0.0))
        self.lats = blob.get("lats", array("d"))
        self.lons = blob.get("lons", array("d"))
        self.off = blob.get("off", array("i"))
        self.dst = blob.get("dst", array("i"))
        self.wt = blob.get("wt", array("f"))
        self.enm = blob.get("enm", array("i"))
        self.streets = list(blob.get("streets") or [])
        self.addr = blob.get("addr") or {}
        self.places = blob.get("places") or {}
        self.poi_lat = blob.get("poi_lat", array("d"))
        self.poi_lon = blob.get("poi_lon", array("d"))
        self.poi_cat = list(blob.get("poi_cat") or [])
        self.poi_name = list(blob.get("poi_name") or [])
        self.loaded = len(self.lats) > 0

    @property
    def node_count(self) -> int:
        return len(self.lats)

    @property
    def age_days(self) -> float:
        if not self.built_at:
            return -1.0
        return (time.time() - self.built_at) / 86400.0

    # ------------------------------------------------------------------
    # Geocoding
    # ------------------------------------------------------------------

    def _snap(self, lon: float, lat: float, limit: int = 4000) -> Optional[int]:
        """Nearest graph node to a coordinate.

        Uses a coarse lat/lon grid built once per load. A naive scan over a
        corridor-sized graph (1.5 M nodes) is too slow per query, and a
        fixed-degree window misses when the nearest road is farther away.
        """
        if not self.loaded:
            return None
        grid = self._build_grid()
        if not grid:
            return None

        cell = self._grid_cell
        cx, cy = int(lon // cell), int(lat // cell)
        for ring in range(0, 12):
            cands: List[int] = []
            for dx in range(-ring, ring + 1):
                for dy in range(-ring, ring + 1):
                    if ring and max(abs(dx), abs(dy)) != ring:
                        continue
                    cands.extend(grid.get((cx + dx, cy + dy), ()))
            if cands:
                # Skip isolated nodes: an address can sit beside a stub with no
                # edges, and routing from it would fail for no visible reason.
                connected = [i for i in cands if self.off[i + 1] > self.off[i]] or cands
                return min(
                    connected,
                    key=lambda i: (self.lats[i] - lat) ** 2 + (self.lons[i] - lon) ** 2,
                )
        return None

    def _build_grid(self) -> Dict[Tuple[int, int], List[int]]:
        """Bucket graph nodes into ~0.02° cells (lazily, once)."""
        if self._grid is not None:
            return self._grid
        with self._lock:
            if self._grid is not None:
                return self._grid
            cell = 0.02
            grid: Dict[Tuple[int, int], List[int]] = {}
            for i in range(len(self.lats)):
                grid.setdefault(
                    (int(self.lons[i] // cell), int(self.lats[i] // cell)), []
                ).append(i)
            self._grid_cell = cell
            self._grid = grid
            return grid


    def geocode(self, query: str) -> Optional[Dict[str, Any]]:
        """Resolve free text to a coordinate.

        Accepts ``"1216 Olive Avenue"``, ``"Olive Avenue"``, ``"Walmart"`` or a
        raw ``"lat,lon"`` pair. Returns a dict with ``lat``/``lon``/``label``
        and ``match`` describing how confident the hit is.
        """
        q = (query or "").strip()
        if not q:
            return None

        # Raw coordinates.
        m = re.match(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$", q)
        if m:
            lat, lon = float(m.group(1)), float(m.group(2))
            return {"lat": lat, "lon": lon, "label": f"{lat:.5f},{lon:.5f}",
                    "match": "coords"}

        # Drop trailing ZIP codes and state abbreviations that people type out
        # of habit ("3220 Bell Point Dr 79938", "..., TX").
        q = re.sub(r"[,\s]+\b\d{5}(?:-\d{4})?\b\s*$", "", q).strip()
        q = re.sub(r"[,\s]+\b[A-Z]{2}\b\s*$", "", q).strip()

        # Housenumber + street.
        m = re.match(r"^\s*(\d+)\s+(.+)$", q)
        if m:
            number = int(m.group(1))
            street = _norm(m.group(2))
            hit = self._lookup_number(street, number)
            if hit:
                return hit

        # Place name (Walmart, El Paso, downtown El Paso…).
        norm = _norm(q)
        hit = self._lookup_place(norm, q)
        if hit:
            return hit

        # Bare street name -> midpoint of that street's address points.
        hit = self._lookup_street(norm)
        if hit:
            return hit
        return None

    def _lookup_place(self, norm: str, original: str) -> Optional[Dict[str, Any]]:
        """Resolve a place name, degrading gracefully.

        People write "downtown El Paso" or "west side" — a prefix on top of a
        known city. Exact match first, then drop leading qualifiers until
        something matches, so the useful part still resolves.
        """
        node = self.places.get(norm)
        if node is not None:
            return {"lat": self.lats[node], "lon": self.lons[node],
                    "label": original, "match": "place", "node": node}

        words = norm.split()
        # Try progressively shorter suffixes: "downtown el paso" -> "el paso".
        for start in range(1, len(words)):
            candidate = " ".join(words[start:])
            node = self.places.get(candidate)
            if node is not None:
                return {"lat": self.lats[node], "lon": self.lons[node],
                        "label": candidate.title(), "match": "place",
                        "node": node}
        # Then substrings, longest match first so "el paso" beats "paso".
        best = None
        for key in self.places:
            if key and key in norm:
                if best is None or len(key) > len(best):
                    best = key
        if best:
            node = self.places[best]
            return {"lat": self.lats[node], "lon": self.lons[node],
                    "label": best.title(), "match": "place", "node": node}
        return None

    def _build_street_nodes(self) -> Dict[str, List[int]]:
        """Map normalized street name -> graph nodes, built once.

        Many streets carry no address points at all, so the address index alone
        cannot find them. This index comes from the road graph itself.
        """
        if self._street_nodes is not None:
            return self._street_nodes
        with self._lock:
            if self._street_nodes is not None:
                return self._street_nodes
            index: Dict[str, List[int]] = {}
            for node in range(len(self.lats)):
                for p in range(self.off[node], self.off[node + 1]):
                    sid = self.enm[p]
                    if 0 <= sid < len(self.streets):
                        index.setdefault(_norm(self.streets[sid]), []).append(node)
            self._street_nodes = index
            return index

    def _find_street_key(self, street: str) -> Optional[str]:
        """Resolve typed text to the best matching indexed street name."""
        sources = (self.addr, self._build_street_nodes())
        for source in sources:
            if street in source:
                return street
        for source in sources:
            for key in source:
                if key.startswith(street) or street.startswith(key):
                    return key
        for source in sources:
            for key in source:
                if street in key:
                    return key
        return None

    def _lookup_number(self, street: str, number: int) -> Optional[Dict[str, Any]]:
        key = self._find_street_key(street)
        pts = sorted(self.addr.get(key) or []) if key else []

        if pts:
            exact = [p for p in pts if p[0] == number]
            if exact:
                node = exact[0][1]
                return {"lat": self.lats[node], "lon": self.lons[node],
                        "label": f"{number} {key.title()}", "match": "exact",
                        "node": node}

            lower = [p for p in pts if p[0] < number]
            upper = [p for p in pts if p[0] > number]
            if lower and upper:
                lo, hi = lower[-1], upper[0]
                span = hi[0] - lo[0]
                t = (number - lo[0]) / span if span else 0.0
                la = self.lats[lo[1]] + t * (self.lats[hi[1]] - self.lats[lo[1]])
                lo2 = self.lons[lo[1]] + t * (self.lons[hi[1]] - self.lons[lo[1]])
                node = self._snap(lo2, la)
                if node is not None:
                    return {"lat": self.lats[node], "lon": self.lons[node],
                            "label": f"{number} {key.title()}",
                            "match": "interpolated", "node": node}

            anchor = lower[-1] if lower else pts[0]
            node = anchor[1]
            return {"lat": self.lats[node], "lon": self.lons[node],
                    "label": f"{number} {key.title()}", "match": "approximate",
                    "node": node}

        # Street is on the map but has no house numbers: use the street.
        return self._lookup_street(key or street, number=number)

    def _lookup_street(self, street: str,
                       number: Optional[int] = None) -> Optional[Dict[str, Any]]:
        key = self._find_street_key(street)
        if not key:
            return None

        pts = self.addr.get(key) or []
        if pts:
            node = sorted(pts)[len(pts) // 2][1]
        else:
            nodes = self._build_street_nodes().get(key) or []
            if not nodes:
                return None
            node = nodes[len(nodes) // 2]

        label = key.title()
        return {"lat": self.lats[node], "lon": self.lons[node],
                "label": f"{number} {label}" if number else label,
                "match": "street", "node": node}

    # ------------------------------------------------------------------
    # Routing
    # ------------------------------------------------------------------

    def route(self, start: int, goal: int) -> Optional[Dict[str, Any]]:
        """A* shortest drive between two graph nodes.

        Returns distance, duration and the street-grouped steps, or None when
        the two nodes are in different components (which does happen: the
        largest component only covers ~98% of a metro extract).
        """
        n_nodes = len(self.lats)
        if not self.loaded or not (0 <= start < n_nodes) or not (0 <= goal < n_nodes):
            return None
        lats, lons = self.lats, self.lons
        gl_lat, gl_lon = lats[goal], lons[goal]

        def heur(n: int) -> float:
            return haversine(lons[n], lats[n], gl_lon, gl_lat)

        import heapq
        g = {start: 0.0}
        prev: Dict[int, Tuple[int, int]] = {}
        heap = [(heur(start), 0.0, start)]
        found = False
        while heap:
            _, cost, u = heapq.heappop(heap)
            if u == goal:
                found = True
                break
            if cost > g.get(u, float("inf")):
                continue
            for p in range(self.off[u], self.off[u + 1]):
                v = self.dst[p]
                nc = cost + self.wt[p]
                if nc < g.get(v, float("inf")):
                    g[v] = nc
                    prev[v] = (u, self.enm[p])
                    heapq.heappush(heap, (nc + heur(v), nc, v))
        if not found:
            return None

        # Walk back, then reverse into travel order.
        segments: List[Tuple[int, int, int]] = []  # (from, to, street_id)
        cur = goal
        while cur in prev:
            p, sid = prev[cur]
            segments.append((p, cur, sid))
            cur = p
        segments.reverse()

        steps: List[Dict[str, Any]] = []
        for a, b, sid in segments:
            name = self.streets[sid] if 0 <= sid < len(self.streets) else "road"
            dist = haversine(lons[a], lats[a], lons[b], lats[b])
            bearing = _bearing(lons[a], lats[a], lons[b], lats[b])
            if steps and steps[-1]["street"] == name:
                steps[-1]["meters"] += dist
                # Keep the entry bearing (where you joined the road); the exit
                # bearing is what the next turn is measured against.
                steps[-1]["exit_bearing"] = bearing
            else:
                steps.append({"street": name, "meters": dist,
                              "bearing": bearing, "exit_bearing": bearing})
        return {
            "meters": g[goal],
            "steps": steps,
            "start": (lats[start], lons[start]),
            "end": (lats[goal], lons[goal]),
        }

    def route_between(self, origin: str, destination: str) -> Dict[str, Any]:
        """Geocode two free-text endpoints and route between them."""
        a = self.geocode(origin)
        b = self.geocode(destination)
        if not a:
            return {"error": f"could not find '{origin}'"}
        if not b:
            return {"error": f"could not find '{destination}'"}
        na = a.get("node")
        nb = b.get("node")
        if na is None:
            na = self._snap(a["lon"], a["lat"])
        if nb is None:
            nb = self._snap(b["lon"], b["lat"])
        if na is None or nb is None:
            return {"error": "no road near one of those points"}
        routed = self.route(na, nb)
        if not routed:
            return {"error": "no road route between those points"}
        routed["from"] = a
        routed["to"] = b
        return routed

    def route_points(self, origin: Tuple[float, float],
                     destination: Tuple[float, float],
                     origin_label: str = "origin",
                     destination_label: str = "destination") -> Dict[str, Any]:
        """Route between two raw (lat, lon) points.

        Used for radio-to-radio directions, where both ends come from GPS
        adverts rather than typed addresses.
        """
        o_lat, o_lon = origin
        d_lat, d_lon = destination
        na = self._snap(o_lon, o_lat)
        nb = self._snap(d_lon, d_lat)
        if na is None or nb is None:
            return {"error": "no road near one of those positions"}
        routed = self.route(na, nb)
        if not routed:
            return {"error": "no road route between those positions"}
        routed["from"] = {"lat": o_lat, "lon": o_lon, "label": origin_label,
                          "match": "gps"}
        routed["to"] = {"lat": d_lat, "lon": d_lon, "label": destination_label,
                        "match": "gps"}
        return routed

    # ------------------------------------------------------------------
    # Points of interest
    # ------------------------------------------------------------------

    def nearest_pois(self, lat: float, lon: float, category: str,
                     limit: int = 3) -> List[Dict[str, Any]]:
        """Closest POIs of a category to a coordinate."""
        if not self.loaded or not self.poi_lat:
            return []
        wanted = _TAG_TO_CATEGORY.get((category or "").lower(), (category or "").lower())
        results = []
        for i, cat in enumerate(self.poi_cat):
            if wanted and cat != wanted:
                continue
            d = haversine(lon, lat, self.poi_lon[i], self.poi_lat[i])
            results.append((d, i))
            if len(results) > 4000:
                results = sorted(results)[:limit * 4]
        results.sort()
        out = []
        for d, i in results[:limit]:
            out.append({
                "name": self.poi_name[i] or self.poi_cat[i],
                "category": self.poi_cat[i],
                "meters": d,
                "lat": self.poi_lat[i],
                "lon": self.poi_lon[i],
            })
        return out

    # ------------------------------------------------------------------
    # Formatting helpers used by the radio commands
    # ------------------------------------------------------------------

    @staticmethod
    def format_directions(result: Dict[str, Any], max_chars: int = 320) -> str:
        """Render a route as compact, LoRa-friendly text."""
        if not result:
            return "❌ No route found."
        if result.get("error"):
            return f"❌ {result['error']}"

        miles = result["meters"] / METERS_PER_MILE
        # Long trips run on interstates; short ones are surface streets. Using
        # one flat speed made a 200-mile run claim six hours.
        mph = 65 if miles > 40 else (45 if miles > 10 else 30)
        minutes = max(1, round(miles / mph * 60))
        if minutes >= 90:
            eta = f"~{minutes // 60}h{minutes % 60:02d}m"
        else:
            eta = f"~{minutes}min"
        header = f"🧭 {miles:.1f}mi {eta}"
        # "street" means the road exists but has no house numbers, so the
        # position is the middle of that street — say so rather than implying
        # an exact door.
        approx = ("interpolated", "approximate", "street")
        if result.get("from", {}).get("match") in approx:
            header += " (approx start)"
        if result.get("to", {}).get("match") in approx:
            header += " (approx end)"

        lines = [header]
        prev_exit = None   # bearing at the end of the previous step
        for step in result["steps"]:
            if step["meters"] < 80:  # below ~0.05mi a turn is noise
                continue
            name = step["street"]
            dist = step["meters"] / METERS_PER_MILE
            unnamed = name.lower().startswith("unnamed")
            if prev_exit is None:
                turn = "Head" if unnamed else "Start on"
            else:
                entry = step.get("bearing", prev_exit)
                turn = _turn_instruction(entry - prev_exit)
            if unnamed:
                # "Turn left Unnamed road" reads badly; drop the name.
                lines.append(f"{turn} {dist:.1f}mi")
            else:
                lines.append(f"{turn} {name} {dist:.1f}mi")
            prev_exit = step.get("exit_bearing", step.get("bearing", prev_exit))
            if len("\n".join(lines)) > max_chars - 40:
                lines.append("…(truncated)")
                break
        text = "\n".join(lines)
        return text[:max_chars]