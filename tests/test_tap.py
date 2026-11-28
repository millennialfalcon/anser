"""Tests for the TAP query function and its cache.

The network is faked, so these run offline. One live test at the bottom hits
the Heidelberg mirror; it skips unless ANSER_LIVE=1 is set.

The interface these tests assume, in ``anser.tap``:

    url                  default TAP sync endpoint, /sync included (a module constant)
    cache_dir            default cache folder, under data/cache/
    TapError             raised when the service refuses a query
    tap_query(adql, upload=None, *, url=url) -> pa.Table
    cached_query(adql, upload=None, *, url=url, cache_dir=cache_dir,
                 force=False) -> pa.Table

An upload is a pyarrow table. It's sent as a VOTable under the name
``stars``, so the ADQL reads it as ``tap_upload.stars``. Not ``upload``:
TAP parameter names are case-insensitive, so a file part called "upload"
collides with the UPLOAD parameter itself (Heidelberg refuses it).
"""

import io
import os
import subprocess

import pyarrow as pa
import pytest
import requests
from astropy.io.votable import parse_single_table

from anser import tap

# What Heidelberg sends back for a small crossmatch. Vega has no Gaia match,
# so its source_id and magnitude are empty. Anser's source_id is past 2**53,
# where a float would lose digits.
CSV_BODY = (
    b"hip,source_id,phot_g_mean_mag\n"
    b"95771,2022881668925464320,3.7411165\n"
    b"91262,,\n"
)

# The shape of a TAP error: HTTP 400 with a VOTable whose INFO says why.
ERROR_BODY = b"""<?xml version="1.0" encoding="utf-8"?>
<VOTABLE version="1.4" xmlns="http://www.ivoa.net/xml/VOTable/v1.3">
<RESOURCE type="results">
<INFO name="QUERY_STATUS" value="ERROR">Incorrect ADQL query: Encountered "found".</INFO>
</RESOURCE>
</VOTABLE>
"""

HIP_UPLOAD = pa.table({"hip": pa.array([95771, 91262], pa.int64())})


class FakeResponse:
    def __init__(self, content=CSV_BODY, status_code=200):
        self.content = content
        self.text = content.decode()
        self.status_code = status_code
        self.ok = status_code < 400  # matches requests.Response.ok
        self.reason = "OK" if self.ok else "Bad Request"
        self.headers = {"Content-Type": "text/csv" if self.ok else "application/xml"}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error")


@pytest.fixture
def calls(monkeypatch):
    """Swap requests.post for a fake that records each call and returns CSV_BODY."""
    seen = []

    def fake_post(url, data=None, files=None, timeout=None):
        seen.append({"url": url, "data": data, "files": files, "timeout": timeout})
        return FakeResponse()

    monkeypatch.setattr(tap.requests, "post", fake_post)
    return seen


def sent_bytes(files):
    """The upload's bytes, whichever form requests was handed (bytes, file, or tuple)."""
    value = files["stars"]
    if isinstance(value, tuple):
        value = value[1]
    if hasattr(value, "read"):
        value = value.read()
    return value


# --- tap_query: one synchronous TAP request ---


def test_posts_to_the_url_as_given(calls):
    # url is the full sync endpoint; nothing gets appended.
    tap.tap_query("SELECT 1", url="https://example.org/tap/sync")
    assert calls[0]["url"] == "https://example.org/tap/sync"


def test_default_url_is_heidelbergs_sync_endpoint(calls):
    # Decision 8: Heidelberg hosts both Gaia DR3 and HIP2.
    tap.tap_query("SELECT 1")
    assert calls[0]["url"] == "https://gaia.ari.uni-heidelberg.de/tap/sync"


