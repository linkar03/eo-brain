"""
scripts/seed_demo.py: the demo seed, which runs the real analysis worker on
synthetic scenes. The job table and the vectoriser's database write are
recorders; everything else runs for real (no network, no database).

Needs the full requirements.txt (rioxarray / GDAL), like
tests/test_pipeline_distribution.py.
"""

import importlib.util
import json
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import psycopg2
import pytest

from eo_brain.algorithms import vectorize
from eo_brain.api import cog as cog_mod
from eo_brain.api import main

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "seed_demo.py"
_spec = importlib.util.spec_from_file_location("seed_demo", SCRIPT)
seed = importlib.util.module_from_spec(_spec)
sys.modules["seed_demo"] = seed  # its dataclass looks itself up there
_spec.loader.exec_module(seed)

IDS = [f"5eed0000-de30-4000-8000-{n:012d}" for n in range(1, 7)]
OPEN_SEA = (9.55, 43.15, 9.72, 43.35)  # between Corsica and Tuscany: west, south, east, north
OTHER_ID = "00000000-0000-4000-a000-000000000001"


class FakeDB:
    """The few statements the script sends, on a dict of job rows."""

    def __init__(self):
        self.jobs, self.features, self.statements = {}, {}, []
        self.has_table = True

    @contextmanager
    def connection(self):
        yield SimpleNamespace(cursor=self.cursor)

    @contextmanager
    def cursor(self):
        rows = []

        def execute(sql, params=()):
            self.statements.append((sql, params))
            rows.clear()
            if sql.startswith("SELECT to_regclass"):
                rows.append(("jobs" if self.has_table else None,))
            elif sql.startswith("SELECT id::text, params"):
                rows.extend((i, self.jobs[i]["params"].get("geocoded_name")) for i in params[0] if i in self.jobs)
            elif sql.startswith("DELETE FROM jobs WHERE id = ANY"):
                for i in params[0]:
                    self.jobs.pop(i, None)
                    self.features.pop(i, None)
            elif sql.startswith("INSERT INTO jobs"):
                job_id, algorithm, provider, *box, start, end, extra = params
                assert job_id not in self.jobs
                self.jobs[job_id] = {"algorithm": algorithm, "bbox": box, "start": start, "end": end,
                                     "params": extra.adapted, "status": "pending"}
            elif sql.startswith("UPDATE jobs SET created_at"):
                created, completed, job_id = params
                self.jobs[job_id].update(created_at=created, completed_at=completed)
            else:
                raise AssertionError(f"unexpected statement: {sql}")

        yield SimpleNamespace(execute=execute, fetchall=lambda: list(rows), fetchone=lambda: rows[0])

    # the job repository of the worker
    def update_progress(self, job_id, progress, message=None, status=None):
        pass

    def complete(self, job_id, result, cog_path, output_crs, message=None, value_bins=None,
                 severity_classes=None):
        self.jobs[str(job_id)].update(
            status="completed", result=json.loads(json.dumps(result)), message=message,
            value_bins=value_bins, severity_classes=severity_classes)

    def fail(self, job_id, message):
        self.jobs[str(job_id)].update(status="failed", message=message)

    def get(self, job_id):
        row = self.jobs.get(str(job_id))
        return SimpleNamespace(status=row["status"], message=row["message"], result=row.get("result")) if row else None

    def bulk_insert(self, features):
        for f in features:
            self.features.setdefault(f["job_id"], []).append(f)
        return len(features)


def wire(monkeypatch, db, output):
    monkeypatch.setattr(seed, "get_connection", db.connection)
    monkeypatch.setattr(seed, "close_pool", lambda: None)
    monkeypatch.setattr(main, "job_repo", db)
    monkeypatch.setattr(vectorize.vector_repo, "bulk_insert", db.bulk_insert)
    monkeypatch.setattr(cog_mod, "OUTPUT_DIR", output)


def _stored(db):
    """What a run stored, without the output folder (it is in no stored value)."""
    return {i: (row["result"], row["message"], row["value_bins"], row["severity_classes"],
                db.features.get(i), row["created_at"], row["completed_at"]) for i, row in db.jobs.items()}


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    """Two runs of the seed on one database."""
    db, output = FakeDB(), tmp_path_factory.mktemp("output")
    with pytest.MonkeyPatch.context() as mp:
        wire(mp, db, output)
        codes = [seed.main([])]
        first = _stored(db)
        codes.append(seed.main([]))
    return SimpleNamespace(db=db, codes=codes, first=first, second=_stored(db), output=output)


def test_the_six_analyses_complete(seeded):
    assert seeded.codes == [0, 0]
    assert list(seeded.db.jobs) == IDS
    assert {row["status"] for row in seeded.db.jobs.values()} == {"completed"}
    assert sorted(f.name for f in seeded.output.glob("*.tif")) == [f"{i}.tif" for i in IDS]
    for i, row in seeded.db.jobs.items():
        assert i in row["result"]["tile_url"]
        assert row["message"].startswith("Completed")
        assert "error" not in (row["result"]["value_distribution"] or {})
        assert "error" not in (row["result"]["vector_stats"] or {})


