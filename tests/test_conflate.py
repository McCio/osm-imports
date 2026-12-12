"""Tests for DBSN conflation logic — matching, tag merge."""

from __future__ import annotations

import io
import json
import math
import os
import socket
import xml.etree.ElementTree as ET
from urllib.parse import quote

import pytest
from shapely import to_wkt
from shapely.geometry import Polygon, box, mapping

from dbsn import conflate
from dbsn.conflate import (
    JOSM_DEFAULT_HOST,
    apply_new_resolution,
    compute_blocks,
    edited_sibling,
    ensure_edited_copy,
    forced_matches,
    is_zero_delta,
    josm_available,
    josm_load_urls,
    josm_open_file_url,
    josm_target_provinces,
    resolve_has_part,
    resolve_josm_host,
)
from dbsn.match import match_features
from dbsn.tag_merge import merge_tags
from utils.dag import Result
from utils.writers import write_osm_items

# ---------------------------------------------------------------------------
# has_part groups (a matched DBSN feature with contained OSM parts is ambiguity)
# ---------------------------------------------------------------------------

def _kept_shared_node_pair(tmp_path, monkeypatch, suffix, osm_tags=None, resolution=None):
    """Run conflation on one DBSN building whose OSM way shares a node with a road and was decided `keep_osm`.

    Returns the (tags, geom) features of the review file `suffix` names.
    """
    square = box(12.0, 45.0, 12.0001, 45.0001)
    way_nodes = {1: [1, 2, 3, 4, 1], 9: [4, 5]}
    node_coords = {1: (12.0, 45.0), 2: (12.0001, 45.0), 3: (12.0001, 45.0001), 4: (12.0, 45.0001),
                   5: (12.0, 45.1)}
    monkeypatch.setattr(conflate, "_parse_osm", lambda *a, **k: (
        [("w1", osm_tags or {"amenity": "parking"}, square, 1)],
        {1: 1, 2: 1, 3: 1, 4: 2, 5: 1}, {}, way_nodes, {1: {"amenity": "parking"}, 9: {"highway": "service"}},
        node_coords, {n: 1 for n in node_coords}, [],
    ))
    monkeypatch.setattr(conflate, "OSM_DIR", tmp_path)
    monkeypatch.setattr(conflate, "find_pbf", lambda *a: tmp_path / "area.osm.pbf")
    monkeypatch.setattr(conflate, "_out", lambda code, date, suffix, *a: tmp_path / suffix)
    write_osm_items([(mapping(square), {"building": "residential", "ref:dbsn": "A"})],
                    tmp_path / "XX_0000-00-00_edifc.osm")  # the name the run looks for: code, date, layer slug
    (tmp_path / "_resolutions.json").write_text(
        json.dumps({"w1": resolution or {"decision": "keep_osm"}}), encoding="utf-8")
    province = {"code": "XX", "date": "0000-00-00", "region": "Veneto"}
    conflate._run(province, True, None, {}, conflate._load_specificity())

    return [(tags, geom) for _, tags, geom in conflate._parse_dbsn(tmp_path / suffix)]


def test_kept_osm_way_of_a_shared_node_pair_lets_the_dbsn_feature_be_new(tmp_path, monkeypatch):
    features = _kept_shared_node_pair(tmp_path, monkeypatch, "_new.osm")

    assert [tags.get("ref:dbsn") for tags, _ in features] == ["A"]


def test_kept_osm_way_of_a_shared_node_pair_leaves_the_way_out_of_ambiguous(tmp_path, monkeypatch):
    assert _kept_shared_node_pair(tmp_path, monkeypatch, "_ambiguous.osm") == []


@pytest.mark.parametrize("resolution", [
    {"decision": "keep_osm"},  # a kept member of `_ambiguous`
    {"decision": "keep_osm", "tags": {"amenity": "parking", "-building": ""}},  # with a tag change to apply
    {"decision": "keep_osm", "dbsn_classid": "A"},  # a `_conflated` pair decided `keep`
])
def test_kept_osm_way_is_reviewed_in_osm_only_with_its_id(tmp_path, monkeypatch, resolution):
    suffix = "_osm_only.osm"
    _kept_shared_node_pair(tmp_path, monkeypatch, suffix, resolution=resolution)
    reviewed = {tags.get("osm:id") for _, tags, _ in conflate._parse_dbsn(tmp_path / suffix)}

    assert reviewed == {"w1"}


@pytest.mark.parametrize("decision", ["keep_osm", "tag_update"])  # a decided way with an edit, and an edit alone
def test_edited_osm_way_stays_in_osm_only_with_its_id(tmp_path, monkeypatch, decision):
    drawn = box(12.00002, 45.0, 12.00012, 45.0001)  # the shape the user drew over the way in `_osm_only_edited.osm`
    resolution = {"decision": decision, "geometry": to_wkt(drawn, rounding_precision=7)}
    _kept_shared_node_pair(tmp_path, monkeypatch, "_osm_only.osm", resolution=resolution)

    reviewed = conflate._parse_dbsn(tmp_path / "_osm_only.osm")
    assert [tags.get("osm:id") for _, tags, _ in reviewed] == ["w1"]
    # the drawn shape, with the vertices the changeset's overlap join adds on its edges
    assert [geom.equals(drawn) for _, _, geom in reviewed] == [True]
    # the review file and the .osc carry the same ring
    osc = ET.parse(tmp_path / "_changes.osc").getroot()
    places = {int(n.get("id")): (float(n.get("lon")), float(n.get("lat")))
              for n in osc.iter("node") if n.get("lat")}
    ring = [places[int(nd.get("ref"))] for nd in osc.find("modify/way").findall("nd")]
    assert Polygon(ring).equals(reviewed[0][2])
    assert conflate._parse_dbsn(tmp_path / "_conflated.osm") == []
    assert conflate._parse_dbsn(tmp_path / "_conflated.osm") == []


def test_resolve_has_part_takes_a_dbsn_with_a_contained_osm_part_out_of_the_pairs():
    dbsn_geoms = {"A": box(0, 0, 10, 10), "B": box(20, 0, 30, 10)}
    candidates = [("w2", box(1, 1, 3, 3)), ("w3", box(21, 1, 23, 3)), ("w4", box(9, 1, 13, 3))]

    clear, groups = resolve_has_part([("A", "w1"), ("B", "w9")], candidates, dbsn_geoms, 0.8)

    assert clear == []
    assert groups == {"A": ("w1", ["w2"]), "B": ("w9", ["w3"])}  # w4 sticks out: not contained


def test_forced_matches_are_the_match_decisions_whose_two_features_exist():
    resolutions = {
        "w1": {"decision": "match", "dbsn_classid": "A"},
        "w2": {"decision": "match", "dbsn_classid": "gone"},
        "w3": {"decision": "delete", "dbsn_classid": "B"},
        "dbsn:C": {"decision": "skip"},
    }

    assert forced_matches(resolutions, {"A", "B", "C"}, {"w1", "w2", "w3"}) == [("A", "w1")]


def test_changeset_text_counts_matches_decided_in_review():
    text = conflate.changeset_text(0, 1, 0, [], {"w1": {"decision": "match", "dbsn_classid": "A"}})

    assert "1 matched" in text


def test_resolve_has_part_leaves_pairs_without_a_contained_part_alone():
    dbsn_geoms = {"A": box(0, 0, 10, 10)}

    clear, groups = resolve_has_part([("A", "w1")], [("w2", box(50, 50, 52, 52))], dbsn_geoms, 0.8)

    assert clear == [("A", "w1")]
    assert groups == {}


# ---------------------------------------------------------------------------
# Zero-delta detection (identical matches dropped from review)
# ---------------------------------------------------------------------------

