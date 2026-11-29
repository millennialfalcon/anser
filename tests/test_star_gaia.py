"""Tests for building the star_gaia table (sprint 2, task 5).

The archive is faked, so these run offline. One live test at the bottom hits
Heidelberg; it skips unless ANSER_LIVE=1 is set.

The interface these tests assume, in ``anser.stars``:

    gaia_table(hip: list[int], gaia: list[int]) -> pa.Table

It sends up to two queries through ``cached_query``, imported into
``anser.stars`` by name (``from anser.tap import cached_query``) so the tests
can swap it out:

1. The HIP numbers, uploaded as one int64 column named ``hip``, joined to
   ``gaiadr3.hipparcos2_best_neighbour`` and then ``gaiadr3.gaia_source``.
   Returns ``hip`` plus the Gaia columns, for matched stars only.
2. The Gaia-native IDs, uploaded as one int64 column named ``source_id``,
   joined to ``gaiadr3.gaia_source``. Returns the Gaia columns (no ``hip``).

An empty list sends no query. The result has the columns in COLUMNS, in that
order, one row per source_id, sorted by source_id.
"""

import os

import pyarrow as pa
import pytest

from anser import stars, tap

COLUMNS = [
    "source_id", "hip", "ra", "dec", "ref_epoch", "parallax", "parallax_error",
    "pmra", "pmdec", "phot_g_mean_mag", "bp_rp", "ruwe",
]
GAIA = COLUMNS[:1] + COLUMNS[2:]  # what the native query returns: no hip

# Rows as the archive would return them. Anser's values are close to real; the rest are stand-ins.
ANSER = dict(hip=95771, source_id=2022881668925464320, ra=292.1765, dec=24.6649, ref_epoch=2016.0,
             parallax=11.224, parallax_error=0.113, pmra=-126.3, pmdec=-107.6,
             phot_g_mean_mag=3.741, bp_rp=1.880, ruwe=3.311)
# HIP 18505 (Camelopardalis) is the same star as this Gaia-native ID (asterism TA1).
CAM = dict(hip=18505, source_id=475117464201957888, ra=59.36, dec=63.07, ref_epoch=2016.0,
           parallax=4.0, parallax_error=0.05, pmra=-2.1, pmdec=-6.3,
           phot_g_mean_mag=4.933, bp_rp=0.30, ruwe=1.2)
# A faint Engagement Ring star, only in Gaia.
RING = dict(source_id=576122313177788928, ra=37.9, dec=89.1, ref_epoch=2016.0,
            parallax=2.0, parallax_error=0.02, pmra=5.0, pmdec=-1.0,
            phot_g_mean_mag=11.2, bp_rp=0.9, ruwe=1.0)

HIP_ROWS = [ANSER, CAM]  # best-neighbour matches; Vega (91262) has none
NATIVE_ROWS = [{k: v for k, v in CAM.items() if k != "hip"}, RING]


def archive_result(rows, columns):
    """What cached_query hands back. Zero rows comes back null-typed, like a header-only CSV."""
    if not rows:
        return pa.table({c: pa.nulls(0) for c in columns})
    return pa.Table.from_pylist([{c: r[c] for c in columns} for r in rows])


@pytest.fixture
def calls(monkeypatch):
    """Swap stars.cached_query for a fake that joins the upload against the rows above."""
    seen = []

    def fake_cached_query(adql, upload=None, **kwargs):
        seen.append({"adql": adql, "upload": upload})
        if upload.column_names == ["hip"]:
            wanted = set(upload["hip"].to_pylist())
            return archive_result([r for r in HIP_ROWS if r["hip"] in wanted], ["hip"] + GAIA)
        if upload.column_names == ["source_id"]:
            wanted = set(upload["source_id"].to_pylist())
            return archive_result([r for r in NATIVE_ROWS if r["source_id"] in wanted], GAIA)
        raise AssertionError(f"unexpected upload columns {upload.column_names}")

    def no_network(*args, **kwargs):
        raise AssertionError("went to the network; queries should go through cached_query")

    monkeypatch.setattr(stars, "cached_query", fake_cached_query)
    monkeypatch.setattr(tap.requests, "post", no_network)
    return seen


def upload_with(calls, column):
    return next(c["upload"] for c in calls if c["upload"].column_names == [column])


# --- the uploads ---