def test_sends_the_standard_tap_parameters(calls):
    # REQUEST, LANG and FORMAT are fixed by the TAP standard; QUERY is the ADQL.
    tap.tap_query("SELECT TOP 1 hip FROM hipparcos", url="https://example.org/tap/sync")
    data = calls[0]["data"]
    assert data["REQUEST"] == "doQuery"
    assert data["LANG"] == "ADQL"
    assert data["FORMAT"] == "csv"
    assert data["QUERY"] == "SELECT TOP 1 hip FROM hipparcos"


def test_no_upload_sends_no_upload_parameter(calls):
    tap.tap_query("SELECT 1", url="https://example.org/tap/sync")
    assert "UPLOAD" not in calls[0]["data"]
    assert not calls[0]["files"]


def test_sets_a_timeout(calls):
    # requests waits forever without one, and ESA has bad days.
    tap.tap_query("SELECT 1", url="https://example.org/tap/sync")
    assert calls[0]["timeout"] is not None


def test_upload_is_named_and_sent_as_votable(calls):
    # UPLOAD maps a table name to a multipart field: name,param:field.
    tap.tap_query("SELECT * FROM tap_upload.stars", HIP_UPLOAD, url="https://example.org/tap/sync")
    assert calls[0]["data"]["UPLOAD"] == "stars,param:stars"
    table = parse_single_table(io.BytesIO(sent_bytes(calls[0]["files"]))).to_table()
    assert list(table["hip"]) == [95771, 91262]


def test_returns_an_arrow_table(calls):
    result = tap.tap_query("SELECT 1", url="https://example.org/tap/sync")
    assert isinstance(result, pa.Table)
    assert result.column_names == ["hip", "source_id", "phot_g_mean_mag"]
    assert result.num_rows == 2


def test_big_gaia_ids_survive_exactly(calls):
    # Gaia source IDs need int64. Read as float, the last digits would change.
    result = tap.tap_query("SELECT 1", url="https://example.org/tap/sync")
    assert result.schema.field("source_id").type == pa.int64()
    assert result["source_id"][0].as_py() == 2022881668925464320


def test_empty_cells_come_back_null(calls):
    # Vega has no Gaia match: empty in the CSV, null in the table, not 0 or NaN.
    result = tap.tap_query("SELECT 1", url="https://example.org/tap/sync")
    assert result["source_id"][1].as_py() is None
    assert result["phot_g_mean_mag"][1].as_py() is None


def test_refused_query_raises_with_the_archives_reason(monkeypatch):
    # A bare "400 error" is useless. The service says why in the VOTable; pass it on.
    monkeypatch.setattr(
        tap.requests,
        "post",
        lambda url, data=None, files=None, timeout=None: FakeResponse(ERROR_BODY, 400),
    )
    with pytest.raises(tap.TapError, match="Encountered"):
        tap.tap_query("SELECT x AS found FROM t", url="https://example.org/tap/sync")


# --- cached_query: same query, same upload -> read from disk, no network ---


def test_first_call_queries_and_writes_parquet(tmp_path, calls):
    result = tap.cached_query("SELECT 1", cache_dir=tmp_path, url="https://example.org/tap/sync")
    assert len(calls) == 1
    assert len(list(tmp_path.glob("*.parquet"))) == 1
    assert result.num_rows == 2


def test_second_call_reads_the_cache(tmp_path, calls):
    first = tap.cached_query("SELECT 1", cache_dir=tmp_path, url="https://example.org/tap/sync")
    second = tap.cached_query("SELECT 1", cache_dir=tmp_path, url="https://example.org/tap/sync")
    assert len(calls) == 1
    assert second.equals(first)


def test_cached_table_keeps_int64_ids(tmp_path, calls):
    # The round trip through Parquet must not turn IDs into floats.
    tap.cached_query("SELECT 1", cache_dir=tmp_path, url="https://example.org/tap/sync")
    again = tap.cached_query("SELECT 1", cache_dir=tmp_path, url="https://example.org/tap/sync")
    assert again["source_id"][0].as_py() == 2022881668925464320