def test_zero_delta_identical_tags_high_iou():
    assert is_zero_delta(0.96, {"building": "yes"}, {"building": "yes"})


def test_zero_delta_low_iou_not_identical():
    assert not is_zero_delta(0.90, {"building": "yes"}, {"building": "yes"})


def test_zero_delta_merged_adds_tags_not_identical():
    assert not is_zero_delta(0.96, {"building": "yes", "height": "5"}, {"building": "yes"})


def test_zero_delta_threshold_override():
    assert is_zero_delta(0.90, {"building": "yes"}, {"building": "yes"}, identical_iou=0.9)

# ---------------------------------------------------------------------------
# Resolutions applied to features about to be created
# ---------------------------------------------------------------------------

def test_new_resolution_overrides_tags_and_geometry():
    moved = box(1, 1, 2, 2)
    tags, geom = apply_new_resolution(
        {"building": "yes", "height": "5"}, box(0, 0, 1, 1),
        {"tags": {"name": "X", "-height": ""}, "geometry": moved.wkt},
    )
    assert tags == {"building": "yes", "name": "X"}
    assert geom.equals(moved)


def test_new_resolution_without_geometry_keeps_geometry():
    original = box(0, 0, 1, 1)
    _, geom = apply_new_resolution({"building": "yes"}, original, {"tags": {"name": "X"}})
    assert geom is original


# ---------------------------------------------------------------------------
# Hand-edited geometry of an OSM-only way
# ---------------------------------------------------------------------------

def _osm_way_graph(**overrides):
    """Way 1 = a 0.0001° square on nodes 1-4 (closed by 1), no other way touches it."""
    corners = {1: (12.0, 45.0), 2: (12.0001, 45.0), 3: (12.0001, 45.0001), 4: (12.0, 45.0001)}
    graph = dict(
        way_nodes={1: [1, 2, 3, 4, 1]},
        node_coords=corners,
        node_versions={n: 3 for n in corners},
        node_way_count={n: 1 for n in corners},
        tagged_nodes=set(),
        node_to_ways={n: [1] for n in corners},
        way_tags={1: {"building": "yes"}},
        next_node_id=[-1],
    )
    return {**graph, **overrides}


def test_osm_geometry_edit_moves_the_ways_own_nodes_in_place():
    shifted = box(12.00001, 45.0, 12.00011, 45.0001)  # ~1 m east
    outcome = conflate.osm_geometry_edit_osc("w1", 7, {"building": "yes"}, shifted, box(12.0, 45.0, 12.0001, 45.0001),
                                             **_osm_way_graph())

    _, node_modifies, _, way_modify = outcome
    osm_id, version, nd_refs, tags = way_modify
    assert (osm_id, version, tags) == ("w1", 7, {"building": "yes"})
    assert sorted(nd_refs) == [1, 2, 3, 4]  # the way's own nodes: no new ids, history kept (ring may start anywhere)
    assert {n for n, *_ in node_modifies} == {1, 2, 3, 4}


def test_osm_geometry_edit_detaches_a_tagged_node_by_default():
    shifted = box(12.00001, 45.0, 12.00011, 45.0001)
    outcome = conflate.osm_geometry_edit_osc("w1", 7, {"building": "yes"}, shifted, box(12.0, 45.0, 12.0001, 45.0001),
                                             **_osm_way_graph(tagged_nodes={2}))

    assert outcome is not None
    node_creates, node_modifies, node_deletes, (_, _, nd_refs, _) = outcome
    assert 2 not in nd_refs  # the way leaves the tagged node...
    assert len(node_creates) == 1 and node_creates[0][0] in nd_refs  # ...for a new one at its vertex
    assert {n for n, *_ in node_modifies} == {1, 3, 4}  # the tagged node is not moved
    assert node_deletes == []  # nor deleted: it keeps its tags in OSM


def test_unsafe_identity_nodes_name_the_node_its_tags_and_why_it_is_unsafe():
    graph = _osm_way_graph(
        tagged_nodes={2: {"entrance": "yes"}, 3: {"barrier": "gate"}},  # node 3 is also on the road
        way_nodes={1: [1, 2, 3, 4, 1], 9: [3, 5]},
        node_coords={1: (12.0, 45.0), 2: (12.0001, 45.0), 3: (12.0001, 45.0001), 4: (12.0, 45.0001), 5: (12.1, 45.1)},
        node_to_ways={1: [1], 2: [1], 3: [1, 9], 4: [1], 5: [9]},
        way_tags={1: {"building": "yes"}, 9: {"highway": "residential"}},
    )

    nodes = conflate.unsafe_identity_nodes(
        ["w1"], graph["way_nodes"], graph["node_coords"], graph["tagged_nodes"], graph["node_to_ways"],
        graph["way_tags"],
    )

    assert nodes == [
        ("n2", 12.0001, 45.0, {"entrance": "yes", "note:conflate:unsafe": "detach",
                               "note:conflate:unsafe_reason": "tagged"}),
        ("n3", 12.0001, 45.0001, {"barrier": "gate", "note:conflate:unsafe": "detach",
                                  "note:conflate:unsafe_reason": "tagged+shared",
                                  "note:conflate:shared_node_ids": "w9"}),
    ]


def test_node_decisions_come_from_the_carry_and_delete_entries_of_a_resolution():
    res = {"carry_nodes": {"n2": {"lon": 12.1, "lat": 45.2, "tags": {"entrance": "yes"}}}, "delete_nodes": ["n7"]}

    assert conflate.node_decisions(res) == {
        2: conflate.NodeDecision("carry", 12.1, 45.2, {"entrance": "yes"}),
        7: conflate.NodeDecision("delete", 0.0, 0.0, {}),
    }
    assert conflate.node_decisions({}) == {}


def test_osc_write_keeps_the_tags_of_a_modified_node(tmp_path):
    path = tmp_path / "changes.osc"
    conflate._osc_write(path, [], [], [],
                        node_modifies=[(2, 3, 12.00011, 45.0, {"entrance": "yes", "note:conflate:unsafe": "carry"})],
                        geom_way_modifies=[("w1", 7, [1, 2, 3, 4], {"building": "yes"})])

    node = ET.parse(path).getroot().find("modify/node[@id='2']")
    assert node.attrib["version"] == "3" and node.attrib["lon"] == "12.0001100"
    assert {t.attrib["k"]: t.attrib["v"] for t in node.findall("tag")} == {"entrance": "yes"}  # note keys never upload


def test_osm_geometry_edit_leaves_relations_to_review():
    shifted = box(12.00001, 45.0, 12.00011, 45.0001)
    outcome = conflate.osm_geometry_edit_osc("r1", 7, {"building": "yes"}, shifted, box(12.0, 45.0, 12.0001, 45.0001),
                                             **_osm_way_graph())

    assert outcome is None


def test_osm_geometry_edit_deletes_a_tagged_node_only_when_decided():
    shifted = box(12.00001, 45.0, 12.00011, 45.0001)
    delete = {2: conflate.NodeDecision("delete", 12.0001, 45.0, {})}
    outcome = conflate.osm_geometry_edit_osc("w1", 7, {"building": "yes"}, shifted, box(12.0, 45.0, 12.0001, 45.0001),
                                             decisions=delete, **_osm_way_graph(tagged_nodes={2}))

    node_creates, node_modifies, node_deletes, (_, _, nd_refs, _) = outcome
    assert node_deletes == [(2, 3)]  # (id, version): emitted as `<delete if-unused>`, so a shared node survives
    assert 2 not in nd_refs and len(node_creates) == 1  # the way still gets a node at that vertex
    assert 2 not in {n for n, *_ in node_modifies}


