#!/usr/bin/env python3
"""Build the offline geo database for Mesh Master's /address and /near.

One-time (or occasional) job: downloads OpenStreetMap extracts for the states
covering the configured corridor, clips to a bounding box, and writes a single
pickle that ``mesh_master/geo.py`` loads at startup.

Usage
-----
    .venv/bin/python scripts/build_geo.py                 # use config bbox
    .venv/bin/python scripts/build_geo.py --bbox S,W,N,E
    .venv/bin/python scripts/build_geo.py --from-pbf file.osm.pbf
    .venv/bin/python scripts/build_geo.py --download-only

The default bbox covers the El Paso / Las Cruces / Albuquerque corridor.
"""

from __future__ import annotations

import argparse
import math
import os
import pickle
import re
import subprocess
import sys
import time
from array import array
from collections import defaultdict
from typing import Dict, List, Tuple

try:
    import osmium
except ImportError:
    sys.exit("pyosmium is required: .venv/bin/pip install osmium")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "utilities"))
from mesh_master.geo import (  # noqa: E402
    ROUTABLE_HIGHWAYS, _TAG_TO_CATEGORY, _norm, haversine,
)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(PROJECT_ROOT, "data", "geo")
OUT_PATH = os.path.join(DATA_DIR, "geo.pkl")

# El Paso -> Las Cruces -> Truth or Consequences -> Albuquerque -> Santa Fe,
# including Juárez and the surrounding Mexican border area.
DEFAULT_BBOX = (31.00, -107.60, 36.10, -105.60)  # S, W, N, E

# Named regions. Pick one with --region, or pass --bbox for anything else.
REGIONS = {
    "corridor": {
        "bbox": (31.00, -107.60, 36.10, -105.60),
        "sources": ("new-mexico", "texas", "mexico"),
        "note": "El Paso / Juárez / Las Cruces / Albuquerque / Santa Fe",
    },
    "tx-nm": {
        "bbox": (25.50, -107.50, 36.60, -93.40),
        "sources": ("texas", "new-mexico"),
        "note": "all of Texas and New Mexico",
    },
    "border": {
        "bbox": (29.00, -108.50, 33.00, -104.00),
        "sources": ("texas", "new-mexico", "mexico"),
        "note": "wider border band incl. Chihuahua",
    },
}

# Geofabrik extracts. Mexico is a single file (no per-state extracts).
SOURCES = {
    "new-mexico": "https://download.geofabrik.de/north-america/us/new-mexico-latest.osm.pbf",
    "texas": "https://download.geofabrik.de/north-america/us/texas-latest.osm.pbf",
    "mexico": "https://download.geofabrik.de/north-america/mexico-latest.osm.pbf",
}

POI_TAGS = {
    "amenity": ("fuel", "restaurant", "fast_food", "cafe", "pharmacy", "hospital",
                "clinic", "atm", "bank", "drinking_water", "parking"),
    "shop": ("supermarket", "convenience", "grocery"),
    "tourism": ("hotel", "motel", "camp_site", "caravan_site", "attraction"),
    "leisure": ("park", "nature_reserve"),
}


def download(name: str, url: str, dest: str) -> str:
    if os.path.exists(dest) and os.path.getsize(dest) > 1_000_000:
        print(f"  {name}: cached ({os.path.getsize(dest)//1048576} MB)")
        return dest
    print(f"  {name}: downloading…", flush=True)
    tmp = dest + ".part"
    subprocess.run(["curl", "-sSL", "--fail", "-o", tmp, url], check=True)
    os.replace(tmp, dest)
    print(f"  {name}: {os.path.getsize(dest)//1048576} MB")
    return dest


