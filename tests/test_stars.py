"""Tests for pulling the figure stars out of figure_edge (sprint 2, task 4).

The interface these tests assume, in ``anser.stars``:

    figure_stars(edges: pa.Table) -> tuple[list[int], list[int]]

``edges`` is a figure_edge table (the SCHEMA from stellarium_parse). The
result is ``(hip, gaia)``: the distinct HIP numbers and Gaia DR3 source IDs
found in either end of any edge, as ints, sorted ascending. ``dso:`` ends are
skipped. Any other prefix raises ValueError, so nothing is dropped silently.

The sort matters beyond tidiness: these lists become TAP uploads, and the
cache key hashes the upload, so the same edges must give the same lists.
"""

from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from anser.stars import figure_stars
from anser.stellarium_parse import SCHEMA

# Real edges from Stellarium v26.3.
VULPECULA = ("CON modern Vul", "constellation", "hip:95771", "hip:98543")
# Engagement Ring: Polaris (HIP 11767) plus faint stars only Gaia has.
RING_MIXED = ("AST modern EnP", "asterism", "gaia_dr3:576361079000148608", "hip:11767")
RING_GAIA = ("AST modern EnP", "asterism", "gaia_dr3:576122313177788928", "gaia_dr3:576127054821713536")
# Shadow Cross: a line from a star to the Southern Pleiades cluster.
SHADOW_CROSS = ("AST modern ShC", "asterism", "dso:IC2602", "hip:54294")
# A 19-digit Gaia ID. As a string it sorts before "576...", as a number after.
QUM = ("AST modern QuM", "asterism", "gaia_dr3:1597549683164587008", "hip:77738")


def edges(*rows):
    """A figure_edge table from (figure_id, kind, star_a, star_b) tuples."""
    return pa.Table.from_pylist(
        [
            {"sky_culture": "modern", "figure_id": f, "kind": k, "star_a": a, "star_b": b}
            for f, k, a, b in rows
        ],
        schema=SCHEMA,
    )


def test_vulpecula_gives_two_hip_stars():
    # One edge, both ends HIP: Anser and 13 Vul.
    assert figure_stars(edges(VULPECULA)) == ([95771, 98543], [])


def test_gaia_ids_come_back_as_exact_ints():
    # Past 2**53, so a float anywhere on the way would change the last digits.
    hip, gaia = figure_stars(edges(RING_GAIA))
    assert gaia == [576122313177788928, 576127054821713536]
    assert all(type(g) is int for g in gaia)


def test_mixed_edge_splits_by_catalog():
    # One end Gaia, the other HIP: each lands in its own list.
    assert figure_stars(edges(RING_MIXED)) == ([11767], [576361079000148608])


def test_dso_end_is_skipped():
    # IC 2602 is a cluster, not a star (decision 4). Its edge's star end still counts.
    assert figure_stars(edges(SHADOW_CROSS)) == ([54294], [])


def test_star_shared_by_edges_is_listed_once():
    # RING_MIXED appears twice, so Polaris and its Gaia neighbour each turn up twice.
    hip, gaia = figure_stars(edges(RING_MIXED, RING_GAIA, VULPECULA, RING_MIXED))
    assert hip == [11767, 95771, 98543]
    assert len(gaia) == len(set(gaia))


def test_reads_both_ends_of_every_edge():
    # star_a and star_b are sorted as strings, so a star can sit in either column.
    hip, gaia = figure_stars(edges(SHADOW_CROSS, RING_MIXED))
    assert 54294 in hip  # a star_b
    assert 576361079000148608 in gaia  # a star_a
    assert 11767 in hip  # a star_b


def test_sorted_as_numbers_not_strings():
    # figure_edge sorts IDs as strings, where "1597..." < "5761...". The lists sort numerically.
    hip, gaia = figure_stars(edges(QUM, RING_MIXED, RING_GAIA))
    assert gaia == sorted(gaia)
    assert gaia[-1] == 1597549683164587008
    assert hip == [11767, 77738]


def test_same_edges_in_any_order_give_the_same_lists():
    # The lists become TAP uploads, so row order mustn't change the cache key.
    forward = figure_stars(edges(VULPECULA, RING_MIXED, QUM))
    backward = figure_stars(edges(QUM, RING_MIXED, VULPECULA))
    assert forward == backward


def test_unknown_prefix_raises():
    # A new catalog in figure_edge should be noticed, not silently dropped.
    with pytest.raises(ValueError, match="tyc"):
        figure_stars(edges(("AST modern X", "asterism", "hip:1", "tyc:1234-5678-1")))


def test_empty_table_gives_empty_lists():
    assert figure_stars(edges()) == ([], [])


# --- the real table: skips if sprint 1's build hasn't been run ---

REAL = Path(__file__).resolve().parents[1] / "data" / "cache" / "stellarium" / "v26.3" / "figure_edge.parquet"


@pytest.mark.skipif(not REAL.exists(), reason="run `uv run python -m anser.stellarium_parse` first")
def test_real_table_counts():
    # Checked against the archive on 28 November 2026: 912 HIP stars, 84 Gaia-native.
    hip, gaia = figure_stars(pq.read_table(REAL))
    assert len(hip) == 912
    assert len(gaia) == 84
    assert {91262, 97649, 102098} <= set(hip)  # the Summer Triangle
    assert {95771, 98543} <= set(hip)  # Vulpecula