def test_osm_geometry_edit_keeps_an_unsafe_node_the_user_did_not_move():
    edited = box(12.0, 45.0, 12.00011, 45.0001)  # only the east side moved: node 1 (12.0, 45.0) is still drawn there
    outcome = conflate.osm_geometry_edit_osc("w1", 7, {"building": "yes"}, edited, box(12.0, 45.0, 12.0001, 45.0001),
                                             **_osm_way_graph(tagged_nodes={1: {"entrance": "yes"}}))

    node_creates, node_modifies, _, (_, _, nd_refs, _) = outcome
    assert 1 in nd_refs  # still the way's node: the road or POI connection is untouched
    assert 1 not in {n for n, *_ in node_modifies}
    assert node_creates == []


def test_osm_geometry_edit_carries_a_tagged_node_with_its_tags():
    shifted = box(12.00001, 45.0, 12.00011, 45.0001)
    carry = {2: conflate.NodeDecision("carry", 12.00011, 45.0, {"entrance": "yes"})}  # node 2 drawn ~1 m east
    outcome = conflate.osm_geometry_edit_osc("w1", 7, {"building": "yes"}, shifted, box(12.0, 45.0, 12.0001, 45.0001),
                                             decisions=carry, **_osm_way_graph(tagged_nodes={2}))

    node_creates, node_modifies, _, (_, _, nd_refs, _) = outcome
    assert sorted(nd_refs) == [1, 2, 3, 4]  # the OSM node is reused: no new node
    assert node_creates == []
    # an osmChange node modify replaces all tags: the tagged node must carry them or the upload strips them
    assert (2, 3, 12.00011, 45.0, {"entrance": "yes"}) in node_modifies


def test_reshaping_deletes_a_leftover_node_that_only_its_own_way_used(tmp_path):
    # the way's new shape is a triangle, so nodes 2-4 are left over. The ring closes on node 1, so the
    # way lists it twice: still one way only, so it is left over too and must not stay on the map.
    osm = tmp_path / "ring.osm"
    osm.write_text(
        '<osm version="0.6" generator="test">'
        + "".join(f'<node id="{n}" lon="{lon}" lat="45.0" version="1" />' for n, lon in ((1, 12.0), (2, 12.0001), (3, 12.0002)))
        + '<way id="1" version="1"><nd ref="1" /><nd ref="2" /><nd ref="3" /><nd ref="1" />'
        '<tag k="building" v="yes" /></way></osm>',
        encoding="utf-8",
    )
    _, node_way_count, tagged, way_nodes, _, node_coords, node_versions, _ = conflate._parse_osm(osm)
    assert node_way_count == {1: 1, 2: 1, 3: 1}  # a closed ring lists its first node twice: one way uses it

    _, _, node_deletes, _ = conflate._update_geometry_osc(
        "w1", 1, Polygon([(11.9, 44.9), (11.9, 45.1), (12.1, 45.0)]), box(12.0, 45.0, 12.0001, 45.0001), {},
        way_nodes=way_nodes, node_coords=node_coords, node_versions=node_versions, node_way_count=node_way_count,
        tagged_nodes=tagged, node_to_ways={n: [1] for n in (1, 2, 3)}, way_tags={1: {"building": "yes"}},
        next_node_id=[-1],
    )

    assert {ref for ref, _version in node_deletes} == {1, 2, 3}  # all three are left over by the triangle


def test_two_ways_wanting_a_shared_node_at_different_corners_keep_it_in_the_first_and_get_a_new_one_in_the_rest():
    # ways 1 and 2 share nodes 2 and 3. Way 1 is reshaped onto a shape that moves one of them, so the two ways
    # want that node at different places.
    shared: dict = {}
    graph = _osm_way_graph(
        way_nodes={1: [1, 2, 3, 4, 1], 2: [5, 6, 2, 3, 5]},
        node_coords={1: (12.0, 45.0), 2: (12.0001, 45.0), 3: (12.0001, 45.0001), 4: (12.0, 45.0001),
                     5: (12.0002, 45.0), 6: (12.0002, 45.0001)},
        node_to_ways={1: [1], 2: [1, 2], 3: [1, 2], 4: [1], 5: [2], 6: [2]},
        way_tags={1: {"building": "yes"}, 2: {"building": "yes"}},
    )

    def reshape(osm_id, current, shape):
        return conflate._update_geometry_osc(osm_id, 3, shape, current, {}, **graph, node_place=shared)

    west, east = box(12.0, 45.0, 12.0001, 45.0001), box(12.0001, 45.0, 12.0002, 45.0001)
    # way 1's new shape moves node 2 (its south-west shared corner) south by ~1 m; way 2's shape stays as
    # drawn, so the two ways now want node 2 at different places. Node 3 they still agree on.
    stretched = Polygon([(12.0, 44.99999), (12.0001, 44.99999), (12.0001, 45.0001), (12.0, 45.0001)])
    first_creates, first_modifies, first_deletes, _ = reshape("w1", west, stretched)
    assert first_creates == [] and {n for n, *_ in first_modifies} == {1, 2, 3, 4}  # the first way keeps its nodes
    assert first_deletes == []

    # way 2 still wants node 2 at lat 45.0, where way 1 no longer has it: it gets a new node there instead
    second_creates, second_modifies, second_deletes, (_, _, second_refs, _) = reshape("w2", east, east)
    assert [(nid, lon, lat) for nid, lon, lat in second_creates] == [(-1, 12.0001, 45.0)]
    assert {n for n, *_ in second_modifies} == {5, 6}  # nodes 2 and 3 are neither moved a second time...
    assert 3 in second_refs  # ...nor replaced: both ways agree on where node 3 goes, so way 2 keeps it
    assert second_deletes == []  # and it is not deleted: way 1 still uses it


# ---------------------------------------------------------------------------
# Blocks (spatial clustering of conflation outcome buckets)
# ---------------------------------------------------------------------------

def test_blocks_two_clusters_are_separate_blocks():
    # Cluster of 2 new features + distant cluster of 1 matched
    new = [box(0, 0, 1, 1), box(0.5, 0, 1.5, 1)]      # overlapping → one block
    matched = [box(0, 3, 1, 4)]                        # far away → own block
    blocks = compute_blocks({"new": new, "matched": matched}, {})
    assert len(blocks) == 2
    counts = sorted(tuple(sorted(b.counts.items())) for b in blocks)
    assert counts == [(("matched", 1),), (("new", 2),)]


def test_blocks_nearby_features_merge_into_one_block():
    # buffer joins features closer than ~2× the buffer distance
    new = [box(0, 0, 1, 1), box(0, 0.002, 1, 1.002)]  # ~220 m apart in lat
    blocks = compute_blocks({"new": new}, {"block_buffer_m": 300})
    assert len(blocks) == 1
    assert blocks[0].counts["new"] == 2


def test_blocks_empty_buckets_no_blocks():
    assert compute_blocks({"new": [], "matched": []}, {}) == []


# ---------------------------------------------------------------------------
# Greenfield classification (block ready for bulk import)
# ---------------------------------------------------------------------------

def _cluster(n_new, n_matched=0, n_osm_only=0, n_ambiguous=0):
    """One tight cluster of features in a single block."""
    return {
        "new": [box(0, i * 0.001, 1, i * 0.001 + 1) for i in range(n_new)],
        "matched": [box(0, i * 0.001, 1, i * 0.001 + 1) for i in range(n_matched)],
        "osm_only": [box(0, i * 0.001, 1, i * 0.001 + 1) for i in range(n_osm_only)],
        "ambiguous": [box(0, i * 0.001, 1, i * 0.001 + 1) for i in range(n_ambiguous)],
    }


