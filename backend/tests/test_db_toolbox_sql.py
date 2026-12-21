"""
The eight statements of the analytics catalog (mcp-toolbox/tools.yaml), run
for real as agent_reader on a scratch database with the synthetic seed,
the way the api runs them when Toolbox is off: the statement as written,
values bound by the driver (pyformat), the read-only executor. Toolbox runs
the same text with the same values as a prepared statement.

Expected numbers are the known answers listed at the top of
evals/fixtures/synthetic_seed.sql. Also checks that
deploy/gcp/tools.cloudsql.yaml holds exactly the same tools.

Needs TEST_DATABASE_URL (PostGIS superuser URL); skipped when unset, except
the file comparison, which needs no database.
"""

import os
from pathlib import Path

import psycopg2
import pytest
import yaml

from eo_brain.agent.sql_exec import QueryError, ReadOnlyExecutor
from eo_brain.agent.toolbox_client import (
    CATALOG_QUERIES,
    AnalyticsCatalog,
    bind_arguments,
    load_catalog,
    parse_catalog,
    pyformat,
)
from evals.db import create_scratch_db, drop_scratch_db

ADMIN_URL = os.environ.get("TEST_DATABASE_URL", "").strip()
REPO = Path(__file__).resolve().parents[2]
LOCAL_FILE = REPO / "mcp-toolbox" / "tools.yaml"
CLOUD_FILE = REPO / "deploy" / "gcp" / "tools.cloudsql.yaml"
CATALOG = load_catalog(LOCAL_FILE)



def db_test(fn):
    """Marks a test that needs PostGIS (the file comparison below does not)."""
    fn = pytest.mark.skipif(not ADMIN_URL, reason="TEST_DATABASE_URL not set (PostGIS superuser URL)")(fn)
    return pytest.mark.db(fn)


def job(n: int) -> str:
    return f"00000000-0000-4000-a000-{n:012d}"


# -- The Cloud SQL copy (no database needed) --

def test_cloud_sql_catalog_has_exactly_the_same_tools_and_toolsets():
    local, cloud = parse_catalog(LOCAL_FILE.read_text()), parse_catalog(CLOUD_FILE.read_text())
    assert list(cloud) == list(local) == list(CATALOG_QUERIES)
    for name in local:
        assert cloud[name] == local[name], name  # description, parameters, statement, source name

    def rest(path, kinds):
        return [d for d in yaml.safe_load_all(path.read_text()) if d and d["kind"] in kinds]

    assert rest(CLOUD_FILE, {"tool", "toolset"}) == rest(LOCAL_FILE, {"tool", "toolset"})  # annotations too
    [source] = rest(CLOUD_FILE, {"source"})
    assert source == {
        "kind": "source", "name": "eo-postgis-ro", "type": "cloud-sql-postgres",
        "project": "${GCP_PROJECT}", "region": "${CLOUD_SQL_REGION}", "instance": "${CLOUD_SQL_INSTANCE}",
        "database": "${AGENT_DB_NAME:eo_brain}", "user": "${AGENT_DB_IAM_USER}",
        "ipType": "private", "readOnly": True,
    }
    assert "password" not in source  # IAM database authentication


# -- On PostGIS --

@pytest.fixture(scope="module")
def scratch():
    db = create_scratch_db(ADMIN_URL, prefix="agent_toolbox")
    yield db
    drop_scratch_db(ADMIN_URL, db)


@pytest.fixture(scope="module")
def catalog(scratch):
    return AnalyticsCatalog(CATALOG, executor=ReadOnlyExecutor(scratch.agent_dsn))


def rows(catalog, name, **args):
    result = catalog.run(name, args)
    assert result.source == "data_agent_sql" and not result.truncated and result.omitted_columns == []
    return [dict(zip(result.columns, r)) for r in result.rows]


def one(catalog, name, **args):
    [row] = rows(catalog, name, **args)
    return row


SCALAR_TYPES = {"text", "varchar", "bool", "int2", "int4", "int8", "float4", "float8", "numeric"}

EXAMPLES = {
    "list_recent_analyses": {},
    "get_analysis_details": {"analysis_id": job(2)},
    "get_index_area_above_threshold": {"analysis_id": job(4), "threshold": 0.65},
    "get_index_area_in_range": {"analysis_id": job(8), "value_from": 0.2, "value_to": 0.5},
    "get_severity_class_areas": {"analysis_id": job(3)},
    "get_mapped_zones_summary": {"analysis_id": job(2)},
    "get_top_alert_zones": {"analysis_id": job(1)},
    "compare_analyses_in_area": {"analysis_id_a": job(1), "analysis_id_b": job(2)},
}


