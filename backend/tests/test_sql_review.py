"""
Tests for eo_brain.agent.sql_review: each check on realistic SQL, and every
gold query of the SQL eval dataset. No database, no network.
"""

from pathlib import Path

import pytest
import yaml

from eo_brain.agent.sql_review import review

CASES = [
    case
    for path in sorted((Path(__file__).resolve().parents[1] / "evals").glob("sql_cases.*.yaml"))
    for case in yaml.safe_load(path.read_text(encoding="utf-8"))["cases"]
]
GOLD = {c["id"]: c["expect"]["gold_sql"] for c in CASES if c["expect"]["type"] == "sql_result"}

BLOCKING = {"fan_out", "exact_place", "day_cut_off"}


def codes(sql):
    findings = review(sql)
    assert all(f.blocking == (f.code in BLOCKING) and f.message for f in findings)
    return [f.code for f in findings]


@pytest.mark.parametrize("case_id", GOLD)
def test_no_gold_query_is_sent_back_for_good(case_id):
    assert not BLOCKING & set(codes(GOLD[case_id]))


# ---------------------------------------------------------------- fan_out

@pytest.mark.parametrize("sql", [
    # zones and class areas joined on the analysis: both sides hold several rows of it
    "SELECT count(f.feature_id) AS mapped_zones, sum(s.area_ha) AS area_ha, min(a.min_zone_area_m2) AS "
    "min_zone_area_m2, min(a.small_patches_left_out) AS small_patches_left_out FROM agent.analyses a "
    "JOIN agent.alert_areas f ON f.analysis_id = a.analysis_id "
    "JOIN agent.severity_areas s ON s.analysis_id = a.analysis_id LIMIT 1",
    # the same view twice
    "SELECT sum(h.area_ha) AS hl, sum(l.area_ha) AS lh FROM agent.severity_areas h "
    "JOIN agent.severity_areas l ON l.analysis_id = h.analysis_id LIMIT 1",
    # through CTEs that still hold many rows per analysis
    "WITH s AS (SELECT analysis_id, area_ha FROM agent.severity_areas), "
    "d AS (SELECT analysis_id, area_ha FROM agent.index_value_distribution) "
    "SELECT sum(s.area_ha) AS a, sum(d.area_ha) AS b FROM s JOIN d ON d.analysis_id = s.analysis_id LIMIT 1",
    # a derived table that joined them, summed outside
    "SELECT sum(j.area_ha) AS a FROM (SELECT s.area_ha FROM agent.severity_areas s JOIN "
    "agent.analysis_severity_summary m ON m.analysis_id = s.analysis_id) j LIMIT 1",
    # inside one branch of a UNION
    "SELECT analysis_id FROM agent.analyses UNION SELECT s.analysis_id FROM agent.severity_areas s "
    "JOIN agent.alert_areas f ON f.analysis_id = s.analysis_id GROUP BY s.analysis_id "
    "HAVING sum(s.area_ha) > 1 LIMIT 10",
])
def test_fan_out(sql):
    assert "fan_out" in codes(sql)


@pytest.mark.parametrize("sql", [
    # each measure in its own subquery
    "SELECT a.analysis_id, (SELECT sum(s.area_ha) FROM agent.severity_areas s WHERE s.analysis_id = "
    "a.analysis_id) AS area_ha, (SELECT sum(d.area_ha) FROM agent.index_value_distribution d WHERE "
    "d.analysis_id = a.analysis_id) AS d_ha FROM agent.analyses a LIMIT 5",
    # one side was collapsed first
    "WITH z AS (SELECT analysis_id, count(*) AS n FROM agent.alert_areas GROUP BY analysis_id) "
    "SELECT z.analysis_id, sum(s.area_ha) AS ha FROM z JOIN agent.severity_areas s "
    "ON s.analysis_id = z.analysis_id GROUP BY z.analysis_id LIMIT 5",
    # no aggregate: nothing to inflate
    "SELECT s.severity_label, f.feature_id FROM agent.severity_areas s JOIN agent.alert_areas f "
    "ON f.analysis_id = s.analysis_id LIMIT 5",
    # min and distinct counts are not changed by repeated rows
    "SELECT count(DISTINCT s.analysis_id) AS n, max(f.area_ha) AS largest FROM agent.severity_areas s "
    "JOIN agent.alert_areas f ON f.analysis_id = s.analysis_id LIMIT 5",
    # a many-rows view only filters, in WHERE
    "SELECT count(*) AS n FROM agent.severity_areas s WHERE s.analysis_id IN "
    "(SELECT analysis_id FROM agent.alert_areas) LIMIT 1",
])
def test_no_fan_out(sql):
    assert "fan_out" not in codes(sql)