_GF_CFG = {"greenfield_min_new": 10, "greenfield_max_other_ratio": 0.05}


def test_greenfield_pure_new_cluster():
    blocks = compute_blocks(_cluster(15), _GF_CFG)
    assert len(blocks) == 1
    assert blocks[0].is_greenfield


def test_greenfield_small_cluster_rejected_by_min_new():
    blocks = compute_blocks(_cluster(3), _GF_CFG)
    assert not blocks[0].is_greenfield


def test_greenfield_other_ratio_rejects_contaminated_block():
    # 12 new + 1 matched = 8% other > 5% → rejected
    blocks = compute_blocks(_cluster(12, n_matched=1), _GF_CFG)
    assert not blocks[0].is_greenfield


def test_greenfield_big_block_tolerates_few_conflicts():
    # 200 new + 6 matched + 4 osm_only = 5% other → greenfield
    blocks = compute_blocks(_cluster(200, n_matched=6, n_osm_only=4), _GF_CFG)
    assert blocks[0].is_greenfield


def test_greenfield_matched_only_block_not_greenfield():
    blocks = compute_blocks(_cluster(0, n_matched=10), _GF_CFG)
    assert not blocks[0].is_greenfield


# ---------------------------------------------------------------------------
# Feature matching
# ---------------------------------------------------------------------------

_CFG = {"centroid_distance_m": 500, "iou_threshold": 0.3}


def test_match_one_to_one():
    dbsn = [("d1", box(0, 0, 1, 1))]
    osm = [("w1", box(0.05, 0.05, 1.05, 1.05))]  # slightly offset, high IoU
    result = match_features(dbsn, osm, _CFG)
    assert result.matched == [("d1", "w1")]
    assert result.dbsn_only == []
    assert result.osm_only == []
    assert result.ambiguous == []


def test_match_reports_per_pair_iou():
    dbsn = [("d1", box(0, 0, 1, 1))]
    osm = [("w1", box(0.1, 0.1, 1.1, 1.1))]
    result = match_features(dbsn, osm, _CFG)
    iou = result.matched_ious[("d1", "w1")]
    inter = box(0, 0, 1, 1).intersection(box(0.1, 0.1, 1.1, 1.1)).area
    union = box(0, 0, 1, 1).union(box(0.1, 0.1, 1.1, 1.1)).area
    assert abs(iou - inter / union) < 1e-9


def test_shape_match_pairs_shifted_identical_building():
    # IoU far below near-miss band → both unmatched by IoU; identical shape,
    # displacement within centroid gate + shape_extra_distance_m
    dbsn = [("d1", box(0.98, 0, 1.98, 1))]
    osm = [("w1", box(0, 0, 1, 1))]
    cfg = {**_CFG, "shape_extra_distance_m": 150_000}
    result = match_features(dbsn, osm, cfg)
    assert result.shape_matched == [("d1", "w1")]
    assert result.dbsn_only == []
    assert result.osm_only == []


def test_shape_match_rejects_different_size():
    dbsn = [("d1", box(0.98, 0, 2.98, 2))]  # 4x area of OSM box
    osm = [("w1", box(0, 0, 1, 1))]
    cfg = {**_CFG, "shape_extra_distance_m": 150_000}
    result = match_features(dbsn, osm, cfg)
    assert result.shape_matched == []
    assert result.dbsn_only == ["d1"]
    assert result.osm_only == ["w1"]


# ---------------------------------------------------------------------------
# JOSM remote control URL building
# ---------------------------------------------------------------------------

def test_josm_load_urls_builds_one_url_per_layer(tmp_path):
    pbf = tmp_path / "VE.osm.pbf"
    pbf.touch()
    amb = tmp_path / "VE_ambiguous.osm"
    amb.touch()
    urls = josm_load_urls([("osm-estratti", pbf), ("ambiguous", amb)], host="localhost:8111")
    assert len(urls) == 2
    assert urls[0].startswith("http://localhost:8111/import?")
    assert "layer_name=osm-estratti" in urls[0]
    # expected URL derived from the same resolve() the impl performs — portable
    assert f"url={quote(pbf.resolve().as_uri(), safe='')}" in urls[0]
    assert "new_layer=true" in urls[0]
    assert "layer_name=ambiguous" in urls[1]


def test_josm_load_urls_escapes_layer_name(tmp_path):
    urls = josm_load_urls([("a b&c", tmp_path / "x.osm")], host="h")
    assert "layer_name=a%20b%26c" in urls[0]


def test_josm_open_file_url_quotes_path(tmp_path):
    f = tmp_path / "a b" / "VE_new_edited.osm"
    url = josm_open_file_url(f, host="localhost:8111")
    assert url == f"http://localhost:8111/open_file?filename={quote(str(f.resolve()), safe='')}"
    assert " " not in url


def test_edited_sibling_name(tmp_path):
    assert edited_sibling(tmp_path / "VE_conflated.osm") == tmp_path / "VE_conflated_edited.osm"


def test_ensure_edited_copy_is_byte_copy_and_never_overwrites(tmp_path):
    src = tmp_path / "VE_new.osm"
    src.write_bytes(b"<osm version='0.6' upload=\"never\"></osm>")
    edited = ensure_edited_copy(src)
    assert edited == tmp_path / "VE_new_edited.osm"
    assert edited.read_bytes() == src.read_bytes()  # keeps upload="never"
    edited.write_bytes(b"user edits")
    src.write_bytes(b"regenerated")
    assert ensure_edited_copy(src).read_bytes() == b"user edits"


def test_josm_available_false_when_nothing_listens():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert not josm_available(f"127.0.0.1:{port}", timeout=0.5)


def test_resolve_josm_host(monkeypatch):
    monkeypatch.setattr("dbsn.conflate.josm_available", lambda host, timeout=1.0: True)
    assert resolve_josm_host(None, no_josm=True) is None
    assert resolve_josm_host("other:9", no_josm=False) == "other:9"
    assert resolve_josm_host(None, no_josm=False) == JOSM_DEFAULT_HOST
    monkeypatch.setattr("dbsn.conflate.josm_available", lambda host, timeout=1.0: False)
    assert resolve_josm_host(None, no_josm=False) is None
    assert resolve_josm_host("other:9", no_josm=False) == "other:9"
    assert resolve_josm_host(None, no_josm=False, osc="osc:9") == "osc:9"
    assert resolve_josm_host(None, no_josm=True, osc="osc:9") is None


def _staleness_setup(tmp_path, monkeypatch, pbf_mtime: int):
    pbf = tmp_path / "VE_d.osm.pbf"
    pbf.write_bytes(b"")
    out = tmp_path / "VE_d_new.osm"
    out.write_text("<osm/>")
    os.utime(pbf, (pbf_mtime, pbf_mtime))
    os.utime(out, (2000, 2000))
    monkeypatch.setattr(conflate, "find_pbf", lambda *a: pbf)
    return out


def test_staleness_reason_newer_pbf(tmp_path, monkeypatch):
    out = _staleness_setup(tmp_path, monkeypatch, pbf_mtime=3000)
    assert "newer" in conflate._staleness_reason("VE", None, [out])


def test_staleness_reason_fresh_or_incomplete(tmp_path, monkeypatch):
    out = _staleness_setup(tmp_path, monkeypatch, pbf_mtime=1000)
    assert conflate._staleness_reason("VE", None, [out]) is None
    assert conflate._staleness_reason("VE", None, [out, tmp_path / "missing.osm"]) is None