@db_test
@pytest.mark.parametrize("name", CATALOG_QUERIES)
def test_every_statement_runs_as_agent_reader_and_returns_only_scalars(scratch, name):
    tool = CATALOG[name]
    conn = psycopg2.connect(scratch.agent_dsn, connect_timeout=5)
    try:
        conn.set_session(readonly=True)
        with conn.cursor() as cur:
            cur.execute("SELECT current_user, current_setting('transaction_read_only')")
            assert cur.fetchone() == ("agent_reader", "on")
            cur.execute(pyformat(tool), bind_arguments(tool, EXAMPLES[name]))
            types = [d.type_code for d in cur.description]
            assert cur.fetchall(), name
            cur.execute("SELECT oid::int, typname FROM pg_type WHERE oid = ANY(%s)", (types,))
            names = dict(cur.fetchall())
    finally:
        conn.rollback()
        conn.close()
    returned = {names[t] for t in types}
    assert returned <= SCALAR_TYPES, (name, returned)  # no geometry, geography, uuid, timestamp, json


@db_test
def test_list_recent_analyses_filters_and_caps(catalog):
    latest = rows(catalog, "list_recent_analyses")
    assert len(latest) == 10  # the default limit; the seed has 11
    assert latest[0]["analysis_id"] == job(6) and latest[0]["status"] == "pending"
    assert "footprint" not in latest[0]
    ndvi = rows(catalog, "list_recent_analyses", algorithm="NDVI", location_pattern="sample",
                status="completed", limit_rows=100)
    assert [r["analysis_id"] for r in ndvi] == [job(8), job(7)]
    assert [r["analysis_id"] for r in rows(catalog, "list_recent_analyses", status="failed")] == [job(5)]
    assert rows(catalog, "list_recent_analyses", location_pattern="Atlantis") == []
    assert len(rows(catalog, "list_recent_analyses", limit_rows=-5)) == 1  # at least one row asked for


@db_test
def test_a_limit_above_100_is_capped_by_the_statement(scratch):
    tool = CATALOG["list_recent_analyses"]
    params = {"algorithm": "", "location_pattern": "", "status": "", "limit_rows": 10_000}
    result = ReadOnlyExecutor(scratch.agent_dsn, max_rows=1000).execute(pyformat(tool), params)
    assert result.row_count == 11 and not result.truncated  # every analysis, LEAST(.., 100) holds


@db_test
def test_get_analysis_details(catalog):
    row = one(catalog, "get_analysis_details", analysis_id=job(2).upper())  # ids match case-insensitively
    assert (row["status"], row["coverage_pct"], row["scenes_used"], row["acquisition_days"]) == (
        "completed", 100.0, 5, 5)
    assert (row["min_zone_area_m2"], row["small_patches_left_out"], row["small_patches_area_ha"]) == (400.0, 76, 1.52)
    assert (row["west"], row["south"], row["east"], row["north"]) == (11.02, 44.02, 11.12, 44.12)
    assert row["value_mean"] is None  # flood has no index statistics
    assert rows(catalog, "get_analysis_details", analysis_id="00000000-0000-4000-a000-000000000099") == []
    assert rows(catalog, "get_analysis_details", analysis_id="not-a-uuid") == []  # compared as text, no error


@db_test
def test_area_above_threshold_known_answers(catalog):
    for n, threshold, area, pct in [(4, 0.65, 554.32, 15.0), (7, 0.65, 4786.44, 55.0), (9, 0, 2506.00, 30.0),
                                    (10, 0, 2579.76, 34.0)]:
        row = one(catalog, "get_index_area_above_threshold", analysis_id=job(n), threshold=threshold)
        assert row["area_ha"] == pytest.approx(area, abs=0.005), n
        assert row["pct_of_covered_area"] == pytest.approx(pct, abs=0.05), n
        assert row["threshold"] == threshold and row["distribution_recorded"] is True
    low = one(catalog, "get_index_area_above_threshold", analysis_id=job(4), threshold=0.65)
    assert (low["coverage_pct"], low["low_coverage"]) == (41.5, True)


@db_test
def test_zero_is_zero_and_missing_is_null(catalog):
    none_reached = one(catalog, "get_index_area_above_threshold", analysis_id=job(8), threshold=0.99)
    assert (none_reached["area_ha"], none_reached["pct_of_covered_area"], none_reached["distribution_recorded"]) == (
        0.0, 0.0, True)
    for n in (11, 2):  # ndwi without a recorded distribution; a flood analysis
        missing = one(catalog, "get_index_area_above_threshold", analysis_id=job(n), threshold=0)
        assert (missing["area_ha"], missing["area_km2"], missing["pct_of_covered_area"]) == (None, None, None)
        assert missing["distribution_recorded"] is False
    empty_range = one(catalog, "get_index_area_in_range", analysis_id=job(8), value_from=0.9, value_to=0.95)
    assert empty_range["area_ha"] == 0.0
    assert one(catalog, "get_index_area_in_range", analysis_id=job(11), value_from=0, value_to=1)["area_ha"] is None