def build(pbf_paths: List[str], bbox: Tuple[float, float, float, float]) -> dict:
    south, west, north, east = bbox
    print(f"  bbox: S={south} W={west} N={north} E={east}")

    idx: Dict[Tuple[float, float], int] = {}
    lats = array("d")
    lons = array("d")
    raw_edges: List[Tuple[int, int, float, str, bool]] = []
    street_ids: Dict[str, int] = {}
    street_names: List[str] = []

    addr_pts: Dict[str, List[Tuple[int, float, float]]] = defaultdict(list)
    city_pts: Dict[str, List[Tuple[float, float]]] = defaultdict(list)
    places: Dict[str, int] = {}
    poi_lat = array("d")
    poi_lon = array("d")
    poi_cat: List[str] = []
    poi_name: List[str] = []

    def node_id(lon: float, lat: float) -> int:
        key = (round(lon, 6), round(lat, 6))
        i = idx.get(key)
        if i is None:
            i = len(lats)
            idx[key] = i
            lats.append(key[1])
            lons.append(key[0])
        return i

    def in_box(lon: float, lat: float) -> bool:
        return west <= lon <= east and south <= lat <= north

    def street_id(name: str) -> int:
        i = street_ids.get(name)
        if i is None:
            i = len(street_names)
            street_ids[name] = i
            street_names.append(name)
        return i

    class Handler(osmium.SimpleHandler):
        def __init__(self):
            super().__init__()
            self.ways = 0
            self.kept = 0

        def way(self, w):
            self.ways += 1
            tags = w.tags
            hw = tags.get("highway")
            if hw not in ROUTABLE_HIGHWAYS:
                return
            if tags.get("area") == "yes":
                return

            pts: List[Tuple[float, float]] = []
            for n in w.nodes:
                if not n.location.valid():
                    return
                lon, lat = n.location.lon, n.location.lat
                if not in_box(lon, lat):
                    return
                pts.append((lon, lat))
            if len(pts) < 2:
                return
            self.kept += 1

            # Prefer a real name. Unnamed service roads are driveways/parking
            # aisles; labelling them "Service" is noise in directions, so they
            # are merged into a single generic name the formatter can skip.
            name = tags.get("name") or tags.get("ref")
            if not name:
                name = ("Unnamed road" if hw in ("service", "residential",
                                                "unclassified", "living_street")
                        else hw.replace("_", " ").title())
            oneway = tags.get("oneway") == "yes"
            ids = [node_id(lon, lat) for lon, lat in pts]
            sid = street_id(name)
            for a, b in zip(ids, ids[1:]):
                if a == b:
                    continue
                d = haversine(lons[a], lats[a], lons[b], lats[b])
                raw_edges.append((a, b, d, name, oneway))

            # Addresses carried on building ways.
            hn = tags.get("addr:housenumber")
            if hn and tags.get("addr:street"):
                m = re.match(r"\d+", hn)
                if m:
                    addr_pts.setdefault(_norm(tags["addr:street"]), []).append(
                        (int(m.group()), pts[0][0], pts[0][1]))

        def node(self, n):
            tags = n.tags
            if not tags:
                return
            if not n.location.valid():
                return
            lon, lat = n.location.lon, n.location.lat
            if not in_box(lon, lat):
                return

            hn = tags.get("addr:housenumber")
            street = tags.get("addr:street")
            if hn and street:
                m = re.match(r"\d+", hn)
                if m:
                    addr_pts.setdefault(_norm(street), []).append(
                        (int(m.group()), lon, lat))

            name = tags.get("name")
            if not name:
                return
            for key, values in POI_TAGS.items():
                val = tags.get(key)
                if val in values:
                    cat = _TAG_TO_CATEGORY.get(val, val)
                    poi_lat.append(lat)
                    poi_lon.append(lon)
                    poi_cat.append(cat)
                    poi_name.append(name)
                    break
            # Searchable place name -> coordinate (for "to Walmart").
            if tags.get("amenity") in ("fuel", "restaurant", "pharmacy", "hospital") \
                    or tags.get("shop") in ("supermarket", "convenience") \
                    or tags.get("tourism") in ("hotel", "motel"):
                places.setdefault(_norm(name), node_id(lon, lat))
            # Cities, towns and villages are destinations in their own right
            # ("/address Las Cruces to Albuquerque").
            if tags.get("place") in ("city", "town", "village", "hamlet"):
                city_pts.setdefault(_norm(name), []).append((lon, lat))

    for path in pbf_paths:
        print(f"  parsing {os.path.basename(path)}…", flush=True)
        t0 = time.time()
        h = Handler()
        h.apply_file(path, locations=True)
        print(f"    {h.kept}/{h.ways} routable ways in {time.time()-t0:.0f}s "
              f"(nodes so far: {len(lats)})", flush=True)

    print(f"  building CSR graph from {len(raw_edges)} edges…", flush=True)
    n = len(lats)
    deg = array("i", [0]) * n
    for a, b, _d, _nm, ow in raw_edges:
        deg[a] += 1
        if not ow:
            deg[b] += 1
    off = array("i", [0]) * (n + 1)
    for i in range(n):
        off[i + 1] = off[i] + deg[i]

    total = off[n]
    dst = array("i", [0]) * total
    wt = array("f", [0.0]) * total
    enm = array("i", [0]) * total
    cursor = array("i", off)
    for a, b, d, nm, ow in raw_edges:
        sid = street_ids[nm]
        p = cursor[a]
        dst[p], wt[p], enm[p] = b, d, sid
        cursor[a] = p + 1
        if not ow:
            p = cursor[b]
            dst[p], wt[p], enm[p] = a, d, sid
            cursor[b] = p + 1

    # Snap-to-road for address points and POIs. Built here (not in geo.py) so
    # the runtime only needs a plain lookup.
    _cell = 0.02
    _grid: Dict[Tuple[int, int], List[int]] = {}
    for _i in range(n):
        _grid.setdefault((int(lons[_i] // _cell), int(lats[_i] // _cell)), []).append(_i)

    def _nearest(lon: float, lat: float) -> int | None:
        cx, cy = int(lon // _cell), int(lat // _cell)
        for ring in range(0, 12):
            cands: List[int] = []
            for dx in range(-ring, ring + 1):
                for dy in range(-ring, ring + 1):
                    if ring and max(abs(dx), abs(dy)) != ring:
                        continue
                    cands.extend(_grid.get((cx + dx, cy + dy), ()))
            if cands:
                # Prefer a node that is actually on the road graph: an address
                # can sit next to a node that has no edges (isolated stub), and
                # routing from it would fail for no visible reason.
                connected = [i for i in cands if off[i + 1] > off[i]] or cands
                return min(connected,
                           key=lambda i: (lats[i] - lat) ** 2 + (lons[i] - lon) ** 2)
        return None

    # Address points are stored as coordinates until now; resolve each to the
    # nearest road node so a geocoded address is always routable.
    print("  snapping address points to roads…", flush=True)
    addr: Dict[str, List[Tuple[int, int]]] = {}
    for key, pts in addr_pts.items():
        resolved = []
        for number, lon, lat in pts:
            node = _nearest(lon, lat)
            if node is not None:
                resolved.append((number, node))
        if resolved:
            resolved.sort()
            addr[key] = resolved
    print(f"    {len(addr)} streets, {sum(len(v) for v in addr.values())} address points")

    # City/town centroids become searchable destinations.
    for cname, pts in city_pts.items():
        lon = sum(p[0] for p in pts) / len(pts)
        lat = sum(p[1] for p in pts) / len(pts)
        node = _nearest(lon, lat)
        if node is not None:
            places.setdefault(cname, node)
    print(f"    {len(city_pts)} city/town names indexed")

    print(f"  nodes={n} edges={total} streets={len(street_names)} "
          f"address-streets={len(addr)} pois={len(poi_cat)} places={len(places)}")

    return {
        "built_at": int(time.time()),
        "bounds": (south, west, north, east),
        "lats": lats, "lons": lons,
        "off": off, "dst": dst, "wt": wt, "enm": enm,
        "streets": street_names,
        "addr": dict(addr),
        "places": places,
        "poi_lat": poi_lat, "poi_lon": poi_lon,
        "poi_cat": poi_cat, "poi_name": poi_name,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--region", choices=sorted(REGIONS),
                    help="preset area (corridor, tx-nm, border)")
    ap.add_argument("--bbox", help="S,W,N,E override")
    ap.add_argument("--from-pbf", nargs="+", help="use these .pbf files instead of downloading")
    ap.add_argument("--download-only", action="store_true")
    ap.add_argument("--out", default=OUT_PATH)
    args = ap.parse_args()

    region = REGIONS.get(args.region) if args.region else None
    if args.bbox:
        bbox = tuple(float(x) for x in args.bbox.split(","))
        if len(bbox) != 4:
            return print("--bbox needs S,W,N,E") or 2
    elif region:
        bbox = region["bbox"]
        print(f"region: {args.region} — {region['note']}")
    else:
        bbox = DEFAULT_BBOX

    os.makedirs(DATA_DIR, exist_ok=True)

    if args.from_pbf:
        paths = args.from_pbf
    else:
        names = region["sources"] if region else tuple(SOURCES)
        print("Downloading extracts…")
        paths = [download(name, SOURCES[name], os.path.join(DATA_DIR, name + ".osm.pbf"))
                 for name in names]
    if args.download_only:
        print("Download-only; done.")
        return 0

    print("Building…")
    t0 = time.time()
    blob = build(paths, bbox)
    with open(args.out, "wb") as fh:
        pickle.dump(blob, fh, protocol=5)
    size = os.path.getsize(args.out) / 1048576
    print(f"Wrote {args.out} ({size:.1f} MB) in {time.time()-t0:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())