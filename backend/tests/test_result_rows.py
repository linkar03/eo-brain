"""The rows a model reads (eo_brain/agent/result_rows.py)."""

from eo_brain.agent.result_rows import NULL_NOTE, rows_for_model


def test_rows_are_objects_with_the_units_their_names_tell():
    columns = ["threshold", "water_area_ha", "coverage_pct", "area_km2", "min_zone_area_m2", "share_percent"]
    out = rows_for_model(columns, [[0.0, None, 93.4, 1.5, 400.0, 2.0]])
    assert out["rows"] == [dict(zip(columns, [0.0, None, 93.4, 1.5, 400.0, 2.0]))]
    percent = "percent, already out of 100: 0.19 means 0.19%"
    assert out["units"] == {
        "water_area_ha": "hectares", "coverage_pct": percent, "area_km2": "square kilometres",
        "min_zone_area_m2": "square metres", "share_percent": percent,
    }
    assert out["null_note"] == NULL_NOTE


def test_nothing_is_added_when_it_does_not_apply():
    assert rows_for_model(["severity", "mapped_zones"], [[3, 0]]) == {"rows": [{"severity": 3, "mapped_zones": 0}]}
    assert rows_for_model([], []) == {"rows": []}


def test_a_repeated_name_hides_no_value():
    out = rows_for_model(["sum", "sum", "sum_2"], [[1, 2, 3]])
    assert out["rows"] == [{"sum": 1, "sum_2": 2, "sum_2_2": 3}]
