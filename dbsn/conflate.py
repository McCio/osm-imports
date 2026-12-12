"""Step 5: Conflate DBSN output against existing OSM features per province."""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple
from urllib.error import URLError
from urllib.parse import quote, urlencode

import numpy as np
import osmium
import osmium.geom
import yaml
from scipy.optimize import linear_sum_assignment
from shapely import STRtree, from_wkb, from_wkt
from shapely.geometry import MultiPolygon, Polygon
from shapely.geometry import mapping as shapely_mapping
from shapely.ops import unary_union

from dbsn.common import (
    CONFLATE_DIR,
    OSM_DIR,
    Province,
    add_area_arg,
    add_layers_arg,
    add_max_weight_arg,
    add_osm_area_arg,
    load_combined_clip,
    parse_args,
    parse_layers,
    parse_overwrite,
    read_sources,
)
from dbsn.convert import ConvertTask
from dbsn.download_pbf import DownloadPbfTask, _osmium_extract, find_pbf
from dbsn.download_pbf import _normalize as _pbf_normalize
from dbsn.edits import absorb_edits, drop_edited_copies, edited_sibling, pending_edits, unedited_copies, unsaved_copies
from dbsn.layers import area_key, get_layers, layer_slug, resolve_layer_names
from dbsn.legacy_imports import (
    compile_patterns,
    fetch_changeset_meta,
    is_legacy_import,
    layered_patterns,
)
from dbsn.match import match_features
from dbsn.tag_merge import merge_tags
from utils.dag import Result, Task, run_dag
from utils.writers import write_osm_items

_HERE = Path(__file__).parent
_SPECIFICITY_FILE = _HERE / "tag_specificity.yaml"
_CONFIG_FILE = _HERE / "conflate_config.yaml"


@dataclass
class Block:
    """Spatial cluster of conflation outcomes — connected components of buffered
    feature geometries across all buckets."""
    block_id: int
    geometry: Any                      # union of the block's buffered geometries
    counts: dict[str, int]             # bucket name → feature count
    coverage: float                    # fraction of block area covered by features
    is_greenfield: bool = False        # ≥min_new new features, other buckets ≤ ratio


def compute_blocks(buckets: dict[str, list[Any]], config: dict) -> list[Block]:
    """Cluster conflation outcome buckets into spatial blocks.

    Buffers all feature geometries (buffer_m), unions them into connected
    components; each component = one block with per-bucket counts and coverage.
    """
    buffer_m = config.get("block_buffer_m", 50)
    buffer_deg = buffer_m / 111_000

    # Collect (bucket, geometry) pairs; drop empty geometries
    entries = [(bucket, geom) for bucket, geoms in buckets.items()
               for geom in geoms if not geom.is_empty]
    if not entries:
        return []

    # ponytail: single unary_union over all buffered geoms; chunked union
    # if province-scale (100k+ features) proves slow
    geoms = [geom.buffer(buffer_deg) for _, geom in entries]
    unioned = unary_union(geoms)
    parts = list(unioned.geoms) if hasattr(unioned, "geoms") else [unioned]

    # Assign each feature to a block: STRtree over buffered features, query by part
    feat_tree = STRtree(geoms)
    blocks: list[Block] = []
    for i, part in enumerate(parts):
        members = [entries[j] for j in feat_tree.query(part)
                   if geoms[j].intersects(part)]
        counts: dict[str, int] = {}
        for bucket, _ in members:
            counts[bucket] = counts.get(bucket, 0) + 1
        unbuffered = unary_union([geom for _, geom in members])
        coverage = unbuffered.area / part.area if part.area > 0 else 0.0
        min_new = config.get("greenfield_min_new", 10)
        max_other = config.get("greenfield_max_other_ratio", 0.05)
        n_new = counts.get("new", 0)
        n_other = sum(counts.values()) - n_new
        is_greenfield = n_new >= min_new and (n_new == 0 or n_other / n_new <= max_other)
        blocks.append(Block(block_id=i, geometry=part, counts=counts, coverage=coverage,
                            is_greenfield=is_greenfield))
    return blocks


def _blocks_geojson(blocks: list[Block], path: Path) -> None:
    """Write blocks as GeoJSON FeatureCollection; properties carry counts."""
    fc = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": shapely_mapping(b.geometry),
                "properties": {
                    "block_id": b.block_id,
                    "counts": b.counts,
                    "coverage": round(b.coverage, 4),
                    "greenfield": b.is_greenfield,
                },
            }
            for b in blocks
        ],
    }
    path.write_text(json.dumps(fc), encoding="utf-8")


def josm_load_urls(layers: list[tuple[str, Path]], host: str) -> list[str]:
    """Remote-control URLs that import each (layer_name, path) as a new JOSM layer.

    Uses the /import endpoint (verified against JOSM 19613: it accepts file://
    URLs; /load_data wants inline data= and rejects file URLs).
    host includes the port, e.g. "localhost:8111".
    """
    urls = []
    for name, path in layers:
        params = urlencode({
            "new_layer": "true",
            "layer_name": name,
            "url": Path(path).resolve().as_uri(),
        }, quote_via=quote)
        urls.append(f"http://{host}/import?{params}")
    return urls


JOSM_DEFAULT_HOST = "localhost:8111"


def josm_open_file_url(path: Path, host: str) -> str:
    """Remote-control URL that opens `path` as a file-bound layer.

    Unlike /import, /open_file binds the layer to the file, so Cmd+S saves in place
    (verified against JOSM 19678). It cannot name the layer and always adds a new one.
    """
    return f"http://{host}/open_file?filename={quote(str(Path(path).resolve()), safe='')}"


def ensure_edited_copy(path: Path) -> Path:
    """Create the `_edited` sibling by byte copy (keeps upload="never") unless it exists.

    Never overwrites: an existing sibling holds the user's edits. The copy keeps the
    original's mtime, so only a later JOSM save marks it as edited (`pending_edits`).
    """
    edited = edited_sibling(path)
    if not edited.exists():
        shutil.copy2(path, edited)
    return edited


def josm_available(host: str, timeout: float = 1.0) -> bool:
    """True when JOSM remote control answers /version at `host`."""
    try:
        urllib.request.urlopen(f"http://{host}/version", timeout=timeout).close()
    except (URLError, OSError):
        return False
    return True


def resolve_josm_host(josm: str | None, no_josm: bool, osc: str | None = None) -> str | None:
    """Host to open layers in, or None. Explicit --josm/--josm-osc win; otherwise probe the default."""
    if no_josm:
        return None
    if josm:
        return josm
    if osc:
        return osc
    return JOSM_DEFAULT_HOST if josm_available(JOSM_DEFAULT_HOST) else None


def josm_target_provinces(provinces: list, results: dict[str, Result], explicit: bool) -> list:
    """Provinces to open in JOSM: all when --josm was explicit, else only those whose
    conflate task ran (cached ones would pile up layers for unchanged files)."""
    if explicit:
        return list(provinces)
    return [p for p in provinces
            if (r := results.get(f"conflate:{p['code']}")) is not None and r.status == "done"]


def is_zero_delta(
    iou: float,
    merged: dict,
    osm_tags: dict,
    identical_iou: float = 0.95,
) -> bool:
    """True when a 1:1 match adds nothing: high IoU and merged tags equal OSM's.

    These matches are noise for review and are dropped from _conflated.osm.
    """
    return iou >= identical_iou and merged == osm_tags


def _load_specificity() -> dict[str, list[str]]:
    with _SPECIFICITY_FILE.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def _relevant_kv(specificity: dict[str, list[str]]) -> frozenset[tuple[str, str]]:
    """Build a (key, value) set of all tag combinations DBSN can produce."""
    return frozenset((k, v) for k, vals in specificity.items() for v in vals)