# ---------------------------------------------------------------- exact_place

@pytest.mark.parametrize("condition", [
    "location_name = 'Valencia'",
    "'Valencia' = a.location_name",
    "a.location_name ILIKE 'valencia'",
    "a.location_name LIKE 'Valencia%'",
    "a.location_name ILIKE '%valencia'",
    "a.location_name IN ('Valencia', 'Pisa')",
])
def test_exact_place(condition):
    assert codes(f"SELECT a.analysis_id FROM agent.analyses a WHERE {condition} LIMIT 5") == ["exact_place"]


@pytest.mark.parametrize("condition", [
    "a.location_name ILIKE '%valencia%'",
    "a.location_name NOT ILIKE '%valencia%'",
    "a.location_name IS NOT NULL",
    "a.status = 'completed'",
    "a.location_name IN (SELECT location_name FROM agent.alert_areas)",
])
def test_a_place_filter_that_matches_parts_of_the_name_passes(condition):
    assert codes(f"SELECT a.analysis_id FROM agent.analyses a WHERE {condition} LIMIT 5") == []


# ---------------------------------------------------------------- threshold_missing

@pytest.mark.parametrize("sql", [
    "SELECT sum(area_ha) AS ha FROM agent.index_value_distribution WHERE value_from >= 0.65 LIMIT 1",
    "SELECT sum(CASE WHEN value_to <= -0.1 THEN area_ha ELSE 0 END) AS ha "
    "FROM agent.index_value_distribution LIMIT 1",
    "SELECT 0.2 AS soglia, sum(area_ha) FILTER (WHERE value_from BETWEEN 0.2 AND 0.49) AS ha "
    "FROM agent.index_value_distribution LIMIT 1",
])
def test_threshold_missing(sql):
    assert codes(sql) == ["threshold_missing"]


@pytest.mark.parametrize("sql", [
    "SELECT 0.65 AS threshold, sum(area_ha) AS ha FROM agent.index_value_distribution "
    "WHERE value_from >= 0.65 LIMIT 1",
    "SELECT 0.2 AS threshold_from, 0.5 AS threshold_to, sum(area_ha) AS ha "
    "FROM agent.index_value_distribution WHERE value_from >= 0.2 AND value_to <= 0.5 LIMIT 1",
    "SELECT value_from, value_to, area_ha FROM agent.index_value_distribution LIMIT 50",
    "SELECT * FROM agent.index_value_distribution WHERE value_from >= 0.65 LIMIT 50",
])
def test_threshold_not_missing(sql):
    assert codes(sql) == []


# ---------------------------------------------------------------- zone_size_missing

@pytest.mark.parametrize("sql", [
    "SELECT count(*) AS mapped_zones FROM agent.alert_areas WHERE algorithm = 'flood' LIMIT 1",
    "SELECT a.analysis_id, count(f.feature_id) AS mapped_zones, a.min_zone_area_m2 FROM agent.analyses a "
    "LEFT JOIN agent.alert_areas f ON f.analysis_id = a.analysis_id "
    "GROUP BY a.analysis_id, a.min_zone_area_m2 LIMIT 5",
    "SELECT analysis_id, feature_count FROM agent.analysis_severity_summary LIMIT 5",
    "SELECT sum(feature_count) AS n FROM agent.analysis_severity_summary LIMIT 1",
    "SELECT (SELECT count(*) FROM agent.alert_areas f WHERE f.analysis_id = a.analysis_id) AS n "
    "FROM agent.analyses a LIMIT 5",
    "WITH z AS (SELECT * FROM agent.alert_areas WHERE severity = 3) SELECT count(*) AS n FROM z LIMIT 1",
])
def test_zone_size_missing(sql):
    assert codes(sql) == ["zone_size_missing"]


@pytest.mark.parametrize("sql", [
    "SELECT (SELECT count(*) FROM agent.alert_areas f WHERE f.analysis_id = a.analysis_id) AS mapped_zones, "
    "a.min_zone_area_m2, a.small_patches_left_out FROM agent.analyses a LIMIT 5",
    "SELECT count(DISTINCT analysis_id) AS analyses FROM agent.alert_areas WHERE severity = 3 LIMIT 1",
    "SELECT count(*) AS n FROM agent.analyses WHERE status = 'completed' LIMIT 1",
    "SELECT analysis_id FROM agent.analysis_severity_summary WHERE feature_count > 0 LIMIT 5",
])
def test_zone_size_not_missing(sql):
    assert codes(sql) == []


# ---------------------------------------------------------------- zone_area