@db_test
def test_area_in_range_known_answer_and_resolution(catalog):
    row = one(catalog, "get_index_area_in_range", analysis_id=job(8), value_from=0.2, value_to=0.5)
    assert row["area_ha"] == pytest.approx(3962.52, abs=0.005)
    rounded = one(catalog, "get_index_area_in_range", analysis_id=job(8), value_from=0.2049, value_to=0.4951)
    assert (rounded["value_from"], rounded["value_to"]) == (0.2, 0.5) and rounded["area_ha"] == row["area_ha"]


@db_test
def test_severity_class_areas(catalog):
    flood = {r["severity_label"]: r for r in rows(catalog, "get_severity_class_areas", analysis_id=job(2))}
    assert {k: v["area_ha_incl_small_patches"] for k, v in flood.items()} == {
        "none": 8863.18, "watch": 0.52, "suspect": 4.86, "alert": 12.64}
    assert all(v["areas_recorded"] and v["quadrant_label"] is None for v in flood.values())
    lisa = rows(catalog, "get_severity_class_areas", analysis_id=job(3))
    by = {(r["severity_label"], r["quadrant_label"]): r for r in lisa if r["severity"] > 0}
    assert by[("alert", "HL")]["area_ha_incl_small_patches"] == 6.4
    assert by[("suspect", "HL")]["area_ha_incl_small_patches"] == 0.0  # a class with no pixel is 0, not missing
    assert by[("alert", "HL")]["pct_of_vegetated_area_incl_small_patches"] == pytest.approx(0.1141, abs=1e-4)
    [old] = rows(catalog, "get_severity_class_areas", analysis_id=job(1))  # run before class areas were recorded
    assert old["areas_recorded"] is False and old["area_ha_incl_small_patches"] is None


@db_test
def test_mapped_zones_are_a_count_apart_from_the_class_areas(catalog):
    flood = rows(catalog, "get_mapped_zones_summary", analysis_id=job(2))
    assert [(r["severity_label"], r["mapped_zones"], r["mapped_zones_area_ha"]) for r in flood] == [
        ("alert", 1, 12.0), ("suspect", 2, 4.5), ("watch", 0, 0.0)]
    assert {(r["min_zone_area_m2"], r["small_patches_left_out"], r["zone_limit_reached"]) for r in flood} == {
        (400.0, 76, False)}
    assert {r["small_patches_left_out"] for r in rows(catalog, "get_mapped_zones_summary", analysis_id=job(3))} == {131}
    assert rows(catalog, "get_mapped_zones_summary", analysis_id=job(4)) == []  # ndvi has no zones
    assert rows(catalog, "get_mapped_zones_summary", analysis_id=job(6)) == []  # pending


@db_test
def test_top_alert_zones(catalog):
    top = rows(catalog, "get_top_alert_zones", analysis_id=job(1), limit_rows=2)
    assert [(r["feature_id"], r["area_ha"]) for r in top] == [(1, 5.0), (3, 4.0)]
    assert set(top[0]) >= {"centroid_lon", "centroid_lat", "perimeter_m"} and "geometry" not in top[0]
    alert = rows(catalog, "get_top_alert_zones", analysis_id=job(1), severity_label="ALERT")
    assert [r["feature_id"] for r in alert] == [1, 2] and {r["severity_label"] for r in alert} == {"alert"}
    assert len(rows(catalog, "get_top_alert_zones", analysis_id=job(1))) == 4  # default limit 5, 4 zones


@db_test
def test_compare_analyses_in_area(catalog):
    same_place = one(catalog, "compare_analyses_in_area", analysis_id_a=job(7), analysis_id_b=job(8))
    assert same_place["areas_overlap"] is True and same_place["overlap_area_ha"] > 0
    assert (same_place["window_start_a"], same_place["window_start_b"]) == ("2025-06-01", "2025-12-01")
    assert (same_place["value_mean_a"], same_place["value_mean_b"]) == (0.6107, 0.4119)
    assert (same_place["mapped_zones_a"], same_place["class_area_ha_incl_small_patches_a"]) == (None, None)
    floods = one(catalog, "compare_analyses_in_area", analysis_id_a=job(1), analysis_id_b=job(2))
    assert (floods["mapped_zones_a"], floods["mapped_zones_b"]) == (4, 3)
    assert floods["class_area_ha_incl_small_patches_a"] is None  # not recorded for the older run
    assert floods["class_area_ha_incl_small_patches_b"] == pytest.approx(18.02)
    apart = one(catalog, "compare_analyses_in_area", analysis_id_a=job(11), analysis_id_b=job(1))
    assert (apart["areas_overlap"], apart["overlap_area_ha"]) == (False, 0.0)
    assert rows(catalog, "compare_analyses_in_area", analysis_id_a=job(1), analysis_id_b=job(99)) == []


@db_test
def test_the_role_still_cannot_read_outside_the_views(scratch):
    with pytest.raises(QueryError, match="permission denied"):
        ReadOnlyExecutor(scratch.agent_dsn).execute("SELECT id FROM public.jobs WHERE id::text = %(x)s",
                                                     {"x": job(1)})