def test_slugs_and_output_paths():
    assert conflate._slugs(None, None) == ("", "")
    assert conflate._slugs("Isola dei Petroli", None) == ("_isola_dei_petroli",) * 2
    assert conflate._slugs(None, "Isola dei Petroli") == ("", "_osm-isoladeipetroli")
    assert conflate._slugs("Marghera", "r/6628636") == ("_marghera", "_marghera_osm-r6628636")
    assert conflate._slugs("Marghera", "r/6628636", "_edifc") == ("_marghera_edifc", "_marghera_edifc_osm-r6628636")
    assert conflate._slugs(None, None, "_edifc") == ("_edifc", "_edifc")
    out = conflate._out("VE", "d", "_new.osm", "_osm-x")
    assert out.parent.name == "VE_d_osm-x" and out.name == "VE_d_osm-x_new.osm"


def test_josm_target_provinces_auto_only_ran_explicit_all():
    provs = [{"code": "VE"}, {"code": "TV"}, {"code": "PD"}]
    results = {
        "conflate:VE": Result("conflate:VE", "done"),
        "conflate:TV": Result("conflate:TV", "skipped"),
    }
    assert josm_target_provinces(provs, results, explicit=False) == [{"code": "VE"}]
    assert josm_target_provinces(provs, results, explicit=True) == provs


def _josm_setup(tmp_path, monkeypatch, edited_older: bool):
    """VE_new.osm + VE_new_edited.osm in tmp_path; urlopen stubbed to record URLs."""
    orig = tmp_path / "VE_new.osm"
    orig.write_text("<osm><node id='-1' lat='45' lon='12'/></osm>")
    edited = tmp_path / "VE_new_edited.osm"
    edited.write_text("user edits")
    os.utime(orig, (2000, 2000))
    os.utime(edited, (1000, 1000) if edited_older else (3000, 3000))
    monkeypatch.setattr(conflate, "_out", lambda code, date, suffix, *a: tmp_path / f"VE{suffix}")
    monkeypatch.setattr(conflate, "find_pbf", lambda *a: None)
    opened = []
    monkeypatch.setattr(conflate.urllib.request, "urlopen",
                        lambda url, timeout: opened.append(url) or io.BytesIO())
    return edited, opened


def test_josm_open_warns_when_edited_older_than_original(tmp_path, monkeypatch, capsys):
    edited, opened = _josm_setup(tmp_path, monkeypatch, edited_older=True)
    conflate._josm_open([{"code": "VE", "date": "d"}], None, None, "h:1")
    assert "older" in capsys.readouterr().out
    assert edited.read_text() == "user edits"  # never overwritten
    assert opened == [josm_open_file_url(edited, "h:1")]


def test_josm_open_skips_review_files_without_data(tmp_path, monkeypatch):
    edited, opened = _josm_setup(tmp_path, monkeypatch, edited_older=False)
    empty = tmp_path / "VE_osm_only.osm"
    empty.write_text("<osm version='0.6' upload=\"never\">\n</osm>")
    conflate._josm_open([{"code": "VE", "date": "d"}], None, None, "h:1")
    assert not edited_sibling(empty).exists()  # no copy made for an empty layer
    assert opened == [josm_open_file_url(edited, "h:1")]  # only the layer with data


def test_josm_open_silent_when_edited_is_current(tmp_path, monkeypatch, capsys):
    _josm_setup(tmp_path, monkeypatch, edited_older=False)
    conflate._josm_open([{"code": "VE", "date": "d"}], None, None, "h:1")
    assert "older" not in capsys.readouterr().out


def test_josm_open_includes_the_changeset_layer(tmp_path, monkeypatch):
    edited, opened = _josm_setup(tmp_path, monkeypatch, edited_older=False)
    osc = tmp_path / "VE_changes.osc"
    osc.write_text("<osmChange><create><node id='-1' lat='45' lon='12'/></create></osmChange>")
    conflate._josm_open([{"code": "VE", "date": "d"}], None, None, "h:1", include_osc=True)
    assert opened == [josm_open_file_url(edited, "h:1"), josm_open_file_url(osc, "h:1")]


def test_josm_open_skips_an_empty_changeset(tmp_path, monkeypatch):
    edited, opened = _josm_setup(tmp_path, monkeypatch, edited_older=False)
    (tmp_path / "VE_changes.osc").write_text("<osmChange version='0.6'/>")
    conflate._josm_open([{"code": "VE", "date": "d"}], None, None, "h:1", include_osc=True)
    assert opened == [josm_open_file_url(edited, "h:1")]


def test_josm_open_review_leaves_the_changeset_to_its_flag(tmp_path, monkeypatch):
    edited, opened = _josm_setup(tmp_path, monkeypatch, edited_older=False)
    osc = tmp_path / "VE_changes.osc"
    osc.write_text("<osmChange><create><node id='-1' lat='45' lon='12'/></create></osmChange>")
    conflate._josm_open([{"code": "VE", "date": "d"}], None, None, "h:1")
    assert opened == [josm_open_file_url(edited, "h:1")]


def test_josm_open_osc_only_skips_review_layers(tmp_path, monkeypatch):
    _edited, opened = _josm_setup(tmp_path, monkeypatch, edited_older=False)
    osc = tmp_path / "VE_changes.osc"
    osc.write_text("<osmChange><create><node id='-1' lat='45' lon='12'/></create></osmChange>")
    conflate._josm_open([{"code": "VE", "date": "d"}], None, None, "h:1",
                        include_review=False, include_osc=True)
    assert opened == [josm_open_file_url(osc, "h:1")]