def test_different_query_misses_the_cache(tmp_path, calls):
    tap.cached_query("SELECT 1", cache_dir=tmp_path, url="https://example.org/tap/sync")
    tap.cached_query("SELECT 2", cache_dir=tmp_path, url="https://example.org/tap/sync")
    assert len(calls) == 2


def test_different_upload_misses_the_cache(tmp_path, calls):
    other = pa.table({"hip": pa.array([95771], pa.int64())})
    q = "SELECT * FROM tap_upload.stars"
    tap.cached_query(q, HIP_UPLOAD, cache_dir=tmp_path, url="https://example.org/tap/sync")
    tap.cached_query(q, other, cache_dir=tmp_path, url="https://example.org/tap/sync")
    assert len(calls) == 2


def test_same_upload_hits_the_cache(tmp_path, calls):
    # Two tables with equal contents are the same upload, even as separate objects.
    q = "SELECT * FROM tap_upload.stars"
    copy = pa.table({"hip": pa.array([95771, 91262], pa.int64())})
    tap.cached_query(q, HIP_UPLOAD, cache_dir=tmp_path, url="https://example.org/tap/sync")
    tap.cached_query(q, copy, cache_dir=tmp_path, url="https://example.org/tap/sync")
    assert len(calls) == 1


def test_mirror_shares_the_cache(tmp_path, calls):
    # Decision 8: the key leaves out the URL, so ESA and Heidelberg fill the same file.
    tap.cached_query("SELECT 1", cache_dir=tmp_path, url="https://gea.esac.esa.int/tap-server/tap/sync")
    tap.cached_query("SELECT 1", cache_dir=tmp_path, url="https://gaia.ari.uni-heidelberg.de/tap/sync")
    assert len(calls) == 1


def test_force_requeries(tmp_path, calls):
    tap.cached_query("SELECT 1", cache_dir=tmp_path, url="https://example.org/tap/sync")
    tap.cached_query("SELECT 1", cache_dir=tmp_path, url="https://example.org/tap/sync", force=True)
    assert len(calls) == 2


def test_refused_query_caches_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(
        tap.requests,
        "post",
        lambda url, data=None, files=None, timeout=None: FakeResponse(ERROR_BODY, 400),
    )
    with pytest.raises(tap.TapError):
        tap.cached_query("SELECT bad", cache_dir=tmp_path, url="https://example.org/tap/sync")
    assert list(tmp_path.iterdir()) == []


def test_crash_before_rename_leaves_no_cache_file(tmp_path, calls, monkeypatch):
    # Same .part-then-rename rule as the Stellarium fetch: no half file the cache would trust.
    def crash(self, other):
        raise OSError("simulated crash mid-save")

    monkeypatch.setattr(tap.Path, "replace", crash)
    with pytest.raises(OSError):
        tap.cached_query("SELECT 1", cache_dir=tmp_path, url="https://example.org/tap/sync")
    assert list(tmp_path.glob("*.parquet")) == []


def test_default_cache_dir_is_gitignored():
    rel = tap.cache_dir.relative_to(tap.root) / "example.parquet"
    result = subprocess.run(
        ["git", "check-ignore", "--quiet", "--no-index", str(rel)],
        cwd=tap.root,
    )
    assert result.returncode == 0, f"{rel} would be committed"


# --- live: one real query, opt-in ---


@pytest.mark.skipif(not os.environ.get("ANSER_LIVE"), reason="set ANSER_LIVE=1 to hit the network")
def test_live_vega_from_heidelberg():
    # Heidelberg's `hipparcos` table is HIP2. Vega is HIP 91262, RA about 279.23 degrees.
    result = tap.tap_query(
        "SELECT hip, ra FROM hipparcos WHERE hip = 91262",
        url="https://gaia.ari.uni-heidelberg.de/tap/sync",
    )
    assert result["hip"].to_pylist() == [91262]
    assert result["ra"][0].as_py() == pytest.approx(279.234, abs=0.001)