@pytest.mark.parametrize("sql", [
    "SELECT sum(area_ha) AS ha FROM agent.alert_areas WHERE severity = 3 LIMIT 1",
    "SELECT sum(f.area_km2) AS km2 FROM agent.alert_areas f LIMIT 1",
    "SELECT location_name, total_area_ha FROM agent.analysis_severity_summary LIMIT 5",
    "WITH z AS (SELECT analysis_id, area_ha FROM agent.alert_areas) SELECT sum(area_ha) AS ha FROM z LIMIT 1",
    "SELECT (SELECT sum(f.area_ha) FROM agent.alert_areas f WHERE f.analysis_id = a.analysis_id) AS ha "
    "FROM agent.analyses a LIMIT 1",
])
def test_zone_area(sql):
    assert codes(sql) == ["zone_area"]


@pytest.mark.parametrize("sql", [
    "SELECT sum(area_ha) AS area_ha_incl_small_patches FROM agent.severity_areas WHERE severity = 3 LIMIT 1",
    "SELECT analysis_id, area_ha, centroid_lon FROM agent.alert_areas ORDER BY area_ha DESC LIMIT 3",
    "SELECT analysis_id FROM agent.analysis_severity_summary ORDER BY total_area_ha DESC LIMIT 3",
    "SELECT sum(s.area_ha) AS ha FROM agent.severity_areas s WHERE s.analysis_id IN "
    "(SELECT analysis_id FROM agent.alert_areas) LIMIT 1",
])
def test_no_zone_area(sql):
    assert codes(sql) == []


def test_a_union_is_named_by_its_first_select():
    sql = ("SELECT 0 AS threshold, area_ha FROM agent.index_value_distribution WHERE value_from >= 0 "
           "UNION SELECT 1, area_ha FROM agent.index_value_distribution WHERE value_from >= 1 LIMIT 5")
    assert codes(sql) == []


def test_the_review_never_raises():
    assert review("this is not SQL (") == []


@pytest.mark.parametrize("condition", [
    "window_end <= '2025-12-31'",
    "a.window_end <= DATE '2025-12-31'",
    "window_start <= TIMESTAMP '2025-12-31'",
    "created_at <= '2025-12-31'::timestamptz",
    "'2025-12-31' >= completed_at",
    "window_end BETWEEN '2025-12-01' AND '2025-12-31'",
])
def test_a_date_that_cuts_off_the_last_day_is_blocked(condition):
    [finding] = review(f"SELECT analysis_id FROM agent.analyses a WHERE {condition}")
    assert finding.code == "day_cut_off" and finding.blocking


@pytest.mark.parametrize("condition", [
    "window_end < '2026-01-01'",
    "window_end <= '2025-12-31 23:59:59'",
    "window_end::date <= '2025-12-31'",
    "window_end >= '2025-12-01'",
    "value_to <= 0.5",
    "created_at <= CAST('2025-12-31' AS DATE) + INTERVAL '1 day'",
])
def test_a_period_that_keeps_its_last_day_passes(condition):
    assert "day_cut_off" not in codes(f"SELECT analysis_id FROM agent.analyses WHERE {condition}")


@pytest.mark.parametrize("projection", [
    "pct_of_vegetated_area AS share",
    "sum(pct_of_covered_area)",
    "sum(area_ha) AS water",
    "max(area_km2) AS largest_ha",
    "sum(CASE WHEN severity > 0 THEN area_ha ELSE 0 END) AS water",
])
def test_an_output_that_drops_its_unit_is_advised(projection):
    findings = review(f"SELECT {projection} FROM agent.severity_areas")
    assert [(f.code, f.blocking) for f in findings] == [("unit_missing", False)]


@pytest.mark.parametrize("projection", [
    "area_ha",
    "sum(area_ha) AS water_ha",
    "coverage_pct AS covered_percent",
    "sum(area_ha) * 100 / sum(area_km2) AS share_pct",
    "sum(area_m2) / 10000 AS area_ha",
    "count(area_ha) AS n",
    "CASE WHEN area_ha > 0 THEN 'yes' ELSE 'no' END AS wet",
    "sum(analysis_id) FILTER (WHERE area_ha > 1) AS n",
])
def test_an_output_that_keeps_its_unit_or_has_none_is_not(projection):
    assert "unit_missing" not in codes(f"SELECT {projection} FROM agent.severity_areas")


def test_units_are_checked_in_every_branch_and_in_scalar_subqueries():
    union = "SELECT area_ha FROM agent.alert_areas UNION SELECT coverage_pct FROM agent.analyses"
    assert "unit_missing" in codes(union)
    nested = "SELECT (SELECT sum(s.area_ha) FROM agent.severity_areas s) AS water FROM agent.analyses"
    assert "unit_missing" in codes(nested)