def test_print_conflate_outputs_logs_folder_and_changeset(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(conflate, "CONFLATE_DIR", tmp_path)
    monkeypatch.setattr(conflate, "_slugs", lambda *a: ("", ""))
    out_dir = tmp_path / "VE_d"
    out_dir.mkdir()
    (out_dir / "VE_d_changeset.txt").write_text("comment=Added 1 feature\nsource=DBSN\n")
    conflate.print_conflate_outputs([{"code": "VE", "date": "d"}], None, None, None)
    out = capsys.readouterr().out
    assert f"[out    ] VE: {out_dir}" in out
    assert ("[upload ] VE: suggested tags when uploading (source= is required by the data licences):\n"
            "comment=Added 1 feature\nsource=DBSN\n") in out


def test_print_conflate_outputs_skips_missing_outputs(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(conflate, "CONFLATE_DIR", tmp_path)
    monkeypatch.setattr(conflate, "_slugs", lambda *a: ("", ""))
    conflate.print_conflate_outputs([{"code": "VE", "date": "d"}], None, None, None)
    assert capsys.readouterr().out == ""


def test_match_greedy_best_iou_wins():
    osm_box = box(0, 0, 1, 1)
    # d1 almost identical to osm_box (high IoU), d2 overlaps less
    dbsn = [("d1", box(0.01, 0.01, 1.01, 1.01)), ("d2", box(0.4, 0.4, 1.4, 1.4))]
    osm = [("w1", osm_box)]
    result = match_features(dbsn, osm, _CFG)
    assert ("d1", "w1") in result.matched
    assert "d2" in result.dbsn_only


def test_match_no_overlap_goes_to_unmatched():
    dbsn = [("d1", box(0, 0, 1, 1))]
    osm = [("w1", box(10, 10, 11, 11))]  # far away, no overlap
    result = match_features(dbsn, osm, _CFG)
    assert result.matched == []
    assert result.dbsn_only == ["d1"]
    assert result.osm_only == ["w1"]


# ---------------------------------------------------------------------------
# Tag merge
# ---------------------------------------------------------------------------

_SPEC = {
    "building": ["yes", "residential", "apartments"],
    "man_made": ["yes", "bridge", "tower"],
}


def test_merge_dbsn_more_specific_wins():
    merged, conflicts = merge_tags(
        dbsn_tags={"building": "apartments"},
        osm_tags={"building": "yes"},
        specificity=_SPEC,
    )
    assert merged["building"] == "apartments"
    assert conflicts == {}


def test_merge_unlisted_values_conflict():
    # Neither value in the ranking → conflict, OSM value kept, conflict recorded
    merged, conflicts = merge_tags(
        dbsn_tags={"building": "farm"},
        osm_tags={"building": "barn"},
        specificity=_SPEC,
    )
    assert merged["building"] == "barn"
    assert conflicts == {"building": ("barn", "farm")}


def test_osc_tag_only_way_modify_keeps_the_way_nodes(tmp_path):
    # an osmChange way modify replaces the whole way: without its <nd> refs the API rejects it
    osc = tmp_path / "x.osc"
    conflate._osc_write(osc, [], [("w7", 3, {"building": "yes", "name": "X"})], [],
                        way_nodes={7: [10, 11, 12, 10]})

    way = ET.parse(osc).getroot().find("modify/way")

    assert [nd.get("ref") for nd in way.findall("nd")] == ["10", "11", "12", "10"]
    assert {t.get("k"): t.get("v") for t in way.findall("tag")} == {"building": "yes", "name": "X"}


def test_osc_touching_buildings_share_their_corner_node(tmp_path):
    # DBSN stores each building as its own polygon: touching ones repeat the shared corner
    osc = tmp_path / "x.osc"
    conflate._osc_write(osc, [
        ({"building": "yes"}, box(0, 0, 1, 1)),
        ({"building": "yes"}, box(1, 0, 2, 1)),  # shares the corners (1, 0) and (1, 1)
        ({"building": "yes"}, box(3, 3, 4, 4)),
    ], [], [])

    root = ET.parse(osc).getroot()
    nodes = root.findall("create/node")
    ways = [[nd.get("ref") for nd in w.findall("nd")[:-1]] for w in root.findall("create/way")]

    assert len(nodes) == 10  # 4 + 4 + 4, less the 2 shared corners
    assert len(set(ways[0]) & set(ways[1])) == 2
    assert not set(ways[2]) & (set(ways[0]) | set(ways[1]))


def test_osc_new_building_uses_the_moved_node_it_touches(tmp_path):
    # a corner of the new building is where the changeset moves a node of an OSM building it touches
    osc = tmp_path / "x.osc"
    conflate._osc_write(
        osc, [({"building": "yes"}, box(1, 0, 2, 1))], [], [],
        node_modifies=[(5, 3, 1.0, 1.0, {})], node_at={(1.0, 1.0): 5},
    )

    root = ET.parse(osc).getroot()
    way_refs = [nd.get("ref") for nd in root.find("create/way").findall("nd")]

    assert "5" in way_refs  # the new way is joined to the OSM building, not duplicated next to it
    assert len(root.findall("create/node")) == 3  # only the three corners that are not shared
    assert len(root.findall("modify/node")) == 1


def test_osc_new_building_keeps_its_own_node_where_a_moved_node_is_not_shareable(tmp_path):
    # the node is moved but not offered for sharing (e.g. it also belongs to a road)
    osc = tmp_path / "x.osc"
    conflate._osc_write(
        osc, [({"building": "yes"}, box(1, 0, 2, 1))], [], [],
        node_modifies=[(5, 3, 1.0, 1.0, {})],
    )

    root = ET.parse(osc).getroot()

    assert "5" not in [nd.get("ref") for nd in root.find("create/way").findall("nd")]
    assert len(root.findall("create/node")) == 4


def test_osc_new_building_uses_the_node_created_for_a_reshaped_way_at_its_corner(tmp_path):
    # the run creates node -9 for a corner of a reshaped OSM building; a new building touches that corner
    osc = tmp_path / "x.osc"
    conflate._osc_write(
        osc, [({"building": "yes"}, box(1, 0, 2, 1))], [], [],
        node_creates=[(-9, 1.0, 1.0)], geom_way_modifies=[("w7", 3, [8, -9], {"building": "yes"})],
        node_at={(1.0, 1.0): -9},
    )

    root = ET.parse(osc).getroot()

    assert "-9" in [nd.get("ref") for nd in root.find("create/way").findall("nd")]
    assert len(root.findall("create/node")) == 4  # node -9 and the three corners that are not shared
    assert len({(n.get("lon"), n.get("lat")) for n in root.findall("create/node")}) == 4  # no two at one place


def test_two_reshaped_ways_share_the_node_one_of_them_creates():
    # ways 1 and 2 are adjacent squares. Both are reshaped onto shapes whose shared corner is
    # (12.0001, 45.0): way 1 has a node there, way 2 does not, so way 2 needs one created.
    node_at: dict = {}
    graph = _osm_way_graph(
        way_nodes={1: [1, 2, 3, 4, 1], 2: [5, 6, 2, 3, 5]},
        node_coords={1: (12.0, 45.0), 2: (12.0001, 45.0), 3: (12.0001, 45.0001), 4: (12.0, 45.0001),
                     5: (12.0002, 45.0), 6: (12.0002, 45.0001)},
        node_to_ways={1: [1], 2: [1, 2], 3: [1, 2], 4: [1], 5: [2], 6: [2]},
        way_tags={1: {"building": "yes"}, 2: {"building": "yes"}},
    )

    def created_nodes(osm_id, current, shape):
        """The nodes the reshaping of `osm_id` from `current` onto `shape` creates: (id, lon, lat)."""
        return conflate._update_geometry_osc(
            osm_id, 3, shape, current, {}, **graph, new_node_at=node_at,
        )[0]

    west = box(12.0, 45.0, 12.0001, 45.0001)  # way 1 as drawn
    east = box(12.0001, 45.0, 12.0002, 45.0001)  # way 2 as drawn: they share the x = 12.0001 corners
    assert created_nodes("w1", west, west) == []  # its own nodes are reused: nothing created
    assert created_nodes("w2", east, east) == []  # nodes 2 and 3 are shared with way 1, still at the same place

    # their shared edge (x = 12.0001) moves to x = 12.00015 in both: no existing node is there, so the
    # first way reshaped needs a node created at each end of it
    edge = {(12.00015, 45.0), (12.00015, 45.0001)}
    first = created_nodes("w1", west, box(12.0, 45.0, 12.00015, 45.0001))
    assert {(lon, lat) for _nid, lon, lat in first} == edge

    # the second way needs a node at the same two places and must use the same ones, not add its own
    before = dict(node_at)
    assert created_nodes("w2", east, box(12.00015, 45.0, 12.0002, 45.0001)) == []
    assert node_at == before  # one node per place: the two ways stay joined at both ends of the edge
    assert set(node_at) == edge


_NEAR = 2.7e-7  # degrees of latitude: 3 cm, under the 5 cm at which iD reports two nodes of a building as too close
_FAR = 1e-4  # about 11 m


def _square_ring_with_a_near_pair(pos_b=(12.0, 45.0 + _NEAR)):
    """Ring 1-2-3-4 with node 2 three centimetres from node 1; positions by node id."""
    ring = [1, 2, 3, 4]
    pos = {1: (12.0, 45.0), 2: pos_b, 3: (12.0 + _FAR, 45.0 + _FAR), 4: (12.0, 45.0 + _FAR)}
    return ring, pos


def test_merge_close_nodes_joins_two_unshared_nodes_at_the_midpoint():
    ring, pos = _square_ring_with_a_near_pair()

    dropped, moved = conflate.merge_close_nodes([ring], pos, fixed=set())

    assert ring == [1, 3, 4]
    assert (dropped, moved) == ({2}, {1})
    assert pos[1] == pytest.approx((12.0, 45.0 + _NEAR / 2))


def test_merge_close_nodes_keeps_the_node_another_way_uses():
    ring, pos = _square_ring_with_a_near_pair()
    other = [2, 5, 6]  # node 2 is also a corner of another ring
    pos.update({5: (13.0, 45.0), 6: (13.0, 46.0)})

    dropped, moved = conflate.merge_close_nodes([ring, other], pos, fixed=set())

    assert ring == [2, 3, 4]
    assert other == [2, 5, 6]
    assert (dropped, moved) == ({1}, set())
    assert pos[2] == (12.0, 45.0 + _NEAR)  # not moved: it stays where the other way has it


def test_merge_close_nodes_keeps_a_fixed_node_such_as_a_tagged_one():
    ring, pos = _square_ring_with_a_near_pair()

    dropped, moved = conflate.merge_close_nodes([ring], pos, fixed={1})

    assert ring == [1, 3, 4]
    assert (dropped, moved) == ({2}, set())
    assert pos[1] == (12.0, 45.0)


def test_merge_close_nodes_leaves_two_nodes_that_are_both_used_elsewhere():
    ring, pos = _square_ring_with_a_near_pair()
    other = [1, 2, 5]
    pos[5] = (13.0, 45.0)

    assert conflate.merge_close_nodes([ring, other], pos, fixed=set()) == (set(), set())
    assert ring == [1, 2, 3, 4]


def test_merge_close_nodes_checks_the_pair_that_closes_the_ring():
    ring = [1, 2, 3, 4]
    pos = {1: (12.0, 45.0), 2: (12.0 + _FAR, 45.0), 3: (12.0 + _FAR, 45.0 + _FAR), 4: (12.0, 45.0 + _NEAR)}

    dropped, _moved = conflate.merge_close_nodes([ring], pos, fixed=set())

    assert len(ring) == 3
    assert len(dropped) == 1


def test_merge_close_nodes_never_leaves_fewer_than_three_nodes():
    ring = [1, 2, 3]
    pos = {1: (12.0, 45.0), 2: (12.0, 45.0 + _NEAR), 3: (12.0 + _FAR, 45.0)}

    assert conflate.merge_close_nodes([ring], pos, fixed=set()) == (set(), set())
    assert ring == [1, 2, 3]


def _ll(x_m, y_m, lon0=12.0, lat0=45.0):
    """Local metric offset to lon/lat, for the overlap tests."""
    return (lon0 + x_m / (conflate._M_PER_DEG * math.cos(math.radians(lat0))),
            lat0 + y_m / conflate._M_PER_DEG)


def _entry(refs, key, in_changeset=True):
    return {"refs": list(refs), "key": key, "in_changeset": in_changeset}


def test_overlap_snaps_a_new_corner_onto_the_other_wall_and_shares_the_node():
    # building A has a corner 5 cm inside building B's wall; overlap is 0.3 m2, so the 10 cm rule applies
    a = _entry([1, 2, 9, 3, 4], "new:1")
    b = _entry([5, 6, 7, 8], "w7", in_changeset=False)
    pos = dict(zip([1, 2, 9, 3, 4], [_ll(0, 0), _ll(10, 0), _ll(10, 5), _ll(10, 10), _ll(0, 10)], strict=True))
    pos.update(dict(zip([5, 6, 7, 8], [_ll(9.95, 2), _ll(20, 2), _ll(20, 8), _ll(9.95, 8)], strict=True)))

    moved, report = conflate.join_overlapping_rings([a, b], pos, movable={9})

    assert moved[9] == pytest.approx(_ll(9.95, 5))
    assert b["refs"] == [5, 6, 7, 8, 9]  # the corner is a vertex of the other building now
    assert [(r["a"], r["b"], r["joined"]) for r in report] == [("new:1", "w7", 1)]


def test_overlap_big_area_only_snaps_within_five_centimetres():
    # 12 m2 overlap: a corner 3 cm off the wall joins, one 8 cm off does not
    a = _entry([1, 2, 9, 3, 4], "new:1")
    b = _entry([5, 6, 7, 8], "w7", in_changeset=False)
    pos = dict(zip([1, 2, 9, 3, 4], [_ll(0, 0), _ll(10, 0), _ll(8.03, 5), _ll(10, 10), _ll(0, 10)], strict=True))
    pos.update(dict(zip([5, 6, 7, 8], [_ll(8, 2), _ll(20, 2), _ll(20, 8), _ll(8, 8)], strict=True)))

    moved, report = conflate.join_overlapping_rings([a, b], pos, movable={9})

    assert moved[9] == pytest.approx(_ll(8, 5))
    assert 9 in b["refs"]
    assert [(r["a"], r["b"], r["joined"]) for r in report] == [("new:1", "w7", 1)]

    pos[9] = _ll(8.08, 5)
    a["refs"] = [1, 2, 9, 3, 4]
    b["refs"] = [5, 6, 7, 8]
    moved, report = conflate.join_overlapping_rings([a, b], pos, movable={9})

    assert moved == {}
    assert b["refs"] == [5, 6, 7, 8]
    assert [(r["a"], r["b"], r["joined"]) for r in report] == [("new:1", "w7", 0)]


def test_overlap_exact_node_on_the_line_is_shared_even_when_it_may_not_move():
    # B's corner lies exactly on A's wall. B's node is shared with a road, so it may not move;
    # an exact on-line vertex is inserted without moving. The rest of B still overlaps, so it is reported.
    a = _entry([1, 2, 3, 4], "new:1")
    b = _entry([5, 6, 7, 8, 9], "w7", in_changeset=False)
    pos = dict(zip([1, 2, 3, 4], [_ll(0, 0), _ll(10, 0), _ll(10, 10), _ll(0, 10)], strict=True))
    pos.update(dict(zip([5, 6, 7, 8, 9], [_ll(9.99, 2), _ll(20, 2), _ll(20, 8), _ll(9.99, 8), _ll(10, 5)],
                        strict=True)))

    moved, report = conflate.join_overlapping_rings([a, b], pos, movable=set())

    assert moved == {}
    assert 9 in a["refs"]
    assert pos[9] == _ll(10, 5)
    assert [(r["a"], r["b"], r["joined"]) for r in report] == [("new:1", "w7", 1)]


def test_osc_write_adds_the_shared_vertex_to_an_untouched_osm_building(tmp_path):
    # new building A overlaps OSM way 7 by 0.3 m2; A's corner 5 cm inside the wall is shared,
    # so way 7 is modified in place (tags and source kept) and A's node created at the wall.
    osc = tmp_path / "x.osc"
    shape = Polygon([_ll(0, 0), _ll(10, 0), _ll(10, 5), _ll(10, 10), _ll(0, 10)])
    osm_refs = [5, 6, 7, 8, 5]  # closed, as the PBF stores it
    pos = dict(zip([5, 6, 7, 8], [_ll(9.95, 2), _ll(20, 2), _ll(20, 8), _ll(9.95, 8)], strict=True))

    _n_merged, overlaps, _final = conflate._osc_write(
        osc, [({"building": "yes"}, shape)], [], [],
        way_nodes={7: osm_refs}, node_coords=pos, node_way_count={n: 1 for n in pos},
        tagged_nodes={}, osm_rings=[(7, 4, osm_refs, {"building": "yes", "source": "survey"})],
    )

    root = ET.parse(osc).getroot()
    modified_way = root.find("modify/way")
    assert modified_way is not None and modified_way.get("id") == "7"
    assert [t.get("v") for t in modified_way.findall("tag") if t.get("k") == "source"] == ["survey"]
    nd_refs = [nd.get("ref") for nd in modified_way.findall("nd")]
    assert len(nd_refs) == 6 and nd_refs[0] == nd_refs[-1]  # five vertices, closed
    created = {n.get("id"): (float(n.get("lon")), float(n.get("lat"))) for n in root.findall("create/node")}
    shared = set(nd_refs) & set(created)
    assert len(shared) == 1
    assert created[shared.pop()] == pytest.approx(_ll(9.95, 5))
    assert [(o["a"], o["b"], o["joined"]) for o in overlaps] == [("new:1", "w7", 3)]
    assert _final["create"][0][2] == pytest.approx(_ll(9.95, 5))  # the corner snapped onto the wall
    assert _final["osm"]["w7"][-1] == pytest.approx(_ll(9.95, 5))  # and the other building has it as a vertex


def test_osc_creates_one_node_for_two_corners_of_a_new_building_that_are_too_near(tmp_path):
    osc = tmp_path / "x.osc"
    shape = Polygon([(12.0, 45.0), (12.0 + _FAR, 45.0), (12.0 + _FAR, 45.0 + _FAR),
                     (12.0 + _FAR, 45.0 + _FAR + _NEAR), (12.0, 45.0 + _FAR)])

    merged, _overlaps, _final = conflate._osc_write(osc, [({"building": "yes"}, shape)], [], [])

    root = ET.parse(osc).getroot()
    refs = [nd.get("ref") for nd in root.find("create/way").findall("nd")]
    assert merged == 1
    assert len(root.findall("create/node")) == 4
    assert len(set(refs)) == 4
    assert {n.get("id") for n in root.findall("create/node")} == set(refs)  # no node left without a way


def test_osc_deletes_the_existing_node_of_a_reshaped_way_that_is_merged_away(tmp_path):
    # way 7 is reshaped onto a ring whose first two corners, nodes 5 and 6, are 3 cm apart
    osc = tmp_path / "x.osc"
    ring, pos = _square_ring_with_a_near_pair()
    ring, pos = [5, 6, 7, 8], {5 + i - 1: p for i, p in pos.items()}

    conflate._osc_write(
        osc, [], [], [],
        node_modifies=[(n, 2, *pos[n], {}) for n in ring],
        geom_way_modifies=[("w9", 4, ring, {"building": "yes"})],
        node_coords=pos, node_way_count={n: 1 for n in ring},
    )

    root = ET.parse(osc).getroot()
    modified = {n.get("id"): (float(n.get("lon")), float(n.get("lat"))) for n in root.findall("modify/node")}
    assert [n.get("id") for n in root.findall("delete/node")] == ["6"]
    assert set(modified) == {"5", "7", "8"}  # the node deleted is not also modified
    assert modified["5"][1] == pytest.approx(45.0 + _NEAR / 2, abs=1e-7)
    assert [nd.get("ref") for nd in root.find("modify/way").findall("nd")] == ["5", "7", "8", "5"]


def test_osc_keeps_an_existing_node_that_another_way_outside_the_changeset_uses(tmp_path):
    osc = tmp_path / "x.osc"
    ring, pos = [5, 6, 7, 8], {5 + i - 1: p for i, p in _square_ring_with_a_near_pair()[1].items()}

    conflate._osc_write(
        osc, [], [], [],
        node_modifies=[(n, 2, *pos[n], {}) for n in ring],
        geom_way_modifies=[("w9", 4, ring, {"building": "yes"})],
        node_coords=pos, node_way_count={5: 2, 6: 1, 7: 1, 8: 1},  # node 5 also belongs to an untouched way
    )

    root = ET.parse(osc).getroot()
    assert [n.get("id") for n in root.findall("delete/node")] == ["6"]
    assert [nd.get("ref") for nd in root.find("modify/way").findall("nd")] == ["5", "7", "8", "5"]
    assert {n.get("id"): float(n.get("lat")) for n in root.findall("modify/node")}["5"] == 45.0  # not moved


def test_osc_source_kept_when_osm_geometry_kept_and_dropped_when_geometry_applied(tmp_path):
    tags = {"building": "yes", "source": "survey", "ref:dbsn": "A"}
    osc = tmp_path / "x.osc"
    conflate._osc_write(
        osc, [(tags, box(0, 0, 1e-4, 1e-4))], [("w7", 3, tags)], [],
        geom_way_modifies=[("w8", 2, [20, 21, 22], tags)], way_nodes={7: [10, 11, 12, 10]},
    )

    root = ET.parse(osc).getroot()

    assert {t.get("k") for t in root.find("create/way").findall("tag")} == {"building"}  # DBSN geometry: no source
    geom_way, tag_way = root.findall("modify/way")  # <modify> writes geometry updates first
    assert {t.get("k") for t in geom_way.findall("tag")} == {"building"}
    assert {t.get("k"): t.get("v") for t in tag_way.findall("tag")} == {"building": "yes", "source": "survey"}


def test_osm_source_kept_ignores_the_dbsn_source():
    assert conflate._with_osm_source({"building": "yes", "source": "DBSN"}, {"building": "yes"}) == {"building": "yes"}
    assert conflate._with_osm_source({"building": "yes", "source": "DBSN"}, {"source": "survey"}) == {
        "building": "yes", "source": "survey"}


def test_changeset_text_counts_and_deduplicated_source_with_region_named():
    text = conflate.changeset_text(55, 1, 0, ["DBSN;IGM;Regione", "DBSN;IGM;Regione", "Comune;DBSN"], {}, "Veneto")
    assert text == "comment=Added 55 features, updated 1 feature\nsource=DBSN;IGM;Regione Veneto;Comune\n"


def test_changeset_text_reviewed_import_counts_what_the_resolutions_did():
    resolutions = {
        "dbsn:a": {"decision": "skip"}, "dbsn:b": {"decision": "skip"},
        "dbsn:c": {"geometry": "POLYGON EMPTY"}, "dbsn:d": {"tags": {"name": "X"}},
        "w1": {"decision": "delete", "dbsn_classid": "e"}, "w2": {"decision": "keep_osm", "dbsn_classid": "f"},
        "w3": {"decision": "replace", "dbsn_classid": "g"},
    }
    text = conflate.changeset_text(0, 2, 1, [], resolutions)
    assert text == ("comment=Reviewed import: updated 2 features, deleted 1 feature "
                    "(2 skipped, 2 reshaped, 1 deleted, 1 kept OSM)\n")


def test_changeset_text_reviewed_import_without_countable_resolutions_is_prefix_only():
    text = conflate.changeset_text(3, 0, 0, [], {"w3": {"decision": "replace", "dbsn_classid": "g"}})
    assert text == "comment=Reviewed import: added 3 features\n"


def test_merge_differing_source_is_no_conflict():
    # `source` never reaches the osmChange, so differing values must not block the pair
    merged, conflicts = merge_tags(
        dbsn_tags={"building": "yes", "source": "DBSN;IGM"},
        osm_tags={"building": "yes", "source": "Ministero"},
        specificity=_SPEC,
    )
    assert conflicts == {}
    assert merged["source"] == "Ministero"


def test_merge_additive_fill():
    merged, conflicts = merge_tags(
        dbsn_tags={"building": "residential", "source": "DBSN 2024"},
        osm_tags={"building": "yes"},
        specificity=_SPEC,
    )
    assert merged["building"] == "residential"
    assert merged["source"] == "DBSN 2024"
    assert conflicts == {}


def test_merge_osm_more_specific_wins():
    merged, conflicts = merge_tags(
        dbsn_tags={"building": "residential"},
        osm_tags={"building": "apartments"},
        specificity=_SPEC,
    )
    assert merged["building"] == "apartments"
    assert conflicts == {}