def _load_config(code: str, region: str) -> dict:
    with _CONFIG_FILE.open(encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    cfg = dict(raw.get("defaults", {}))
    cfg.update(raw.get("regions", {}).get(region, {}))
    cfg.update(raw.get("provinces", {}).get(code, {}))
    # Top-level sections (e.g. legacy_imports) pass through for sub-key access
    for key in ("legacy_imports",):
        if key in raw:
            cfg[key] = raw[key]
    return cfg


# ---------------------------------------------------------------------------
# OSM tag normalisation (applied before merge/output)
# ---------------------------------------------------------------------------

_DROPPABLE_SOURCES = frozenset({"bing", "Bing"})
_DROPPABLE_NOTES = frozenset({"verificare se man_made=works"})


def _normalise_osm_tags(tags: dict) -> dict:
    t = dict(tags)
    if t.get("source") in _DROPPABLE_SOURCES:
        del t["source"]
    if t.get("note") in _DROPPABLE_NOTES:
        del t["note"]
    if "building:use" in t:
        if t.get("building") == "yes":
            t["building"] = t.pop("building:use")
        elif t.get("building") == t["building:use"]:
            del t["building:use"]
    if t.get("building") == "yes" and "shop" in t:
        t["building"] = "retail"
    return t


# ---------------------------------------------------------------------------
# OSM / PBF parsing
# ---------------------------------------------------------------------------

class _AreaHandler(osmium.SimpleHandler):
    """Collect area features with relevant tags from a PBF or OSM file."""

    def __init__(self, clip=None, relevant_kv: frozenset[tuple[str, str]] = frozenset()):
        super().__init__()
        self.wkbfab = osmium.geom.WKBFactory()
        self.features: list[tuple[str, dict, Any, int]] = []  # (feat_id, tags, geom, version)
        self.part_features: list[tuple[str, dict, Any, int]] = []  # building:part only
        self._clip = clip
        self._relevant_kv = relevant_kv
        self.node_way_count: dict[int, int] = {}
        self.tagged_nodes: dict[int, dict] = {}  # node_id → tags, for every tagged node
        self.way_nodes: dict[int, list[int]] = {}   # way_id → [node_refs]
        self.way_tags: dict[int, dict] = {}         # way_id → tags (all ways)
        self.node_coords: dict[int, tuple[float, float]] = {}  # node_id → (lon, lat)
        self.node_versions: dict[int, int] = {}     # node_id → version

    def node(self, n):
        self.node_versions[n.id] = n.version
        if n.tags:
            self.tagged_nodes[n.id] = dict(n.tags)

    def way(self, w):
        refs = []
        for nd in w.nodes:
            refs.append(nd.ref)
            if nd.location.valid():
                self.node_coords[nd.ref] = (nd.location.lon, nd.location.lat)
        self.way_nodes[w.id] = refs
        self.way_tags[w.id] = dict(w.tags)
        for ref in set(refs):  # a closed ring lists its first node twice
            self.node_way_count[ref] = self.node_way_count.get(ref, 0) + 1

    def area(self, a):
        tags = dict(a.tags)
        has_building = "building" in tags
        has_part = not has_building and "building:part" in tags
        if not has_building and not has_part and not any((k, v) in self._relevant_kv for k, v in tags.items()):
            return
        try:
            wkb = self.wkbfab.create_multipolygon(a)
            geom = from_wkb(bytes.fromhex(wkb))
        except Exception:
            return
        if geom is None or geom.is_empty:
            return
        if self._clip is not None and not self._clip.intersects(geom):
            return
        fid = f"w{a.orig_id()}" if a.from_way() else f"r{a.orig_id()}"
        if has_part:
            self.part_features.append((fid, tags, geom, a.version))
        else:
            self.features.append((fid, tags, geom, a.version))


def _parse_dbsn(osm_path: Path, clip=None) -> list[tuple[str, dict, Any]]:
    """Parse DBSN output OSM file via ElementTree.

    osmium location storage doesn't resolve negative node IDs even with explicit lat/lon,
    so we parse the XML directly.
    """
    tree = ET.parse(str(osm_path))
    root = tree.getroot()

    nodes: dict[int, tuple[float, float]] = {}  # id → (lon, lat)
    for elem in root.iter("node"):
        nid = int(elem.get("id"))
        nodes[nid] = (float(elem.get("lon")), float(elem.get("lat")))

    features: list[tuple[str, dict, Any]] = []
    for elem in root.iter("way"):
        way_id = int(elem.get("id"))
        tags = {t.get("k"): t.get("v") for t in elem.iter("tag")}
        if not tags:
            continue
        refs = [int(nd.get("ref")) for nd in elem.iter("nd")]
        if len(refs) < 4 or refs[0] != refs[-1]:
            continue  # not a closed ring
        try:
            coords = [nodes[r] for r in refs]
        except KeyError:
            continue
        geom: Any = Polygon(coords)
        if not geom.is_valid:
            geom = geom.buffer(0)
        if geom.is_empty:
            continue
        if clip is not None and not clip.intersects(geom):
            continue
        fid = tags.get("ref:dbsn") or f"w{way_id}"
        features.append((fid, tags, geom))

    return features


def _parse_osm(pbf_path: Path, clip=None, relevant_kv: frozenset[tuple[str, str]] = frozenset()) -> tuple[
    list[tuple[str, dict, Any, int]],  # (feat_id, tags, geom, version) — building=* features
    dict[int, int],                    # node_way_count
    dict[int, dict],                   # tagged_nodes: node_id → tags
    dict[int, list[int]],              # way_nodes: way_id → [node_refs]
    dict[int, dict],                   # way_tags: way_id → tags (all ways)
    dict[int, tuple[float, float]],    # node_coords: node_id → (lon, lat)
    dict[int, int],                    # node_versions: node_id → version
    list[tuple[str, dict, Any, int]],  # part_features — building:part=* only (no building=*)
]:
    h = _AreaHandler(clip=clip, relevant_kv=relevant_kv)
    h.apply_file(str(pbf_path), locations=True, idx="flex_mem")
    return (h.features, h.node_way_count, h.tagged_nodes,
            h.way_nodes, h.way_tags, h.node_coords, h.node_versions, h.part_features)


# ---------------------------------------------------------------------------
# Geometry safety check for geometry replacement
# ---------------------------------------------------------------------------

# Shared nodes with these key types block auto-replacement: topology matters for routing/hydro/rail.
_UNSAFE_ADJACENT_KEYS = frozenset({"highway", "waterway", "railway", "natural", "public_transport", "route"})


def _way_nodes_safe(
    osm_feat_id: str,
    way_nodes: dict[int, list[int]],
    node_way_count: dict[int, int],
    tagged_nodes: set[int],
    node_to_ways: dict[int, list[int]],
    way_tags: dict[int, dict],
) -> bool:
    """True if geometry replacement is safe.

    Unsafe if: any node is a tagged POI, OR any shared node belongs to a
    highway/waterway/railway/natural way.  Shared nodes with other buildings,
    barriers, landuse areas, etc. are considered safe — they will be broken by
    the import but do not affect routing or network topology.
    """
    if not osm_feat_id.startswith("w"):
        return False  # relations: never safe to auto-replace
    try:
        way_id = int(osm_feat_id[1:])
    except ValueError:
        return False
    refs = way_nodes.get(way_id)
    if refs is None:
        return False
    return not any(_node_unsafe(ref, way_id, tagged_nodes, node_to_ways, way_tags) for ref in refs)


def _node_unsafe(
    ref: int,
    way_id: int,
    tagged_nodes: set[int],
    node_to_ways: dict[int, list[int]],
    way_tags: dict[int, dict],
) -> bool:
    """A node of `way_id` that is tagged, or shared with a way whose keys make topology matter."""
    return ref in tagged_nodes or any(
        adj != way_id and any(k in _UNSAFE_ADJACENT_KEYS for k in way_tags.get(adj, {}))
        for adj in node_to_ways.get(ref, [])
    )


def unsafe_identity_nodes(
    osm_ids,
    way_nodes: dict[int, list[int]],
    node_coords: dict[int, tuple[float, float]],
    tagged_nodes: dict[int, dict],
    node_to_ways: dict[int, list[int]],
    way_tags: dict[int, dict],
) -> list[tuple[str, float, float, dict]]:
    """Identity nodes (`write_osm_items(identity_nodes=)`) for the unsafe nodes of the given OSM ways.

    Each carries its OSM tags, the default decision `note:conflate:unsafe=detach` and why it is unsafe.
    """
    out: list[tuple[str, float, float, dict]] = []
    seen: set[int] = set()
    for osm_id in osm_ids:
        if not osm_id.startswith("w"):
            continue
        way_id = int(osm_id[1:])
        for ref in way_nodes.get(way_id, []):
            if ref in seen or ref not in node_coords:
                continue
            if not _node_unsafe(ref, way_id, tagged_nodes, node_to_ways, way_tags):
                continue
            seen.add(ref)
            roads = [adj for adj in node_to_ways.get(ref, [])
                     if adj != way_id and any(k in _UNSAFE_ADJACENT_KEYS for k in way_tags.get(adj, {}))]
            reason = "+".join([*(["tagged"] if ref in tagged_nodes else []), *(["shared"] if roads else [])])
            tags = {**tagged_nodes.get(ref, {}), "note:conflate:unsafe": "detach",
                    "note:conflate:unsafe_reason": reason,
                    **({"note:conflate:shared_node_ids": ";".join(f"w{r}" for r in roads)} if roads else {})}
            out.append((f"n{ref}", *node_coords[ref], tags))
    return out


_M_PER_DEG = 111_000.0  # good enough for Italy


def _same_place(a: tuple[float, float], b: tuple[float, float]) -> bool:
    """OSM and its XML files keep 1e-7 degrees."""
    return abs(a[0] - b[0]) < 5e-8 and abs(a[1] - b[1]) < 5e-8


class NodeDecision(NamedTuple):
    """What to do with an unsafe OSM node of a hand-edited way; `lon`/`lat`/`tags` are as drawn in the edited file."""
    action: str  # "carry" | "delete"; an unsafe node without a decision is detached
    lon: float
    lat: float
    tags: dict


def _update_geometry_osc(
    osm_id: str,
    osm_version: int,
    dbsn_geom,
    osm_geom,
    merged_tags: dict,
    way_nodes: dict[int, list[int]],
    node_coords: dict[int, tuple[float, float]],
    node_versions: dict[int, int],
    node_way_count: dict[int, int],
    tagged_nodes: set[int],
    node_to_ways: dict[int, list[int]],
    way_tags: dict[int, dict],
    next_node_id: list[int],  # mutable shared counter; decrements with each new node
    decisions: dict[int, NodeDecision] | None = None,
    new_node_at: dict[tuple[float, float], int] | None = None,  # (lon, lat) → new node there, shared by all ways
    node_place: dict[int, tuple[float, float]] | None = None,  # existing node → where this changeset puts it
) -> tuple[
    list[tuple[int, float, float]],         # node creates: (id, lon, lat)
    list[tuple[int, int, float, float, dict]],  # node modifies: (node_id, version, lon, lat, tags)
    list[tuple[int, int]],                  # node deletes: (node_id, version)
    tuple[str, int, list[int], dict],       # way modify: (osm_id, version, nd_refs, tags)
] | None:
    """Match DBSN vertices to OSM nodes (Hungarian assignment) and produce in-place geometry update.

    Returns None if the way's node refs are missing from node_coords (can't update).
    """
    way_id = int(osm_id[1:])
    osm_refs = way_nodes.get(way_id, [])
    if not osm_refs:
        return None

    if isinstance(dbsn_geom, MultiPolygon):
        dbsn_geom = max(dbsn_geom.geoms, key=lambda g: g.area)
    dbsn_coords: list[tuple[float, float]] = list(dbsn_geom.exterior.coords)[:-1]

    # Closed OSM ring → strip duplicate tail; keep only refs with known coordinates
    raw_ring = osm_refs[:-1] if osm_refs[0] == osm_refs[-1] else list(osm_refs)
    osm_ring = [r for r in raw_ring if r in node_coords]
    if not osm_ring:
        return None

    M, N = len(dbsn_coords), len(osm_ring)

    centroid_dist_m = dbsn_geom.centroid.distance(osm_geom.centroid) * _M_PER_DEG
    b = dbsn_geom.bounds
    bbox_diag_m = ((b[2] - b[0]) ** 2 + (b[3] - b[1]) ** 2) ** 0.5 * _M_PER_DEG
    threshold_m = max(1.0, min(15.0, max(centroid_dist_m * 0.5, bbox_diag_m * 0.1)))

    # MxN cost matrix padded to square for linear_sum_assignment
    size = max(M, N)
    cost = np.full((size, size), 1e9)
    decisions = decisions or {}
    # a carried node is placed by where the user drew it, not where OSM has it
    osm_pos = [(decisions[r].lon, decisions[r].lat) if r in decisions and decisions[r].action == "carry"
               else node_coords[r] for r in osm_ring]
    for di, (dlon, dlat) in enumerate(dbsn_coords):
        for ni, (olon, olat) in enumerate(osm_pos):
            dx, dy = (dlon - olon) * _M_PER_DEG, (dlat - olat) * _M_PER_DEG
            cost[di, ni] = (dx * dx + dy * dy) ** 0.5

    row_ind, col_ind = linear_sum_assignment(cost)

    node_creates: list[tuple[int, float, float]] = []
    node_modifies: list[tuple[int, int, float, float, dict]] = []
    matched_dbsn: set[int] = set()
    matched_osm: set[int] = set()
    nd_refs: dict[int, int] = {}  # di → node_id
    new_node_at = {} if new_node_at is None else new_node_at
    node_place = {} if node_place is None else node_place

    def alloc(lon, lat) -> int:
        place = (round(lon, 7), round(lat, 7))
        if place not in new_node_at:
            new_node_at[place] = next_node_id[0]
            next_node_id[0] -= 1
            node_creates.append((new_node_at[place], lon, lat))
        return new_node_at[place]

    for di, ni in zip(row_ind, col_ind, strict=False):
        if di >= M or ni >= N or cost[di, ni] > threshold_m:
            continue
        matched_dbsn.add(di)
        matched_osm.add(ni)
        dlon, dlat = dbsn_coords[di]
        ref = osm_ring[ni]
        decision = decisions.get(ref)
        if decision and decision.action == "carry":  # decided: reused and moved whatever else it is attached to
            node_modifies.append((ref, node_versions.get(ref, 1), dlon, dlat, decision.tags))
            nd_refs[di] = ref
        elif decision and decision.action == "delete":
            nd_refs[di] = alloc(dlon, dlat)
        elif _node_unsafe(ref, way_id, tagged_nodes, node_to_ways, way_tags):
            if _same_place(node_coords[ref], (dlon, dlat)):
                nd_refs[di] = ref  # not moved by the edit: the node keeps its tags and its other ways
            else:
                nd_refs[di] = alloc(dlon, dlat)
        elif ref in node_place:
            # the first way that moved this shared node decided where it goes: it has one position, so this
            # way uses it there, or gets a new node when it wants the node at another place
            nd_refs[di] = ref if _same_place(node_place[ref], (dlon, dlat)) else alloc(dlon, dlat)
        else:
            node_place[ref] = (dlon, dlat)
            node_modifies.append((ref, node_versions.get(ref, 1), dlon, dlat, {}))
            nd_refs[di] = ref

    for di in range(M):
        if di not in matched_dbsn:
            nd_refs[di] = alloc(*dbsn_coords[di])

    node_deletes: list[tuple[int, int]] = []
    for ni in range(N):
        ref = osm_ring[ni]
        decided = ref in decisions and decisions[ref].action == "delete"
        if ref in node_place:  # another way keeps this shared node
            continue
        if decided or (ni not in matched_osm and node_way_count.get(ref, 0) <= 1 and ref not in tagged_nodes):
            node_deletes.append((ref, node_versions.get(ref, 1)))

    return (
        node_creates,
        node_modifies,
        node_deletes,
        (osm_id, osm_version, [nd_refs[di] for di in range(M)], merged_tags),
    )


def node_decisions(res: dict) -> dict[int, NodeDecision]:
    """`NodeDecision`s of a resolutions entry (`carry_nodes` / `delete_nodes`, written by `edits`), by node id."""
    out = {int(n[1:]): NodeDecision("carry", c["lon"], c["lat"], c["tags"])
           for n, c in res.get("carry_nodes", {}).items()}
    out.update({int(n[1:]): NodeDecision("delete", 0.0, 0.0, {}) for n in res.get("delete_nodes", [])})
    return out


def osm_geometry_edit_osc(
    osm_id: str,
    osm_version: int,
    tags: dict,
    edit_geom,
    osm_geom,
    way_nodes: dict[int, list[int]],
    node_coords: dict[int, tuple[float, float]],
    node_versions: dict[int, int],
    node_way_count: dict[int, int],
    tagged_nodes: set[int],
    node_to_ways: dict[int, list[int]],
    way_tags: dict[int, dict],
    next_node_id: list[int],
    decisions: dict[int, NodeDecision] | None = None,
    new_node_at: dict[tuple[float, float], int] | None = None,
    node_place: dict[int, tuple[float, float]] | None = None,
):
    """In-place way update for the shape the user drew over an OSM-only way; unsafe nodes are detached.

    None covers relations and ways without node refs: the caller keeps the feature for review.
    """
    if not osm_id.startswith("w"):
        return None
    return _update_geometry_osc(
        osm_id, osm_version, edit_geom, osm_geom, tags,
        way_nodes, node_coords, node_versions, node_way_count, tagged_nodes, node_to_ways, way_tags,
        next_node_id, decisions, new_node_at, node_place,
    )


# ---------------------------------------------------------------------------
# osmChange writing
# ---------------------------------------------------------------------------

_OSC_STRIP = frozenset({"osm:id", "ref:dbsn", "note:conflate", "note:conflate:geometry",
                        "note:conflate:shared_node_ids"})


def _osc_tags(tags: dict, keep_source: bool = False) -> dict:
    """Tags for the osmChange. `source` stays only where the OSM geometry is kept; geometry that
    comes from DBSN (created, or edited by hand) carries none: the changeset names the source."""
    return {k: v for k, v in tags.items()
            if k not in _OSC_STRIP and (keep_source or k != "source")
            and not k.startswith("note:conflate:") and not k.startswith("-")}


def _with_osm_source(tags: dict, osm_tags: dict) -> dict:
    """`tags` with `source` exactly as OSM has it (merging never edits it where OSM geometry is kept)."""
    out = {k: v for k, v in tags.items() if k != "source"}
    if "source" in osm_tags:
        out["source"] = osm_tags["source"]
    return out


_DECIDABLE_AMBIGUOUS = frozenset({"near_miss", "shape_match", "ambiguous", "contained_by", "has_part"})


def forced_matches(resolutions: dict[str, dict], dbsn_ids: set[str], osm_ids: set[str]) -> list[tuple[str, str]]:
    """`(dbsn_id, osm_id)` of every `match` resolution (the user removed the OSM member of a near miss) whose two
    features still exist; both were kept out of the matching, so the pair is added to its result."""
    return [
        (res["dbsn_classid"], osm_id) for osm_id, res in resolutions.items()
        if res.get("decision") == "match" and res.get("dbsn_classid") in dbsn_ids and osm_id in osm_ids
    ]


def resolve_has_part(
    matched: list[tuple[str, str]],
    candidates: list[tuple[str, Any]],
    dbsn_geoms: dict[str, Any],
    threshold: float,
) -> tuple[list[tuple[str, str]], dict[str, tuple[str, list[str]]]]:
    """Split the 1:1 `matched` pairs: a DBSN feature that contains unmatched OSM `candidates` (`(osm_id, geom)`,
    at least `threshold` of the candidate's area inside) is ambiguity, not a pair.

    Returns the pairs left clear and `{dbsn_id: (mate osm_id, [contained osm ids])}` for the others.
    """
    if not matched:
        return [], {}
    tree = STRtree([dbsn_geoms[d] for d, _ in matched])
    contained: dict[int, list[str]] = {}
    for osm_id, geom in candidates:
        if geom.area <= 0:
            continue
        for i in tree.query(geom):
            if geom.intersection(dbsn_geoms[matched[i][0]]).area / geom.area >= threshold:
                contained.setdefault(int(i), []).append(osm_id)
                break
    clear = [pair for i, pair in enumerate(matched) if i not in contained]
    return clear, {matched[i][0]: (matched[i][1], ids) for i, ids in contained.items()}


def is_decidable(tags: dict, suffix: str) -> bool:
    """Does a review feature carry a `note:conflate:decision` the user can set? (values: README, `dbsn.edits`)

    `_conflated` pairs, the members of `_ambiguous` conflicts and contained OSM features (the `has_part` DBSN
    member included), and a suggested legacy delete.
    """
    note = tags.get("note:conflate", "")
    kind = note.split(",")[0]
    if suffix == "_conflated.osm":
        return kind.startswith("osm=")
    return suffix == "_ambiguous.osm" and (
        kind in _DECIDABLE_AMBIGUOUS or (kind == "legacy_import" and "suggest=delete" in note)
    )


def apply_new_resolution(tags: dict, geom, res: dict) -> tuple[dict, Any]:
    """Apply a `dbsn:<id>` resolution (tag overrides, geometry WKT) to a feature about to be created."""
    if res.get("tags"):
        tags = _apply_overrides(tags, res["tags"])
    if res.get("geometry"):
        geom = from_wkt(res["geometry"])
    return tags, geom


def _apply_overrides(base: dict, overrides: dict) -> dict:
    """Merge overrides into base; keys starting with '-' delete the corresponding base key."""
    result = dict(base)
    for k, v in overrides.items():
        if k.startswith("-"):
            result.pop(k[1:], None)
        else:
            result[k] = v
    return result


def _way_nd_refs(osm_id: str, way_nodes: dict[int, list[int]]) -> list[int] | None:
    """Return nd refs for a way (without closing node), or None for relations/missing."""
    if not osm_id.startswith("w"):
        return None
    refs = way_nodes.get(int(osm_id[1:]))
    if not refs:
        return None
    # way_nodes includes closing node; _osc_write re-closes via nd_refs[0]
    return refs[:-1] if refs[-1] == refs[0] else refs


def _review_summary(resolutions: dict[str, dict]) -> str:
    """`3 skipped, 15 reshaped`: what the resolutions did, zero counts left out."""
    def kind(res: dict) -> str | None:
        decision = res.get("decision")
        if decision in ("skip", "delete", "keep_osm", "match"):
            return {"skip": "skipped", "delete": "deleted", "keep_osm": "kept OSM", "match": "matched"}[decision]
        return "reshaped" if res.get("geometry") or res.get("tags") else None

    counts = Counter(filter(None, map(kind, resolutions.values())))
    labels = ("skipped", "reshaped", "deleted", "kept OSM", "matched")
    return ", ".join(f"{counts[label]} {label}" for label in labels if counts[label])


def changeset_text(n_create: int, n_modify: int, n_delete: int, sources: list[str],
                   resolutions: dict[str, dict], region: str = "") -> str:
    """Ready-to-paste changeset tags: a comment computed from the counts (`Reviewed import:` first, and
    what the resolutions did in brackets, when any exist) and the DBSN `source` values, `;`-joined, first
    seen first. The bare `Regione` is named after the province's region."""
    counts = (("added", n_create), ("updated", n_modify), ("deleted", n_delete))
    comment = ", ".join(f"{verb} {n} feature{'s' * (n != 1)}" for verb, n in counts if n)
    if resolutions:
        summary = _review_summary(resolutions)
        comment = f"Reviewed import: {comment}" + (f" ({summary})" if summary else "")
    else:
        comment = comment.capitalize()
    parts = (s for value in sources for s in value.split(";") if s)
    source = ";".join(dict.fromkeys(f"Regione {region}" if region and s == "Regione" else s for s in parts))
    return f"comment={comment}\n" + (f"source={source}\n" if source else "")


_CLOSE_NODES_M = 0.05  # iD (validations/close_nodes) reports two consecutive nodes of a building this close


def _too_near(a: tuple[float, float], b: tuple[float, float]) -> bool:
    """Judged on the 1e-7 degree places OSM keeps, like iD."""
    a, b = (round(a[0], 7), round(a[1], 7)), (round(b[0], 7), round(b[1], 7))
    lon_m = math.cos(math.radians(a[1])) * _M_PER_DEG
    return math.hypot((a[0] - b[0]) * lon_m, (a[1] - b[1]) * _M_PER_DEG) <= _CLOSE_NODES_M


def merge_close_nodes(
    rings: list[list[int]],  # node ids per way, no closing duplicate; edited in place
    pos: dict[int, tuple[float, float]],  # node → (lon, lat); a node that absorbs its neighbour moves to the midpoint
    fixed: set[int],  # nodes that must neither move nor go: tagged, or used by a way outside `rings`
) -> tuple[set[int], set[int]]:
    """Merge consecutive nodes of a ring that iD would report as too close. Returns (dropped, moved) nodes.

    The node that other rings or `fixed` use is kept and the other replaced by it; when neither is used
    elsewhere they merge at the midpoint; when both are, they stay. A ring never goes below three nodes.
    """
    users = Counter(n for ring in rings for n in set(ring))

    def shared(n: int) -> bool:
        return n in fixed or users[n] > 1

    dropped: set[int] = set()
    moved: set[int] = set()
    for ring in rings:
        merged = True
        while merged and len(ring) > 3:
            merged = False
            for i, a in enumerate(ring):
                b = ring[(i + 1) % len(ring)]
                if a == b or a not in pos or b not in pos or not _too_near(pos[a], pos[b]):
                    continue
                if shared(a) and shared(b):
                    continue
                keep, drop = (b, a) if shared(b) and not shared(a) else (a, b)
                if not shared(keep):
                    pos[keep] = ((pos[a][0] + pos[b][0]) / 2, (pos[a][1] + pos[b][1]) / 2)
                    moved.add(keep)
                ring.remove(drop)
                users[drop] -= 1
                if not users[drop]:
                    dropped.add(drop)
                merged = True
                break
    return dropped, moved - dropped


_OVERLAP_BIG_M2 = 1.0      # above this, only a vertex within _SNAP_SMALL_M of the other edge is joined
_SNAP_BIG_M = 0.10        # small overlaps: a corner this close to the other wall belongs on it
_SNAP_SMALL_M = 0.05      # big overlaps: only a corner this close (iD's close-node distance)
_OVERLAP_REPORT_M2 = 0.01  # remaining overlap below this is rounding noise


def _project_to_ring(pt, coords):
    """(distance, segment index, t, point) of the nearest perpendicular foot inside a ring segment."""
    best = None
    for i, (a, b) in enumerate(zip(coords, [*coords[1:], coords[0]], strict=True)):
        dx, dy = b[0] - a[0], b[1] - a[1]
        if dx == dy == 0:
            continue
        t = ((pt[0] - a[0]) * dx + (pt[1] - a[1]) * dy) / (dx * dx + dy * dy)
        if not 0 < t < 1:
            continue
        proj = (a[0] + t * dx, a[1] + t * dy)
        d = math.hypot(pt[0] - proj[0], pt[1] - proj[1])
        if best is None or d < best[0]:
            best = (d, i, t, proj)
    return best


def join_overlapping_rings(
    entries: list[dict],  # {"refs": [node ids] (mutated), "key": str, "in_changeset": bool}
    pos: dict[int, tuple[float, float]],  # node → (lon, lat), mutated when a vertex snaps
    movable: set[int],  # nodes that may move: created, or existing untagged nodes used by one way only
    *,
    big_area_m2: float = _OVERLAP_BIG_M2,
    snap_big_m: float = _SNAP_BIG_M,
    snap_small_m: float = _SNAP_SMALL_M,
) -> tuple[dict[int, tuple[float, float]], list[dict]]:
    """Join overlapping buildings: a vertex on/near the other's edge becomes a shared node.

    A pair must actually overlap. A vertex within `snap_big_m` joins when the overlap is at most
    `big_area_m2`, within `snap_small_m` above it. Returns (moved, report): moved = {node: (lon, lat)};
    report = one dict per pair still overlapping, with the intersection ring in lon/lat.
    """
    moved: dict[int, tuple[float, float]] = {}
    report: list[dict] = []
    if not pos or len(entries) < 2:
        return moved, report
    lat0 = sum(lat for _lon, lat in pos.values()) / len(pos)
    mx, my = _M_PER_DEG * math.cos(math.radians(lat0)), _M_PER_DEG
    xy = {n: (lon * mx, lat * my) for n, (lon, lat) in pos.items()}

    def poly(refs):
        coords = [xy[n] for n in refs if n in xy]
        if len(coords) < 3:
            return None
        p = Polygon(coords)
        return p if p.is_valid else p.buffer(0)

    polys = [poly(e["refs"]) for e in entries]
    valid = [i for i, p in enumerate(polys) if p is not None and not p.is_empty]
    if len(valid) < 2:
        return moved, report
    valid_polys = [polys[i] for i in valid]
    tree = STRtree(valid_polys)
    for vi, vj in tree.query(valid_polys, predicate="intersects").T:
        i, j = valid[vi], valid[vj]
        if i >= j or not (entries[i]["in_changeset"] or entries[j]["in_changeset"]):
            continue
        area = polys[i].intersection(polys[j]).area
        if area <= 0:
            continue
        threshold = snap_small_m if area > big_area_m2 else snap_big_m
        joined = 0
        for a, b in ((i, j), (j, i)):
            other = entries[b]
            other_xy = [xy[n] for n in other["refs"]]
            for n in list(entries[a]["refs"]):
                if n not in xy or n in other["refs"]:
                    continue
                hit = _project_to_ring(xy[n], other_xy)
                if hit is None:
                    continue
                d, seg, t, point = hit
                if d > threshold:
                    continue
                seg_len = math.dist(other_xy[seg], other_xy[(seg + 1) % len(other_xy)])
                if min(t * seg_len, (1 - t) * seg_len) <= snap_small_m:
                    continue  # shortcut: a corner this close needs a cross-ring merge, not an insert
                if d > 1e-9:
                    if n not in movable:
                        continue
                    xy[n] = point
                    pos[n] = (point[0] / mx, point[1] / my)
                    moved[n] = pos[n]
                other["refs"].insert(seg + 1, n)
                joined += 1
        pa, pb = poly(entries[i]["refs"]), poly(entries[j]["refs"])
        if pa is None or pb is None:
            continue
        inter = pa.intersection(pb)
        if inter.area <= _OVERLAP_REPORT_M2:
            continue
        polygons = [inter] if inter.geom_type == "Polygon" else [
            g for g in getattr(inter, "geoms", []) if g.geom_type == "Polygon"]
        report.append({
            "a": entries[i]["key"], "b": entries[j]["key"],
            "area_m2": round(inter.area, 2), "joined": joined,
            "geometry": {"type": "MultiPolygon", "coordinates": [
                [[(x / mx, y / my) for x, y in p.exterior.coords]] for p in polygons]},
        })
    return moved, report


def _osc_write(
    path: Path,
    way_creates: list[tuple[dict, Any]],         # (tags, geom) — new building features
    way_tag_modifies: list[tuple[str, int, dict]], # (osm_id, version, tags) — tag-only
    way_deletes: list[tuple[str, int]],           # (osm_id, version)
    node_creates: list[tuple[int, float, float]] = (),   # (id, lon, lat) — from geom updates
    node_modifies: list[tuple[int, int, float, float, dict]] = (),  # (node_id, version, lon, lat, tags)
    node_deletes: list[tuple[int, int]] = (),     # (node_id, version) — isolated removed nodes
    geom_way_modifies: list[tuple[str, int, list[int], dict]] = (),  # (osm_id, ver, nd_refs, tags)
    next_node_id: list[int] | None = None,        # counter for new building-create node IDs
    way_nodes: dict[int, list[int]] | None = None,  # way_id → refs, so tag-only way modifies keep their nodes
    node_at: dict[tuple[float, float], int] | None = None,  # (lon, lat) → node there, shared with this run; mutated
    node_coords: dict[int, tuple[float, float]] | None = None,  # existing nodes' places, for the checks below
    node_way_count: dict[int, int] | None = None,  # existing node → ways using it, ditto
    tagged_nodes: dict[int, dict] | None = None,  # existing nodes with tags, ditto
    node_versions: dict[int, int] | None = None,  # existing node → version, for a node moved by the overlap fix
    osm_rings: list[tuple[int, int, list[int], dict]] | None = None,  # untouched building ways: (id, ver, refs, tags)
) -> tuple[int, list[dict], dict[str, dict]]:
    """Write the osmChange.

    Returns (nodes `merge_close_nodes` removed, remaining overlaps, final rings): `final["create"][i]`
    for the i-th `way_creates` item and `final["geom"|"tag"|"osm"][osm_id]` for the way entries.
    """
    if next_node_id is None:
        next_node_id = [-1]
    node_coords, node_way_count, tagged_nodes = node_coords or {}, node_way_count or {}, tagged_nodes or {}
    node_modifies, way_tag_modifies = list(node_modifies), list(way_tag_modifies)
    way_nodes = way_nodes or {}
    root = ET.Element("osmChange", attrib={"version": "0.6"})

    # --- nodes and rings of the new buildings; touching buildings share their corner nodes ---
    node_pos = {nid: (lon, lat) for nid, lon, lat in node_creates}  # created nodes (geometry updates first)
    node_by_place: dict[tuple[float, float], int] = node_at if node_at is not None else {}
    create_rings: list[tuple[dict, list[int], int]] = []  # (tags, ring, index in way_creates)
    for index, (tags, geom) in enumerate(way_creates):
        ids: list[int] = []
        for lon, lat in _geom_to_exterior_coords(geom):
            place = (round(lon, 7), round(lat, 7))
            if place not in node_by_place:  # else: a new building touching this one, or a reshaped OSM one
                node_by_place[place] = next_node_id[0]
                next_node_id[0] -= 1
                node_pos[node_by_place[place]] = (lon, lat)
            ids.append(node_by_place[place])
        if ids:
            create_rings.append((tags, ids, index))

    # --- nodes and rings of the ways the changeset touches, plus the untouched buildings it may join ---
    modified = {n[0]: n for n in node_modifies}
    geom_rings = [list(refs) for _, _, refs, _ in geom_way_modifies]
    in_changeset = Counter(n for ring in geom_rings for n in set(ring))
    mod_pos = {n: (lon, lat) for n, _v, lon, lat, _t in node_modifies}
    pos = {n: p for ring in [*(ids for _, ids, _ in create_rings), *geom_rings] for n in ring
           if (p := node_pos.get(n) or mod_pos.get(n) or node_coords.get(n))}
    entries = [{"refs": ids, "key": f"new:{i}", "in_changeset": True, "kind": "create", "index": index}
               for i, (_tags, ids, index) in enumerate(create_rings, start=1)]
    entries += [{"refs": ids, "key": osm_id, "in_changeset": True, "kind": "geom"}
                for (osm_id, _v, _old, _tags), ids in zip(geom_way_modifies, geom_rings, strict=True)]
    tag_refs: dict[str, list[int]] = {}
    for osm_id, _version, _tags in way_tag_modifies:
        refs = _way_nd_refs(osm_id, way_nodes or {})
        if refs is not None and len(refs) >= 3:
            tag_refs[osm_id] = list(refs)
            entries.append({"refs": tag_refs[osm_id], "key": osm_id, "in_changeset": True, "kind": "tag"})
    osm_entries = []
    for wid, version, refs, tags in osm_rings or []:
        base = refs[:-1] if refs and refs[-1] == refs[0] else list(refs)
        if len(base) < 3:
            continue
        entry = {"refs": list(base), "key": f"w{wid}", "in_changeset": False, "kind": "osm"}
        osm_entries.append((entry, wid, version, list(base), tags))
        entries.append(entry)
    for entry in entries:  # the helper needs the places of the untouched ways' nodes too
        for n in entry["refs"]:
            if n not in pos and n in node_coords:
                pos[n] = node_coords[n]

    # --- nodes too near for iD: merged before anything is written ---
    # an existing node stays as it is when this changeset does not move it, it has tags, or a way outside
    # the reshaped ones uses it
    fixed = {n for n in pos if n > 0 and (n not in modified or modified[n][4] or n in tagged_nodes
                                          or node_way_count.get(n, 0) > in_changeset[n])}
    merge_rings = [*(ids for _, ids, _ in create_rings), *geom_rings]
    dropped, moved = merge_close_nodes(merge_rings, pos, fixed)
    node_deletes = [*node_deletes, *((n, modified[n][1]) for n in sorted(dropped) if n in modified)]

    # --- overlapping buildings: a vertex on/near the other's edge becomes a shared node ---
    movable = {n for n in pos if n < 0 and n not in dropped}
    movable |= {n for n in pos if n > 0 and n not in tagged_nodes and n not in modified
                and n not in dropped and node_way_count.get(n, 0) == 1}
    moved_nodes, overlaps = join_overlapping_rings(entries, pos, movable)
    for osm_id, refs in tag_refs.items():
        way_nodes[int(osm_id[1:])] = refs
    for entry, wid, version, original, tags in osm_entries:
        if entry["refs"] != original:  # an untouched way got a vertex: written as a tag-only modify
            way_nodes[wid] = entry["refs"]
            way_tag_modifies.append((f"w{wid}", version, tags))
    for n, (lon, lat) in moved_nodes.items():
        if n in node_pos:
            node_pos[n] = (lon, lat)
        elif n in modified:
            i = next(i for i, m in enumerate(node_modifies) if m[0] == n)
            node_modifies[i] = (n, node_modifies[i][1], lon, lat, node_modifies[i][4])
        else:
            node_modifies.append((n, (node_versions or {}).get(n, 1), lon, lat, {}))
            modified[n] = node_modifies[-1]

    # The rings as they are written, for the review files: they are the same geometry the .osc carries.
    final: dict[str, dict] = {"create": {}, "geom": {}, "tag": {}, "osm": {}}
    for entry in entries:
        if not all(n in pos for n in entry["refs"]):
            continue
        coords = [pos[n] for n in entry["refs"]]
        if entry["kind"] == "create":
            final["create"][entry["index"]] = coords
        else:
            final[entry["kind"]][entry["key"]] = coords

    # --- create ---
    has_creates = create_rings or node_pos
    if has_creates:
        create_el = ET.SubElement(root, "create")
        for nid, (lon, lat) in node_pos.items():
            if nid not in dropped:
                lon, lat = pos.get(nid, (lon, lat))
                ET.SubElement(create_el, "node", attrib={
                    "id": str(nid), "lat": f"{lat:.7f}", "lon": f"{lon:.7f}",
                    "version": "1", "action": "create",
                })
        for way_id, (tags, nd_ids, _index) in enumerate(create_rings, start=1):
            w = ET.SubElement(create_el, "way", attrib={"id": str(-way_id), "version": "1", "action": "create"})
            for ref in [*nd_ids, nd_ids[0]]:  # close ring
                ET.SubElement(w, "nd", attrib={"ref": str(ref)})
            for k, v in _osc_tags(tags).items():
                ET.SubElement(w, "tag", attrib={"k": k, "v": str(v)})

    # --- modify ---
    has_modifies = way_tag_modifies or node_modifies or geom_way_modifies
    if has_modifies:
        modify_el = ET.SubElement(root, "modify")
        # Node moves first so way nd-refs resolve correctly
        for node_id, version, lon, lat, tags in node_modifies:
            if node_id in dropped:
                continue
            if node_id in moved:
                lon, lat = pos[node_id]
            node_el = ET.SubElement(modify_el, "node", attrib={
                "id": str(node_id), "version": str(version), "action": "modify",
                "lat": f"{lat:.7f}", "lon": f"{lon:.7f}",
            })
            for k, v in _osc_tags(tags, keep_source=True).items():  # a node modify replaces all tags
                ET.SubElement(node_el, "tag", attrib={"k": k, "v": str(v)})
        # Way geometry updates (nd refs + tags)
        for (osm_id, version, _old_refs, tags), nd_refs in zip(geom_way_modifies, geom_rings, strict=True):
            raw_id = osm_id[1:]
            w = ET.SubElement(modify_el, "way", attrib={
                "id": raw_id, "version": str(version), "action": "modify",
            })
            for ref in [*nd_refs, nd_refs[0]]:  # close ring
                ET.SubElement(w, "nd", attrib={"ref": str(ref)})
            for k, v in _osc_tags(tags).items():
                ET.SubElement(w, "tag", attrib={"k": k, "v": str(v)})
        # Tag-only way modifies
        for osm_id, version, tags in way_tag_modifies:
            osm_type = "relation" if osm_id.startswith("r") else "way"
            el = ET.SubElement(modify_el, osm_type, attrib={
                "id": osm_id[1:], "version": str(version), "action": "modify",
            })
            if nd_refs := _way_nd_refs(osm_id, way_nodes or {}):
                for ref in [*nd_refs, nd_refs[0]]:  # close ring
                    ET.SubElement(el, "nd", attrib={"ref": str(ref)})
            for k, v in _osc_tags(tags, keep_source=True).items():
                ET.SubElement(el, "tag", attrib={"k": k, "v": str(v)})

    # --- delete ---
    has_deletes = way_deletes or node_deletes
    if has_deletes:
        delete_el = ET.SubElement(root, "delete", attrib={"if-unused": "true"})
        for osm_id, version in way_deletes:
            osm_type = "relation" if osm_id.startswith("r") else "way"
            ET.SubElement(delete_el, osm_type, attrib={
                "id": osm_id[1:], "version": str(version), "action": "delete",
            })
        for node_id, version in node_deletes:
            ET.SubElement(delete_el, "node", attrib={
                "id": str(node_id), "version": str(version), "action": "delete",
            })

    ET.indent(root, space="  ")
    tree = ET.ElementTree(root)
    with path.open("w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        tree.write(f, encoding="unicode")
    return len(dropped), overlaps, final


def _geom_to_exterior_coords(geom) -> list[tuple[float, float]]:
    """Return exterior ring coordinates (without closing duplicate) from a Shapely geometry."""
    if isinstance(geom, Polygon):
        return list(geom.exterior.coords)[:-1]
    if isinstance(geom, MultiPolygon):
        largest = max(geom.geoms, key=lambda g: g.area)
        return list(largest.exterior.coords)[:-1]
    return []


def _with_exterior(geom, coords: list[tuple[float, float]]):
    """`geom` with the exterior of the part `_geom_to_exterior_coords` reads replaced by `coords`.

    The other parts and the holes stay, so a review feature keeps the shape the changeset gives it.
    """
    if len(coords) < 3:
        return geom
    ring = list(coords)
    if isinstance(geom, Polygon):
        if list(geom.exterior.coords)[:-1] == ring:
            return geom
        return Polygon(ring, geom.interiors)
    if isinstance(geom, MultiPolygon):
        parts = list(geom.geoms)
        largest = max(range(len(parts)), key=lambda i: parts[i].area)
        if list(parts[largest].exterior.coords)[:-1] == ring:
            return geom
        parts[largest] = Polygon(ring, parts[largest].interiors)
        return MultiPolygon(parts)
    return geom


# ---------------------------------------------------------------------------
# Output path helpers
# ---------------------------------------------------------------------------

def _slugs(area: str | None, osm_area: str | None, layers: str = "") -> tuple[str, str]:
    """(area_slug, out_slug). area_slug = area + layer slug and names the convert output;
    out_slug adds the --osm-area slug and names conflate dirs and files, so slugged runs
    never shadow unslugged outputs."""
    area_slug = (f"_{area_key(area)}" if area else "") + layers
    osm_area_slug = f"_osm-{_pbf_normalize(osm_area)}" if osm_area else ""
    return area_slug, area_slug + osm_area_slug


def _conflate_dir(code: str, date: str, out_slug: str = "") -> Path:
    return CONFLATE_DIR / f"{code}_{date}{out_slug}"


def _out(code: str, date: str, suffix: str, out_slug: str = "") -> Path:
    return _conflate_dir(code, date, out_slug) / f"{code}_{date}{out_slug}{suffix}"


def print_conflate_outputs(
    provinces: list, area: str | None, osm_area: str | None, layer_names: list[str] | None = None,
) -> None:
    """Print the output folder and the changeset suggestion of every selected province
    that has conflate outputs, cached runs included."""
    for p in provinces:
        code, date = p["code"], p["date"]
        _, out_slug = _slugs(area, osm_area, layer_slug(resolve_layer_names(p, area, layer_names)))
        if not _conflate_dir(code, date, out_slug).is_dir():
            continue
        print(f"  [out    ] {code}: {_conflate_dir(code, date, out_slug)}")
        changeset = _out(code, date, "_changeset.txt", out_slug)
        text = changeset.read_text(encoding="utf-8") if changeset.exists() else ""
        if text.strip():
            print(f"  [upload ] {code}: suggested tags when uploading "
                  "(source= is required by the data licences):")
            print(text.rstrip("\n"))


def _write_overlaps(path: Path, report: list[dict]) -> None:
    """GeoJSON of the building pairs that still overlap after the join."""
    path.write_text(json.dumps({
        "type": "FeatureCollection",
        "features": [{"type": "Feature",
                      "properties": {k: v for k, v in item.items() if k != "geometry"},
                      "geometry": item["geometry"]} for item in report],
    }, indent=1), encoding="utf-8")


# ---------------------------------------------------------------------------
# Core conflation run
# ---------------------------------------------------------------------------

def _staleness_reason(code: str, area: str | None, outputs: list[Path]) -> str | None:
    """Return why existing outputs should be rebuilt, or None if fresh.

    Compares input mtimes against the newest output mtime. The PBF is the input
    that changes out-of-band (server date rolls → new file, --overwrite pbf);
    the DBSN OSM input is produced by the DAG's own convert dependency chain.
    """
    if not all(o.exists() for o in outputs):
        return None  # incomplete outputs → _run's own existence check governs
    out_mtime = max(o.stat().st_mtime for o in outputs)
    pbf_slug = _pbf_normalize(area) if area else ""
    pbf = find_pbf(code, pbf_slug)
    if pbf is not None and pbf.stat().st_mtime > out_mtime:
        return f"PBF {pbf.name} is newer than outputs"
    return None


def _clip_pbf(pbf: Path, dst: Path, clip) -> Path:
    """Clip pbf to the run's geometry (rebuilt when older than pbf), so _parse_osm's node and way
    registries cover the clip instead of the whole province. find_pbf globs never match this name."""
    if not dst.exists() or dst.stat().st_mtime < pbf.stat().st_mtime:
        print(f"  [clip   ] {pbf.name} → {dst.name}")
        _osmium_extract(pbf, dst, clip)
    return dst


def _run(
    p: Province,
    overwrite_conflate: bool,
    area: str | None,
    config: dict,
    specificity: dict[str, list[str]],
    review_identical: bool = False,
    osm_area: str | None = None,
    layer_names: list[str] | None = None,
) -> None:
    code, date = p["code"], p["date"]
    area_slug, out_slug = _slugs(area, osm_area, layer_slug(resolve_layer_names(p, area, layer_names)))
    out_dir = _conflate_dir(code, date, out_slug)

    # Find DBSN OSM output (newest of .osm / .osm.bz2)
    candidates = [
        OSM_DIR / f"{code}_{date}{area_slug}.osm",
        OSM_DIR / f"{code}_{date}{area_slug}.osm.bz2",
    ]
    existing = [c for c in candidates if c.exists()]
    if not existing:
        print(f"  [skip   ] {code}: convert output not found, run dbsn-convert first", file=sys.stderr)
        return
    dbsn_osm = max(existing, key=lambda c: c.stat().st_mtime)

    # Check if outputs already exist (and are newer than the PBF they were built from)
    outputs = [_out(code, date, s, out_slug) for s in ("_new.osm", "_osm_only.osm",
                                                        "_conflated.osm", "_ambiguous.osm",
                                                        "_changes.osc")]
    stale_reason = _staleness_reason(code, area, outputs)
    if not overwrite_conflate and all(o.exists() for o in outputs) and not stale_reason:
        size = sum(o.stat().st_size for o in outputs) // 1024
        print(f"  [skip   ] {code}: conflation outputs exist ({size} KB, use --overwrite conflate)")
        return
    if stale_reason:
        print(f"  [conflate] {code}: re-running ({stale_reason})")

    out_dir.mkdir(parents=True, exist_ok=True)

    clip = load_combined_clip(p, area, osm_area)

    print(f"  [parse  ] {code}: reading DBSN features from {dbsn_osm.name}")
    dbsn_features = _parse_dbsn(dbsn_osm, clip=clip)
    print(f"  [parse  ] {code}: {len(dbsn_features)} DBSN features")

    pbf_slug = _pbf_normalize(area) if area else ""
    pbf = find_pbf(code, pbf_slug)
    if pbf is None:
        print(f"  [skip   ] {code}: PBF not found, run dbsn-conflate --download first",
              file=sys.stderr)
        return

    if osm_area and clip is not None and not clip.is_empty:
        pbf = _clip_pbf(pbf, _out(code, date, ".clip.osm.pbf", out_slug), clip)

    print(f"  [parse  ] {code}: reading OSM features from {pbf.name}")
    (osm_raw, node_way_count, tagged_nodes, way_nodes,
     way_tags, node_coords, node_versions, part_features_raw) = _parse_osm(
        pbf, clip=clip, relevant_kv=_relevant_kv(specificity)
    )
    print(f"  [parse  ] {code}: {len(osm_raw)} OSM area features, {len(part_features_raw)} building:part features")

    # Reverse index for adjacency checks: node_id → [way_ids]
    node_to_ways: dict[int, list[int]] = {}
    for wid, refs in way_nodes.items():
        for ref in set(refs):  # a closed ring lists its first node twice
            node_to_ways.setdefault(ref, []).append(wid)

    # Load existing resolutions
    resolutions_path = _out(code, date, "_resolutions.json", out_slug)
    resolutions: dict = {}
    if resolutions_path.exists():
        resolutions = json.loads(resolutions_path.read_text(encoding="utf-8"))

    # Apply already-resolved decisions: skip those features from matching
    resolved_osm_ids = set(resolutions)
    resolved_dbsn_ids: set[str] = set()
    skipped_dbsn_ids: set[str] = set()
    new_resolutions: dict[str, dict] = {}  # dbsn_id → tag/geometry overrides for new features
    for key, res in resolutions.items():
        decision = res.get("decision")
        if key.startswith("dbsn:"):
            dbsn_id_key = key.removeprefix("dbsn:")
            if decision == "skip":
                skipped_dbsn_ids.add(dbsn_id_key)
            new_resolutions[dbsn_id_key] = res
        cid = res.get("dbsn_classid") or res.get("dbsn_id")
        if cid:
            resolved_dbsn_ids.add(cid)

    dbsn_input = [(fid, geom) for fid, tags, geom in dbsn_features
                  if fid not in resolved_dbsn_ids and fid not in skipped_dbsn_ids]
    osm_by_id = {fid: (_normalise_osm_tags(tags), geom, version) for fid, tags, geom, version in osm_raw}
    osm_input = [(fid, geom) for fid, (tags, geom, version) in osm_by_id.items()
                 if fid not in resolved_osm_ids]

    dbsn_tags_by_id = {fid: tags for fid, tags, geom in dbsn_features}

    print(f"  [match  ] {code}: matching {len(dbsn_input)} DBSN vs {len(osm_input)} OSM features")
    result = match_features(dbsn_input, osm_input, config)

    if result.detected_offset:
        dx, dy, dm = result.detected_offset
        print(f"  [offset ] {code}: detected {dm:.1f} m offset "
              f"(Δlat={dy*111000:.1f} m, Δlon={dx*111000:.1f} m), re-matched")

    # Fast geometry lookup (avoids O(n) next() per matched feature)
    dbsn_geom_by_id = {fid: geom for fid, _, geom in dbsn_features}
    result.matched = [*result.matched, *forced_matches(resolutions, set(dbsn_geom_by_id), set(osm_by_id))]

    # A matched DBSN feature with contained OSM parts is ambiguity: the group (DBSN, its mate, the parts) goes to
    # `_ambiguous` and nothing of it reaches the .osc until the user decides
    containment_threshold = config.get("containment_threshold", 0.8)
    result.matched, has_part_groups = resolve_has_part(
        result.matched,
        [*((oid, osm_by_id[oid][1]) for oid in result.osm_only),
         *((fid, g) for fid, _, g, _ in part_features_raw if fid not in resolved_osm_ids)],
        dbsn_geom_by_id,
        containment_threshold,
    )
    part_of = {oid: did for did, (_, ids) in has_part_groups.items() for oid in ids}

    # Detect N:1 merges: DBSN features in dbsn_only that are adjacent to a matched
    # DBSN feature whose OSM counterpart has a multi-unit building tag.
    # Those DBSN features are merged (unary_union) into the matched geometry instead
    # of being emitted as new creates.
    _MULTI_UNIT = frozenset(["semidetached", "semidetached_house", "terrace", "row"])
    _TOUCH_DEG = 2.0 / 111_000  # ~2 m tolerance for "adjacent" (DBSN may have small gaps)
    # Index only matched DBSN features that pair with a multi-unit OSM tag
    multi_unit_pairs = [
        (did, oid) for did, oid in result.matched
        if osm_by_id[oid][0].get("building", "") in _MULTI_UNIT
    ]
    merge_extras: dict[str, list[str]] = {}  # osm_id → [extra dbsn_ids absorbed into it]
    remaining_dbsn_only: list[str] = []
    if multi_unit_pairs:
        mu_geoms = [dbsn_geom_by_id[did].buffer(_TOUCH_DEG) for did, _ in multi_unit_pairs]
        mu_tree = STRtree(mu_geoms)
        for dbsn_id in result.dbsn_only:
            dg = dbsn_geom_by_id[dbsn_id]
            hits = mu_tree.query(dg)
            if hits.size:
                # Pick the closest multi-unit matched feature
                best = min(hits, key=lambda i: dg.distance(dbsn_geom_by_id[multi_unit_pairs[i][0]]))
                matched_osm_id = multi_unit_pairs[best][1]
                merge_extras.setdefault(matched_osm_id, []).append(dbsn_id)
            else:
                remaining_dbsn_only.append(dbsn_id)
    else:
        remaining_dbsn_only = list(result.dbsn_only)
    result.dbsn_only = remaining_dbsn_only
    if merge_extras:
        print(f"  [merge  ] {code}: {sum(len(v) for v in merge_extras.values())} "
              f"DBSN units merged into {len(merge_extras)} multi-unit OSM features")

    # Buckets for output writing
    new_features: list[tuple[dict, Any]] = []       # (tags, geom) for _new.osm; also OSC <create>
    osm_only: list[tuple[dict, Any]] = []           # (tags, geom) for _osm_only.osm
    conflated: list[tuple[dict, Any]] = []          # (tags, geom) for _conflated.osm
    ambiguous: list[tuple[dict, Any]] = []          # (tags, geom) for _ambiguous.osm
    osc_replace_creates: list[tuple[dict, Any]] = []  # resolved-replace creates (not in _new.osm)
    osc_way_tag_modifies: list[tuple[str, int, dict]] = []
    osc_way_deletes: list[tuple[str, int]] = []
    osc_node_creates: list[tuple[int, float, float]] = []   # (id, lon, lat)
    osc_node_modifies: list[tuple[int, int, float, float, dict]] = []  # (node_id, ver, lon, lat, tags)
    osc_node_deletes: list[tuple[int, int]] = []             # (node_id, ver)
    osc_geom_modifies: list[tuple[str, int, list[int], dict]] = []  # (osm_id, ver, nd_refs, tags)
    geometry_sources: list[str] = []  # DBSN `source` of every way whose geometry is modified in place
    geom_targets: dict[str, Any] = {}  # osm_id → the geometry the geometry modify puts in place
    extra_geom_osm: dict[int, str] = {}  # id(review geometry) → osm_id, where the review holds no osm:id
    legacy_dbsn_osm: dict[str, str] = {}  # DBSN id → the legacy OSM way it replaced
    next_node_id = [-1]  # shared counter; geometry updates decrement first
    new_node_at: dict[tuple[float, float], int] = {}  # (lon, lat) → new node there, reused by every way
    node_place: dict[int, tuple[float, float]] = {}  # existing node → where this changeset moves it, once
    n_identical = 0  # zero-delta matches dropped from review

    def _shared_node_info(osm_id: str) -> tuple[int, str]:
        """Return (count, comma-separated ids) of shared nodes for an OSM way."""
        try:
            wid = int(osm_id[1:])
            refs = [r for r in way_nodes.get(wid, []) if node_way_count.get(r, 0) > 1]
            return len(refs), ",".join(str(r) for r in refs)
        except (ValueError, TypeError):
            return 0, ""

    # 1:1 matches
    for dbsn_id, osm_id in result.matched:
        dbsn_tags = dbsn_tags_by_id[dbsn_id]
        osm_tags, osm_geom, osm_version = osm_by_id[osm_id]

        # If extra DBSN units were absorbed, merge their geometries
        extra_ids = merge_extras.get(osm_id, [])
        if extra_ids:
            dbsn_geom = unary_union([dbsn_geom_by_id[dbsn_id]] + [dbsn_geom_by_id[e] for e in extra_ids])
            merge_note = f",merged={'|'.join(extra_ids)}"
        else:
            dbsn_geom = dbsn_geom_by_id[dbsn_id]
            merge_note = ""

        merged, conflicts = merge_tags(dbsn_tags, osm_tags, specificity)
        merged = _normalise_osm_tags(merged)

        # JOSM edits of the pair (`dbsn:<id>` resolution) are the end state; a tag the user set is no conflict
        edit = new_resolutions.get(dbsn_id, {})
        merged, dbsn_geom = apply_new_resolution(merged, dbsn_geom, edit)
        conflicts = {k: v for k, v in conflicts.items() if k not in {t.lstrip("-") for t in edit.get("tags", {})}}

        # Zero-delta match: DBSN adds nothing (tags identical, near-identical geometry).
        # Dropped from review; --review-identical keeps them in _conflated.osm.
        if not review_identical and not edit and not conflicts and not merge_note \
                and is_zero_delta(result.matched_ious.get((dbsn_id, osm_id), 0.0), merged, osm_tags,
                                  identical_iou=config.get("identical_iou", 0.95)):
            n_identical += 1
            continue

        review_tags = {**merged, "ref:dbsn": dbsn_id, "note:conflate": f"osm={osm_id}{merge_note}"}

        if conflicts:
            for key, (ov, dv) in conflicts.items():
                review_tags[f"note:conflate:{key}"] = f"{ov}→{dv}"
            conflated.append((review_tags, dbsn_geom))
            # merged keeps the OSM value of a conflicted key; a way modify replaces ALL tags, so none may be left out
            kept_tags = _with_osm_source(merged, osm_tags)
            if kept_tags != osm_tags:
                osc_way_tag_modifies.append((osm_id, osm_version, kept_tags))
        else:
            safe = _way_nodes_safe(osm_id, way_nodes, node_way_count, tagged_nodes, node_to_ways, way_tags)
            if safe:
                geom_result = _update_geometry_osc(
                    osm_id, osm_version, dbsn_geom, osm_geom, merged,
                    way_nodes, node_coords, node_versions,
                    node_way_count, tagged_nodes, node_to_ways, way_tags,
                    next_node_id, new_node_at=new_node_at, node_place=node_place,
                )
                if geom_result:
                    nc, nm, nd, wm = geom_result
                    osc_node_creates.extend(nc)
                    osc_node_modifies.extend(nm)
                    osc_node_deletes.extend(nd)
                    osc_geom_modifies.append(wm)
                    geometry_sources.append(dbsn_tags.get("source", ""))
                    geom_targets[osm_id] = dbsn_geom
                else:
                    osc_way_tag_modifies.append((osm_id, osm_version, _with_osm_source(merged, osm_tags)))
                conflated.append(({**review_tags, "note:conflate:geometry": "updated"}, dbsn_geom))
            else:
                osc_way_tag_modifies.append((osm_id, osm_version, _with_osm_source(merged, osm_tags)))
                shared_n, shared_ids = _shared_node_info(osm_id)
                geom_note = f"shared_nodes:{shared_n}"
                ambiguous.append(({**review_tags, "note:conflate:geometry": geom_note,
                                   "note:conflate:shared_node_ids": shared_ids}, dbsn_geom))
                ambiguous.append(({**osm_tags, "osm:id": osm_id,
                                   "note:conflate": f"dbsn={dbsn_id},{geom_note}",
                                   "note:conflate:shared_node_ids": shared_ids}, osm_geom))

    # Unmatched DBSN → new (ref:dbsn enables skip resolution via triage)
    for dbsn_id in result.dbsn_only:
        dbsn_tags = _normalise_osm_tags(dbsn_tags_by_id[dbsn_id])
        tagged = {**dbsn_tags, "ref:dbsn": dbsn_id}
        tagged, geom = apply_new_resolution(tagged, dbsn_geom_by_id[dbsn_id],
                                            new_resolutions.get(dbsn_id, {}))
        new_features.append((tagged, geom))

    # Near-miss → ambiguous
    for dbsn_id, osm_id in result.near_miss:
        dbsn_tags = dbsn_tags_by_id[dbsn_id]
        osm_tags, osm_geom, _ = osm_by_id[osm_id]
        ambiguous.append(({**dbsn_tags, "ref:dbsn": dbsn_id,
                           "note:conflate": f"near_miss,osm={osm_id}"}, dbsn_geom_by_id[dbsn_id]))
        ambiguous.append(({**osm_tags, "osm:id": osm_id,
                           "note:conflate": f"near_miss,dbsn={dbsn_id}"}, osm_geom))

    # Shape-signature matches (same shape, no overlap) → ambiguous, suggest replace
    for dbsn_id, osm_id in result.shape_matched:
        dbsn_tags = dbsn_tags_by_id[dbsn_id]
        osm_tags, osm_geom, _ = osm_by_id[osm_id]
        ambiguous.append(({**dbsn_tags, "ref:dbsn": dbsn_id,
                           "note:conflate": f"shape_match,osm={osm_id},suggest=replace"},
                          dbsn_geom_by_id[dbsn_id]))
        ambiguous.append(({**osm_tags, "osm:id": osm_id,
                           "note:conflate": f"shape_match,dbsn={dbsn_id},suggest=replace"}, osm_geom))
    if result.shape_matched:
        print(f"  [shape  ] {code}: {len(result.shape_matched)} shape-signature pairs → ambiguous")

    # Unmatched OSM → osm_only (an OSM feature inside a matched DBSN is part of a has_part group)
    n_contained = 0
    for osm_id in result.osm_only:
        osm_tags, osm_geom, _ = osm_by_id[osm_id]
        if contained_by := part_of.get(osm_id):
            ambiguous.append(({**osm_tags, "osm:id": osm_id,
                               "note:conflate": f"contained_by,dbsn={contained_by}"}, osm_geom))
            n_contained += 1
        elif osm_tags.get("parking") != "surface":
            osm_only.append(({**osm_tags, "osm:id": osm_id}, osm_geom))
    if n_contained:
        print(f"  [conflate] {code}: {n_contained} OSM features contained in matched DBSN → ambiguous")

    # building:part containment check against ALL DBSN (matched + new + near-miss)
    _all_dbsn_ids = list(dbsn_geom_by_id.keys())
    _all_dbsn_geoms = [dbsn_geom_by_id[did] for did in _all_dbsn_ids]
    if part_features_raw:
        _all_dbsn_tree = STRtree(_all_dbsn_geoms)
        n_parts_contained = 0
        for fid, tags, geom, _ver in part_features_raw:
            if fid in resolved_osm_ids:
                continue
            contained_by = part_of.get(fid)
            if contained_by:
                ambiguous.append(({**tags, "osm:id": fid, "note:conflate": f"contained_by,dbsn={contained_by}"}, geom))
                n_parts_contained += 1
                continue
            if geom.area > 0:
                for hi in _all_dbsn_tree.query(geom):
                    inter = geom.intersection(_all_dbsn_geoms[hi]).area
                    if inter / geom.area >= containment_threshold:
                        contained_by = _all_dbsn_ids[hi]
                        break
            if contained_by:
                dbsn_tags = dbsn_tags_by_id[contained_by]
                ambiguous.append(({**dbsn_tags, "ref:dbsn": contained_by,
                                   "note:conflate": f"has_part,osm={fid}"}, dbsn_geom_by_id[contained_by]))
                ambiguous.append(({**tags, "osm:id": fid,
                                   "note:conflate": f"contained_by,dbsn={contained_by}"}, geom))
                n_parts_contained += 1
            else:
                osm_only.append(({**tags, "osm:id": fid}, geom))
        if n_parts_contained:
            print(f"  [conflate] {code}: {n_parts_contained} building:part features inside DBSN → ambiguous")

    # has_part groups: the DBSN feature and its former mate, beside the contained parts emitted above
    for dbsn_id, (mate, part_ids) in has_part_groups.items():
        mate_tags, mate_geom, _ = osm_by_id[mate]
        ambiguous.append(({**dbsn_tags_by_id[dbsn_id], "ref:dbsn": dbsn_id,
                           "note:conflate": f"has_part,osm={','.join([mate, *part_ids])}"}, dbsn_geom_by_id[dbsn_id]))
        ambiguous.append(({**mate_tags, "osm:id": mate, "note:conflate": f"ambiguous,dbsn={dbsn_id}"}, mate_geom))
    if has_part_groups:
        print(f"  [conflate] {code}: {len(has_part_groups)} matched DBSN features with contained OSM parts → ambiguous")

    # Legacy-import detection (changeset-source regex per region/province/area)
    _legacy = compile_patterns(layered_patterns(config, code, p.get("region", ""), area_slug))
    if _legacy and osm_only:
        cs_meta = fetch_changeset_meta(
            [tags["osm:id"] for tags, _ in osm_only if "osm:id" in tags],
            _out(code, date, "_changesets.json", out_slug),
        )
        legacy_tree = STRtree(_all_dbsn_geoms) if _all_dbsn_ids else None
        n_legacy_replace = n_legacy_delete = 0
        keep_osm_only: list[tuple[dict, Any]] = []
        for item in osm_only:
            osm_id = item[0].get("osm:id")
            if not osm_id or not is_legacy_import(cs_meta.get(osm_id), _legacy):
                keep_osm_only.append(item)
                continue
            osm_tags, osm_geom = item
            overlapping = None
            if legacy_tree is not None and osm_geom.area > 0:
                for hi in legacy_tree.query(osm_geom):
                    if osm_geom.intersection(_all_dbsn_geoms[hi]).area > 0:
                        overlapping = _all_dbsn_ids[hi]
                        break
            if overlapping is not None:
                # Refined DBSN supersedes raw import: in-place modify (keep way id), unsafe nodes detached;
                # delete+create only for a relation or a way without node refs
                _, _, version = osm_by_id[osm_id]
                final_tags = _normalise_osm_tags(dbsn_tags_by_id[overlapping])
                dbsn_geom_l = dbsn_geom_by_id[overlapping]
                geom_result = None
                if osm_id.startswith("w"):
                    geom_result = _update_geometry_osc(
                        osm_id, version, dbsn_geom_l, osm_geom, final_tags,
                        way_nodes, node_coords, node_versions,
                        node_way_count, tagged_nodes, node_to_ways, way_tags,
                        next_node_id, new_node_at=new_node_at, node_place=node_place,
                    )
                if geom_result:
                    nc, nm, nd, wm = geom_result
                    osc_node_creates.extend(nc)
                    osc_node_modifies.extend(nm)
                    osc_node_deletes.extend(nd)
                    osc_geom_modifies.append(wm)
                    geometry_sources.append(final_tags.get("source", ""))
                    geom_targets[osm_id] = dbsn_geom_l
                    legacy_dbsn_osm[overlapping] = osm_id
                else:
                    osc_way_deletes.append((osm_id, version))
                    osc_replace_creates.append((final_tags, dbsn_geom_l))
                conflated.append(({**final_tags, "ref:dbsn": overlapping,
                                   "note:conflate": f"legacy_import,osm={osm_id}"},
                                  dbsn_geom_l))
                n_legacy_replace += 1
            else:
                # No DBSN there: suggest delete — in .osc AND ambiguous for review
                _, _, version = osm_by_id[osm_id]
                osc_way_deletes.append((osm_id, version))
                cs = cs_meta[osm_id].get("changeset", "")
                ambiguous.append(({**osm_tags, "osm:id": osm_id,
                                   "note:conflate": f"legacy_import,cs={cs},suggest=delete"},
                                  osm_geom))
                n_legacy_delete += 1
        if n_legacy_replace or n_legacy_delete:
            print(f"  [legacy ] {code}: {n_legacy_replace} auto-replace, "
                  f"{n_legacy_delete} suggested delete (changeset-source match)")
        osm_only = keep_osm_only

    # Ambiguous N:M
    for dbsn_ids, osm_ids in result.ambiguous:
        for dbsn_id in dbsn_ids:
            dbsn_tags = dbsn_tags_by_id[dbsn_id]
            ambiguous.append(({**dbsn_tags, "ref:dbsn": dbsn_id,
                               "note:conflate": f"ambiguous,osm={','.join(osm_ids)}"},
                              dbsn_geom_by_id[dbsn_id]))
        for osm_id in osm_ids:
            osm_tags, osm_geom, _ = osm_by_id[osm_id]
            ambiguous.append(({**osm_tags, "osm:id": osm_id,
                               "note:conflate": f"ambiguous,dbsn={','.join(dbsn_ids)}"}, osm_geom))

    # Apply resolved decisions
    for osm_id, res in resolutions.items():
        if osm_id.startswith("dbsn:"):
            continue
        decision = res.get("decision")
        tag_overrides: dict = res.get("tags", {})
        if decision == "replace" and osm_id in osm_by_id:
            _, _, version = osm_by_id[osm_id]
            osc_way_deletes.append((osm_id, version))
            dbsn_cid = res.get("dbsn_classid") or res.get("dbsn_id")
            if dbsn_cid and dbsn_cid in dbsn_geom_by_id:
                final_tags = _normalise_osm_tags(_apply_overrides(dbsn_tags_by_id[dbsn_cid], tag_overrides))
                osc_replace_creates.append((final_tags, dbsn_geom_by_id[dbsn_cid]))
                conflated.append((final_tags, dbsn_geom_by_id[dbsn_cid]))
        elif decision == "keep_osm" and osm_id in osm_by_id:
            osm_tags, osm_geom, version = osm_by_id[osm_id]
            final_tags = _normalise_osm_tags(_apply_overrides(osm_tags, tag_overrides))
            # the shape the user drew over the way in `_osm_only_edited.osm`, applied in place
            edit_geom = from_wkt(res["geometry"]) if res.get("geometry") else None
            geom_result = edit_geom is not None and osm_geometry_edit_osc(
                osm_id, version, final_tags, edit_geom, osm_geom,
                way_nodes, node_coords, node_versions, node_way_count, tagged_nodes, node_to_ways, way_tags,
                next_node_id, node_decisions(res), new_node_at, node_place,
            )
            if geom_result:
                nc, nm, nd, wm = geom_result
                osc_node_creates.extend(nc)
                osc_node_modifies.extend(nm)
                osc_node_deletes.extend(nd)
                osc_geom_modifies.append(wm)
                geom_targets[osm_id] = edit_geom
                osm_only.append(({**final_tags, "osm:id": osm_id}, edit_geom))
            else:
                if tag_overrides:  # OSM geometry kept: source untouched
                    osc_way_tag_modifies.append((osm_id, version, final_tags))
                osm_only.append(({**final_tags, "osm:id": osm_id}, osm_geom))
        elif decision == "delete" and osm_id in osm_by_id:
            _, _, version = osm_by_id[osm_id]
            osc_way_deletes.append((osm_id, version))
        elif decision == "tag_update" and osm_id in osm_by_id:
            osm_tags, osm_geom, version = osm_by_id[osm_id]
            final_tags = _normalise_osm_tags(_apply_overrides(osm_tags, tag_overrides))
            dbsn_cid = res.get("dbsn_classid")
            # a shape the user drew over an OSM-only way (JOSM edit): moved in place when its nodes allow
            decisions = node_decisions(res)
            edit_geom = None
            if not dbsn_cid and res.get("geometry"):
                edit_geom = from_wkt(res["geometry"])
            elif not dbsn_cid and decisions:
                edit_geom = osm_geom  # a node decision without a shape edit: the way keeps its own shape
            geom_result = edit_geom is not None and osm_geometry_edit_osc(
                osm_id, version, final_tags, edit_geom, osm_geom,
                way_nodes, node_coords, node_versions, node_way_count, tagged_nodes, node_to_ways, way_tags,
                next_node_id, decisions, new_node_at, node_place,
            )
            if geom_result:
                nc, nm, nd, wm = geom_result
                osc_node_creates.extend(nc)
                osc_node_modifies.extend(nm)
                osc_node_deletes.extend(nd)
                osc_geom_modifies.append(wm)
                geom_targets[osm_id] = edit_geom
                edited = (final_tags, edit_geom)
                if dbsn_cid:  # an edit of an OSM-only way belongs to its own review file
                    extra_geom_osm[id(edit_geom)] = osm_id
                    conflated.append(edited)
                else:
                    osm_only.append(({**final_tags, "osm:id": osm_id}, edit_geom))
                for nid, decision in decisions.items():
                    others = [f"w{w}" for w in node_to_ways.get(nid, []) if f"w{w}" != osm_id]
                    if decision.action == "carry" and others:
                        print(f"  [carry  ] n{nid} of {osm_id} is moved with {', '.join(others)}")
                continue
            osc_way_tag_modifies.append((osm_id, version, final_tags))
            if edit_geom is not None:
                # a relation (or a way without node refs): the tag edit goes out, the drawn shape stays in review
                ambiguous.append(({**final_tags, "osm:id": osm_id, "note:conflate": "geometry_unsafe"}, edit_geom))
            elif dbsn_cid and dbsn_cid in dbsn_geom_by_id:
                # Geometry decision still open — re-expose both in ambiguous.osm for re-triage
                ambiguous.append(({**final_tags, "osm:id": osm_id,
                                   "note:conflate": f"tag_update,dbsn={dbsn_cid}"}, osm_geom))
                ambiguous.append(({**dbsn_tags_by_id[dbsn_cid], "ref:dbsn": dbsn_cid,
                                   "note:conflate": f"osm={osm_id}"}, dbsn_geom_by_id[dbsn_cid]))
            else:
                conflated.append((final_tags, osm_geom))

    # Blocks: cluster all outcome buckets into spatial blocks
    blocks = compute_blocks(
        {"new": [g for _, g in new_features],
         "osm_only": [g for _, g in osm_only],
         "matched": [dbsn_geom_by_id[did] for did, _ in result.matched],
         "ambiguous": [g for _, g in ambiguous]},
        config,
    )
    if blocks:
        n_greenfield = sum(b.is_greenfield for b in blocks)
        print(f"  [blocks ] {code}: {len(blocks)} blocks ({n_greenfield} greenfield)")
        # Tag greenfield-block new features for bulk import
        if n_greenfield:
            gf_geoms: list[Any] = [b.geometry for b in blocks if b.is_greenfield]
            gf_tree = STRtree(gf_geoms)
            for item in new_features:
                geom = item[1]
                if any(gf_geoms[i].contains(geom) for i in gf_tree.query(geom)):
                    item[0]["note:conflate:block"] = "greenfield"

    # Write outputs
    def _items(bucket):
        for tags, geom in bucket:
            yield shapely_mapping(geom), tags

    for suffix in ("_new.osm", "_osm_only.osm", "_conflated.osm", "_ambiguous.osm", "_changes.osc",
                   "_changeset.txt", "_blocks.geojson"):
        _out(code, date, suffix, out_slug).unlink(missing_ok=True)

    if blocks:
        _blocks_geojson(blocks, _out(code, date, "_blocks.geojson", out_slug))

    def _write_review(bucket, suffix: str, show_unsafe_nodes: bool = False) -> int:
        identity = unsafe_identity_nodes(
            [tags.get("osm:id", "") for tags, _ in bucket], way_nodes, node_coords, tagged_nodes, node_to_ways,
            way_tags,
        ) if show_unsafe_nodes else ()
        items = (
            (geom, {**tags, "note:conflate:decision": "undecided"} if is_decidable(tags, suffix) else tags)
            for geom, tags in _items(bucket)
        )
        return write_osm_items(items, _out(code, date, suffix, out_slug), upload="never", identity_nodes=identity)

    osc_all_creates = [*new_features, *osc_replace_creates]
    # A node the changeset moves to where a new building's corner is: the new way uses it, so touching
    # buildings are joined. Only when nothing but buildings use it, and only when it is moved here:
    # an untouched node is not part of this changeset.
    for node_id, _version, lon, lat, _tags in osc_node_modifies:
        if node_id not in tagged_nodes and all("building" in way_tags[way] for way in node_to_ways[node_id]):
            new_node_at.setdefault((round(lon, 7), round(lat, 7)), node_id)
    changed_way_ids = {int(osm_id[1:]) for item in (*osc_way_tag_modifies, *osc_geom_modifies, *osc_way_deletes)
                       if (osm_id := item[0]).startswith("w")}
    osm_rings = [(int(fid[1:]), version, way_nodes[int(fid[1:])], tags)
                 for fid, (tags, _geom, version) in osm_by_id.items()
                 if fid.startswith("w") and int(fid[1:]) in way_nodes
                 and int(fid[1:]) not in changed_way_ids
                 and len(way_nodes[int(fid[1:])]) >= 4]
    n_merged, overlaps, osc_geoms = _osc_write(
        _out(code, date, "_changes.osc", out_slug),
        osc_all_creates, osc_way_tag_modifies, osc_way_deletes,
        osc_node_creates, osc_node_modifies, osc_node_deletes,
        osc_geom_modifies, next_node_id, way_nodes, new_node_at, node_coords, node_way_count, tagged_nodes,
        node_versions=node_versions, osm_rings=osm_rings,
    )

    # The review layers are what JOSM opens: give them the geometry the changeset carries, so the
    # overlapping-building join is visible there too.
    create_final = osc_geoms["create"]
    create_index = {id(geom): i for i, (_tags, geom) in enumerate(osc_all_creates)}
    osm_geom_ids = {id(geom): fid for fid, (_tags, geom, _version) in osm_by_id.items()}
    dbsn_osm = {did: oid for did, oid in result.matched}
    dbsn_osm.update(legacy_dbsn_osm)
    tag_targets = {oid: osm_by_id[oid][1] for oid, _v, _t in osc_way_tag_modifies if oid in osm_by_id}
    osm_targets = {f"w{wid}": osm_by_id[f"w{wid}"][1] for wid, _v, _refs, _tags in osm_rings}

    def _same_geom(a, b) -> bool:
        return a is b or (a is not None and b is not None and a.equals(b))

    def _review_geom(tags, geom):
        index = create_index.get(id(geom))
        if index in create_final:
            return _with_exterior(geom, create_final[index])
        osm_id = tags.get("osm:id") or extra_geom_osm.get(id(geom)) or osm_geom_ids.get(id(geom))
        if osm_id is None:
            osm_id = dbsn_osm.get(tags.get("ref:dbsn"))
            if osm_id not in osc_geoms["geom"]:
                osm_id = None
        if osm_id is None:
            return geom
        for kind, targets in (("geom", geom_targets), ("tag", tag_targets), ("osm", osm_targets)):
            if osm_id in osc_geoms[kind] and _same_geom(geom, targets.get(osm_id)):
                return _with_exterior(geom, osc_geoms[kind][osm_id])
        return geom

    n_new = _write_review([(tags, _review_geom(tags, geom)) for tags, geom in new_features], "_new.osm")
    n_osm_only = _write_review([(tags, _review_geom(tags, geom)) for tags, geom in osm_only],
                               "_osm_only.osm", show_unsafe_nodes=True)
    n_conflated = _write_review([(tags, _review_geom(tags, geom)) for tags, geom in conflated], "_conflated.osm")
    n_ambiguous = _write_review([(tags, _review_geom(tags, geom)) for tags, geom in ambiguous],
                                "_ambiguous.osm", show_unsafe_nodes=True)
    if n_merged:
        print(f"  [nodes  ] {code}: merged {n_merged} node(s) that were 5 cm or less from the next one in their way")
    overlaps_path = _out(code, date, "_overlaps.geojson", out_slug)
    if overlaps:
        _write_overlaps(overlaps_path, overlaps)
        print(f"  [overlap] {code}: {len(overlaps)} pair(s) still overlap, "
              f"{sum(o['joined'] for o in overlaps)} vertex(s) joined")
    elif overlaps_path.exists():
        overlaps_path.unlink()
    changeset_txt = changeset_text(
        len(osc_all_creates), len(osc_way_tag_modifies) + len(osc_geom_modifies), len(osc_way_deletes),
        [*(tags.get("source", "") for tags, _ in osc_all_creates), *geometry_sources],
        resolutions, p.get("region", ""),
    )
    _out(code, date, "_changeset.txt", out_slug).write_text(changeset_txt, encoding="utf-8")

    n_geom = len(osc_geom_modifies)
    print(
        f"  [done   ] {code}: new={n_new} osm_only={n_osm_only} "
        f"conflated={n_conflated} ambiguous={n_ambiguous} "
        f"osc=({len(osc_all_creates)} create, {len(osc_way_tag_modifies)} tag-modify, "
        f"{n_geom} geom-modify, {len(osc_way_deletes)} delete)"
        + (f" identical_dropped={n_identical}" if n_identical else "")
    )


# ---------------------------------------------------------------------------
# DAG task
# ---------------------------------------------------------------------------

class ConflateTask(Task):
    step = "conflate"

    def __init__(
        self,
        prov: Province,
        sources_by_code: dict[str, Province],
        overwrite_steps: frozenset[str] = frozenset(),
        area: str | None = None,
        fmt: str = "osm",
        compress: bool = False,
        extend: bool = True,
        review_identical: bool = False,
        osm_area: str | None = None,
        apply_edits: bool = True,
        layer_names: list[str] | None = None,
    ) -> None:
        self._apply_edits = apply_edits
        self._prov = prov
        self._sources = sources_by_code
        self._overwrite_steps = overwrite_steps
        self._area = area
        self._fmt = fmt
        self._compress = compress
        self._extend = extend
        self._review_identical = review_identical
        self._osm_area = osm_area
        self._layer_names = resolve_layer_names(prov, area, layer_names)

    @property
    def name(self) -> str:
        return f"conflate:{self._prov['code']}"

    def _out_slug(self) -> str:
        return _slugs(self._area, self._osm_area, layer_slug(self._layer_names))[1]

    def _review_files(self) -> list[Path]:
        code, date = self._prov["code"], self._prov["date"]
        suffixes = ("_new.osm", "_osm_only.osm", "_conflated.osm", "_ambiguous.osm")
        return [_out(code, date, s, self._out_slug()) for s in suffixes]

    def _pending_edits(self) -> list[Path]:
        review = [f for f in self._review_files() if f.exists()]
        return pending_edits(review) if self._apply_edits else []

    def skip_if(self) -> bool:
        code, date = self._prov["code"], self._prov["date"]
        outputs = [*self._review_files(), _out(code, date, "_changes.osc", self._out_slug())]
        # existence plus freshness vs the PBF — a re-downloaded/newer PBF
        # (server date roll, --overwrite pbf) invalidates existing outputs;
        # JOSM-saved edits must be absorbed, and an unsaved `_edited` copy of an older run refreshed: both need a run
        return (all(o.exists() for o in outputs) and not _staleness_reason(code, self._area, outputs)
                and not self._pending_edits() and not unedited_copies(self._review_files()))

    def dependencies(self) -> list[Task]:
        return [
            ConvertTask(self._prov, self._sources, self._overwrite_steps,
                        self._fmt, self._compress, self._extend, layer_names=self._layer_names, area=self._area),
            DownloadPbfTask(self._prov, area=self._area),
        ]

    def run(self) -> None:
        p = self._prov
        config = _load_config(p["code"], p.get("region", ""))
        specificity = _load_specificity()
        pending = self._pending_edits()
        if "conflate" in self._overwrite_steps:
            # an explicit overwrite starts from scratch: saved edits are discarded, not absorbed
            if pending:
                print(f"  [edits  ] {p['code']}: --overwrite discards saved edits in "
                      f"{', '.join(edited_sibling(f).name for f in pending)}")
            dropped = drop_edited_copies([f for f in self._review_files() if f.exists()])
            print(f"  [edits  ] {p['code']}: dropped {len(dropped)} edited copies")
            pending = []
        if pending:
            n = absorb_edits(pending, _out(p["code"], p["date"], "_resolutions.json", self._out_slug()))
            print(f"  [edits  ] {p['code']}: absorbed {n} resolutions from "
                  f"{', '.join(edited_sibling(f).name for f in pending)}")
        # an `_edited` copy nobody saved holds no edits: refresh it, or JOSM keeps showing the previous run
        stale = unsaved_copies([f for f in self._review_files() if f.exists()])
        _run(p, "conflate" in self._overwrite_steps or bool(pending), self._area, config, specificity,
             review_identical=self._review_identical, osm_area=self._osm_area, layer_names=self._layer_names)
        for f in (*pending, *stale):  # absorbed edits live in the resolutions now: hand back a fresh copy
            if f.exists():
                shutil.copy2(f, edited_sibling(f))


# ---------------------------------------------------------------------------
# Standalone entry point
# ---------------------------------------------------------------------------

def _extra_args(parser) -> None:
    add_area_arg(parser)
    add_osm_area_arg(parser)
    add_layers_arg(parser, [ld.name for ld in get_layers()])
    add_max_weight_arg(parser)
    parser.add_argument(
        "--download",
        action="store_true",
        help="Download osmit-estratti PBF before conflating (equivalent to --overwrite pbf)",
    )
    parser.add_argument(
        "--review-identical", dest="review_identical", action="store_true",
        help="Keep zero-delta matches (IoU≥identical_iou, no tag changes) in _conflated.osm",
    )
    parser.add_argument(
        "--apply-edits", action=argparse.BooleanOptionalAction, default=True,
        help="Absorb saved *_new_edited.osm, *_conflated_edited.osm and *_osm_only_edited.osm edits into "
             "the resolutions before regenerating (default on)",
    )
    josm = parser.add_mutually_exclusive_group()
    josm.add_argument(
        "--josm", nargs="?", const=JOSM_DEFAULT_HOST, metavar="HOST:PORT",
        help="After conflation, open review files + PBF in JOSM via remote control; "
             "optional HOST:PORT (default: localhost:8111). Without --josm/--no-josm, "
             "layers open when JOSM answers on the default host. Review files open as "
             "editable *_edited.osm copies",
    )
    josm.add_argument(
        "--no-josm", dest="no_josm", action="store_true",
        help="Never open layers in JOSM, even when it is running",
    )
    parser.add_argument(
        "--josm-osc", nargs="?", const=JOSM_DEFAULT_HOST, metavar="HOST:PORT",
        help="Open only the _changes.osc changeset in JOSM, no review layers or PBF "
             "(for after the review); optional HOST:PORT (default: localhost:8111). "
             "Combine with --josm to open the changeset after the review layers",
    )


def main() -> None:
    args = parse_args(
        "Step 5: conflate DBSN output against OSM",
        resolve_provinces=True,
        setup=_extra_args,
    )
    overwrite_steps = parse_overwrite(args.overwrite)
    if args.download:
        overwrite_steps = overwrite_steps | frozenset({"pbf"})

    sources = read_sources()
    sources_by_code = {p["code"]: p for p in sources}
    try:
        selected_names = parse_layers(args.layers, [ld.name for ld in get_layers()])
    except ValueError as exc:
        sys.exit(f"error: {exc}")

    tasks = [
        ConflateTask(prov, sources_by_code, overwrite_steps, area=args.area,
                     review_identical=args.review_identical, osm_area=args.osm_area,
                     apply_edits=args.apply_edits, layer_names=selected_names)
        for prov in args.provinces
    ]
    results = run_dag(tasks, args.max_weight, overwrite_steps)
    print_conflate_outputs(args.provinces, args.area, args.osm_area, selected_names)

    host = resolve_josm_host(args.josm, args.no_josm, args.josm_osc)
    if host:
        targets = josm_target_provinces(
            args.provinces, results, explicit=bool(args.josm or args.josm_osc))
        _josm_open(targets, args.area, args.osm_area, host, selected_names,
                   include_review=bool(args.josm) or not args.josm_osc,
                   include_osc=bool(args.josm_osc))


def _has_data(path: Path) -> bool:
    """True when the OSM XML file holds at least one node, way or relation."""
    return any(elem.tag in ("node", "way", "relation") for _, elem in ET.iterparse(path, events=("start",)))


def _josm_open(
    provinces: list, area: str | None, osm_area: str | None, host: str, layer_names: list[str] | None = None,
    include_review: bool = True, include_osc: bool = False,
) -> None:
    """Open conflate review files + PBF, and/or the changeset, as JOSM layers via remote control."""
    pbf_slug = _pbf_normalize(area) if area else ""
    for p in provinces:
        code, date = p["code"], p["date"]
        _, out_slug = _slugs(area, osm_area, layer_slug(resolve_layer_names(p, area, layer_names)))
        pbf = find_pbf(code, pbf_slug) if include_review else None
        layers = []  # (name, path, url) in open order
        if pbf is not None:
            # /import cannot read PBF binary — convert to .osm XML (cached next to it)
            xml = pbf.with_suffix("")  # VE_d.osm.pbf -> VE_d.osm
            if not xml.exists() or xml.stat().st_mtime < pbf.stat().st_mtime:
                result = subprocess.run(
                    ["osmium", "cat", str(pbf), "-o", str(xml)],
                    check=False, capture_output=True, text=True,
                )
                if result.returncode != 0:
                    print(f"  [josm   ] {code}: osmium cat failed "
                          f"(exit {result.returncode}): {result.stderr.strip()}", file=sys.stderr)
                    xml = pbf  # attempt PBF import anyway
            if xml.exists():
                # reference layer: not edited, so named /import rather than file-bound /open_file
                layers.append((f"osm-estratti {code}", xml,
                               josm_load_urls([(f"osm-estratti {code}", xml)], host)[0]))
        if include_review:
            for suffix, label in (("_ambiguous.osm", "ambiguous"), ("_new.osm", "new"),
                                  ("_osm_only.osm", "osm-only"), ("_conflated.osm", "conflated")):
                out = _out(code, date, suffix, out_slug)
                if out.exists() and _has_data(out):  # JOSM errors on a layer with no data
                    # edit the sibling copy: Cmd+S saves next to the original, never over it
                    edited = edited_sibling(out)
                    if edited.exists() and edited.stat().st_mtime < out.stat().st_mtime:
                        print(f"  [josm   ] {code}: {edited.name} is older than the regenerated "
                              f"{out.name}; delete it for a fresh copy")
                    edited = ensure_edited_copy(out)
                    layers.append((f"{label} {code}", edited, josm_open_file_url(edited, host)))
        if include_osc:
            # the changeset itself: the one layer that also shows changes to OSM ways
            # which belong to no review bucket (e.g. an untouched way given a vertex)
            osc = _out(code, date, "_changes.osc", out_slug)
            if osc.exists() and _has_data(osc):  # JOSM errors on an empty layer
                layers.append((f"changeset {code}", osc, josm_open_file_url(osc, host)))
        if not layers:
            continue
        try:
            for _, _, url in layers:
                urllib.request.urlopen(url, timeout=5).close()
            print(f"  [josm   ] {code}: opened {len(layers)} layers in JOSM "
                  f"(new layers each run — close stale ones)")
        except (URLError, OSError):
            print(f"  [josm   ] {code}: JOSM remote control not reachable at {host} "
                  f"(enable it in JOSM preferences), open manually:", file=sys.stderr)
            for name, path, _ in layers:
                print(f"           {name}: {path}", file=sys.stderr)


if __name__ == "__main__":
    main()