def test_ids_places_and_dates_are_fixed_and_in_order(seeded):
    rows = [seeded.db.jobs[i] for i in IDS]
    assert [r["algorithm"] for r in rows] == ["ndvi", "ndvi", "lisa", "ndwi", "flood", "ndvi"]
    valley, lake = "Demo Valley (synthetic data)", "Demo Lake (synthetic data)"
    assert [r["params"]["geocoded_name"] for r in rows] == [valley] * 3 + [lake] * 3
    assert [(r["start"].date().isoformat(), r["end"].date().isoformat()) for r in rows] == [
        ("2025-06-01", "2025-06-30"), ("2025-09-01", "2025-09-30"), ("2025-06-01", "2025-08-31"),
        ("2025-08-01", "2025-08-31"), ("2025-10-01", "2025-11-10"), ("2025-11-17", "2025-11-23")]
    created = [r["created_at"] for r in rows]
    assert created == sorted(created) and len(set(created)) == 6
    autumn = datetime(2025, 9, 22, tzinfo=timezone.utc), datetime(2025, 12, 21, tzinfo=timezone.utc)
    for r in rows:
        assert autumn[0] < r["created_at"] < autumn[1]
        assert r["end"] < r["created_at"] < r["completed_at"]


def test_both_boxes_are_in_the_open_sea_box(seeded):
    west, south, east, north = OPEN_SEA
    for row in seeded.db.jobs.values():
        w, s, e, n = row["bbox"]
        assert west <= w < e <= east and south <= s < n <= north


def test_september_is_lower_than_june(seeded):
    june, september = (seeded.db.jobs[i]["result"]["value_distribution"]["mean"] for i in IDS[:2])
    assert september < june - 0.1


def test_only_the_cloudy_week_has_low_coverage(seeded):
    coverage = [seeded.db.jobs[i]["result"]["coverage"] for i in IDS]
    assert [c["low_coverage"] for c in coverage] == [False] * 5 + [True]
    assert 40 <= coverage[5]["coverage_pct"] <= 60


def test_lisa_and_flood_have_zones_of_every_class(seeded):
    lisa, flood = (seeded.db.features[IDS[n]] for n in (2, 4))
    assert {f["quadrant"] for f in lisa} == {3, 4}
    assert {f["severity"] for f in lisa} == {1, 2, 3}
    assert {f["severity"] for f in flood} == {1, 2, 3}
    assert set(seeded.db.features) == {IDS[2], IDS[4]}


def test_two_runs_store_the_same_numbers(seeded):
    assert seeded.first == seeded.second


@pytest.fixture
def db(monkeypatch, tmp_path):
    fake = FakeDB()
    wire(monkeypatch, fake, tmp_path)
    return fake


def _rows(db, tmp_path):
    for job_id, name in [(IDS[0], seed.VALLEY), (IDS[3], seed.LAKE), (OTHER_ID, "Somewhere real")]:
        db.jobs[job_id] = {"params": {"geocoded_name": name}}
        (tmp_path / f"{job_id}.tif").write_bytes(b"x")


@pytest.mark.parametrize("argv", [["--remove"], []])
def test_a_row_that_is_not_labelled_is_not_deleted(db, tmp_path, capsys, argv):
    _rows(db, tmp_path)
    db.jobs[IDS[3]]["params"] = {"geocoded_name": "Somewhere real"}
    assert seed.main(argv) == 1
    assert IDS[3] in capsys.readouterr().err
    assert set(db.jobs) == {IDS[0], IDS[3], OTHER_ID}
    assert len(list(tmp_path.glob("*.tif"))) == 3
    assert not any(sql.startswith(("DELETE", "INSERT", "UPDATE")) for sql, _ in db.statements)


def test_remove_touches_only_the_six_ids(db, tmp_path):
    _rows(db, tmp_path)
    assert seed.main(["--remove"]) == 0
    assert set(db.jobs) == {OTHER_ID}
    assert [f.name for f in tmp_path.glob("*.tif")] == [f"{OTHER_ID}.tif"]
    assert all(list(params[0]) == IDS for sql, params in db.statements if "to_regclass" not in sql)


def test_no_jobs_table_is_one_line_and_exit_1(db, capsys):
    db.has_table = False
    assert seed.main([]) == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "jobs table" in err


def test_an_unreachable_database_is_one_line_and_exit_1(db, monkeypatch, capsys):
    def refuse():
        raise psycopg2.OperationalError("connection refused\n\tIs the server running?\n")

    monkeypatch.setattr(seed, "get_connection", refuse)
    assert seed.main([]) == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "connection refused" in err