def test_sends_one_query_per_catalog(calls):
    stars.gaia_table([95771, 91262], [576122313177788928])
    assert len(calls) == 2


def test_hip_upload_is_one_int64_column(calls):
    # The ADQL joins on tap_upload.stars.hip, so the name and type matter.
    stars.gaia_table([91262, 95771], [])
    upload = upload_with(calls, "hip")
    assert upload.schema.field("hip").type == pa.int64()
    assert upload["hip"].to_pylist() == [91262, 95771]


def test_gaia_upload_is_one_int64_column(calls):
    stars.gaia_table([], [576122313177788928])
    upload = upload_with(calls, "source_id")
    assert upload.schema.field("source_id").type == pa.int64()
    assert upload["source_id"].to_pylist() == [576122313177788928]


def test_empty_gaia_list_sends_only_the_hip_query(calls):
    # An empty upload is pointless at best and an error at worst.
    stars.gaia_table([95771], [])
    assert [c["upload"].column_names for c in calls] == [["hip"]]


def test_empty_lists_send_nothing(calls):
    result = stars.gaia_table([], [])
    assert calls == []
    assert result.num_rows == 0
    assert result.column_names == COLUMNS


# --- the table ---


def test_columns_in_order(calls):
    result = stars.gaia_table([95771], [576122313177788928])
    assert result.column_names == COLUMNS


def test_column_types(calls):
    # IDs are int64; everything measured is a float.
    result = stars.gaia_table([95771], [576122313177788928])
    assert result.schema.field("source_id").type == pa.int64()
    assert result.schema.field("hip").type == pa.int64()
    for name in COLUMNS[2:]:
        assert result.schema.field(name).type == pa.float64(), name


def test_types_hold_when_the_archive_returns_nothing(calls):
    # Vega alone has no match, so the archive sends a header-only CSV: every column
    # null-typed. The table still has to come out int64 and float64.
    result = stars.gaia_table([91262], [])
    assert result.num_rows == 0
    assert result.schema.field("source_id").type == pa.int64()
    assert result.schema.field("ra").type == pa.float64()


def test_unmatched_hip_star_is_absent(calls):
    # Vega has no best neighbour, so it gets no Gaia row. It falls back to HIP2 later.
    result = stars.gaia_table([95771, 91262], [])
    assert result["hip"].to_pylist() == [95771]


def test_matched_star_keeps_its_hip_number(calls):
    result = stars.gaia_table([95771], [])
    row = result.to_pylist()[0]
    assert row["source_id"] == 2022881668925464320
    assert row["hip"] == 95771


def test_native_star_has_null_hip(calls):
    result = stars.gaia_table([], [576122313177788928])
    assert result["hip"].to_pylist() == [None]


def test_star_named_both_ways_is_one_row(calls):
    # HIP 18505 and gaia_dr3:475117464201957888 are the same star. Both queries return
    # it; the table keeps one row, with the HIP number filled in.
    result = stars.gaia_table([18505], [475117464201957888])
    assert result.num_rows == 1
    assert result.to_pylist()[0]["hip"] == 18505


def test_sorted_by_source_id(calls):
    # Deterministic output, and Gaia IDs sort by region of sky.
    result = stars.gaia_table([95771, 18505], [576122313177788928, 475117464201957888])
    ids = result["source_id"].to_pylist()
    assert ids == sorted(ids)
    assert len(ids) == 3


# --- live: the real joins, opt-in ---


@pytest.mark.skipif(not os.environ.get("ANSER_LIVE"), reason="set ANSER_LIVE=1 to hit the network")
def test_live_crossmatch():
    # Anser matches; Vega doesn't; HIP 18505 and its Gaia-native twin merge; a Ring star is native.
    result = stars.gaia_table([95771, 91262, 18505], [475117464201957888, 576122313177788928])
    rows = {r["source_id"]: r for r in result.to_pylist()}
    assert set(rows) == {2022881668925464320, 475117464201957888, 576122313177788928}
    assert rows[2022881668925464320]["hip"] == 95771
    assert rows[475117464201957888]["hip"] == 18505
    assert rows[576122313177788928]["hip"] is None
    assert rows[2022881668925464320]["ra"] == pytest.approx(292.18, abs=0.01)
    assert {r["ref_epoch"] for r in rows.values()} == {2016.0}
