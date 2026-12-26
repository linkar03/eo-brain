#!/usr/bin/env python3
"""
scripts/seed_demo.py - a few finished analyses on SYNTHETIC data, for a demo.

    docker compose exec api python scripts/seed_demo.py
    docker compose exec api python scripts/seed_demo.py --remove

THE NUMBERS ARE INVENTED. Both boxes lie in open sea between Corsica and
Tuscany (away from Capraia, Gorgona, Elba and Pianosa), so that nobody can
take them for measurements of a real place, and both place names say
"(synthetic data)".

The real analysis worker (api.main._run_analysis_sync) runs on generated
scenes: only the scene search, the scene choice and the load are replaced, so
coverage, value intervals, class areas, zones, COGs, tile URLs and messages
are written by the product's own code. It uses the same settings as the API
(DATABASE_URL, OUTPUT_DIR, API_BASE_URL).

The six analyses have fixed ids. A run deletes them and builds them again,
--remove only deletes them; no other row is read, changed or deleted.
"""

from __future__ import annotations

import argparse
import logging
import sys
import warnings
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Tuple
from unittest import mock
from uuid import UUID

import dask.array as dsk
import numpy as np
import pandas as pd
import psycopg2
import xarray as xr
from psycopg2.extras import Json
from pyproj import Transformer
from scipy import ndimage

from eo_brain.api import cog as cog_mod
from eo_brain.api import main as api
from eo_brain.core import radiometry as rad
from eo_brain.core.datacube import LoadResult, get_provider
from eo_brain.db.database import close_pool, get_connection

PROVIDER = "element84-s2"
CRS = "EPSG:32632"
RES = 20
MARGIN_PX = 3  # the loaded grid runs a little past the box, as a real load does

SEA = (9.55, 43.15, 9.72, 43.35)  # open sea: both boxes are inside
VALLEY_BBOX = (9.600, 43.180, 9.674, 43.225)  # about 6 x 5 km
LAKE_BBOX = (9.600, 43.270, 9.674, 43.315)
VALLEY = "Demo Valley (synthetic data)"
LAKE = "Demo Lake (synthetic data)"
LABELS = (VALLEY, LAKE)


@dataclass(frozen=True)
class Demo:
    id: UUID
    algorithm: str
    place: str
    bbox: Tuple[float, float, float, float]
    start: str
    end: str
    created: str  # after the window, in list order, so real analyses are always newer
    scene: str  # which generator below
    days: Tuple[str, ...]


def _demo(n, algorithm, place, bbox, start, end, created, scene, days):
    return Demo(UUID(f"5eed0000-de30-4000-8000-{n:012d}"), algorithm, place, bbox,
                start, end, created, scene, tuple(days.split()))


DEMOS = (
    _demo(1, "ndvi", VALLEY, VALLEY_BBOX, "2025-06-01", "2025-06-30", "2025-10-06",
          "valley_june", "2025-06-04 2025-06-14 2025-06-24"),
    _demo(2, "ndvi", VALLEY, VALLEY_BBOX, "2025-09-01", "2025-09-30", "2025-10-07",
          "valley_september", "2025-09-02 2025-09-12 2025-09-22"),
    _demo(3, "lisa", VALLEY, VALLEY_BBOX, "2025-06-01", "2025-08-31", "2025-10-08",
          "valley_patches", "2025-06-14 2025-07-04 2025-07-24 2025-08-13"),
    _demo(4, "ndwi", LAKE, LAKE_BBOX, "2025-08-01", "2025-08-31", "2025-10-09",
          "lake", "2025-08-03 2025-08-13 2025-08-23"),
    _demo(5, "flood", LAKE, LAKE_BBOX, "2025-10-01", "2025-11-10", "2025-11-12",
          "lake_flood", "2025-10-06 2025-10-21 2025-11-05"),
    _demo(6, "ndvi", LAKE, LAKE_BBOX, "2025-11-17", "2025-11-23", "2025-11-25",
          "lake_cloudy", "2025-11-18 2025-11-21"),
)


# ---------------------------------------------------------------- synthetic scenes

def grid(bbox):
    """Pixel centres (x west to east, y north to south) of the UTM grid around the box."""
    to_utm = Transformer.from_crs("EPSG:4326", CRS, always_xy=True)
    west, south, east, north = bbox
    xs, ys = to_utm.transform([west, east, west, east], [south, south, north, north])
    x0 = (np.floor(min(xs) / RES) - MARGIN_PX) * RES
    x1 = (np.ceil(max(xs) / RES) + MARGIN_PX) * RES
    y0 = (np.floor(min(ys) / RES) - MARGIN_PX) * RES
    y1 = (np.ceil(max(ys) / RES) + MARGIN_PX) * RES
    return np.arange(x0, x1, RES) + RES / 2, np.arange(y1, y0, -RES) - RES / 2


def noise(shape, sigma, seed):
    """Smooth noise with mean 0 and standard deviation 1; ``sigma`` (pixels) is the blob size."""
    field = ndimage.gaussian_filter(np.random.default_rng(seed).standard_normal(shape), sigma)
    return (field - field.mean()) / field.std()


def _axes(shape):
    """u (0 west .. 1 east) and v (0 north .. 1 south) of every pixel."""
    return np.meshgrid(np.linspace(0, 1, shape[1]), np.linspace(0, 1, shape[0]))


def _disc(shape, u, v, radius_px, seed):
    """An irregular round patch."""
    uu, vv = _axes(shape)
    dist = np.hypot((uu - u) * shape[1], (vv - v) * shape[0])
    return dist + 1.2 * noise(shape, 3, seed) < radius_px


def _from_ndvi(ndvi, brightness):
    """Reflectances with the given NDVI (red + nir = brightness); the other bands follow."""
    nir, red = brightness * (1 + ndvi) / 2, brightness * (1 - ndvi) / 2
    water = ndvi < 0
    return {"red": red, "nir": nir,
            "green": np.where(water, 0.06, 0.02 + red * 0.8),
            "swir16": np.where(water, 0.015, 0.08 + red)}


def valley_ndvi(shape):
    """Fields and woods, greener to the east, a river across and a town. Returns (ndvi, river)."""
    uu, vv = _axes(shape)
    ndvi = 0.60 + 0.22 * (uu - 0.5) + 0.06 * noise(shape, 28, 11) + 0.035 * noise(shape, 7, 12)
    course = 0.56 + 0.09 * np.sin(2 * np.pi * 1.2 * uu) + 0.015 * noise(shape, 15, 13)
    off_river = np.abs(vv - course) * shape[0]  # pixels from the middle of the river
    ndvi = np.clip(ndvi + 0.10 * np.exp(-((off_river - 9) / 6) ** 2), 0.33, 0.88)
    town = _disc(shape, 0.24, 0.26, 22, 14)
    ndvi[town] = (0.17 + 0.05 * noise(shape, 3, 15))[town]
    river = off_river < 4
    ndvi[river] = -0.20
    return ndvi, river


# (u, v, radius in pixels, NDVI): high patches in the poorer west, low ones in the green east.
PATCHES = (
    (0.10, 0.78, 5, 0.69), (0.18, 0.42, 4, 0.73), (0.08, 0.12, 5, 0.86), (0.33, 0.84, 4, 0.84),
    (0.88, 0.24, 5, 0.52), (0.76, 0.82, 4, 0.47), (0.68, 0.18, 6, 0.36), (0.92, 0.68, 4, 0.34),
)


def lake_shape(shape):
    """(water, depth 0..1) of an irregular lake."""
    uu, vv = _axes(shape)
    r = np.hypot((uu - 0.42) / 0.24, (vv - 0.48) / 0.28) + 0.14 * noise(shape, 14, 21)
    return r < 1, np.clip(1 - r, 0, 1)


def lake_bands(shape):
    water, depth = lake_shape(shape)
    rough = noise(shape, 9, 22)
    return {
        "red": np.where(water, 0.035, 0.09 + 0.02 * rough),
        "green": np.where(water, 0.060, 0.080 + 0.008 * rough),
        "nir": np.where(water, 0.030 - 0.022 * depth, 0.28 + 0.05 * rough),
        "swir16": np.where(water, 0.015 - 0.008 * depth, 0.20 + 0.02 * rough),
    }


# (u, v, radius in pixels, MNDWI) of the flooded fields: shallow to deep.
FLOODED = (
    (0.78, 0.24, 9, 0.10), (0.16, 0.82, 7, 0.10),
    (0.83, 0.62, 10, 0.28), (0.20, 0.18, 6, 0.28),
    (0.68, 0.80, 11, 0.58), (0.90, 0.40, 5, 0.58),
)


def _flooded(bands):
    shape = bands["green"].shape
    out = {k: v.copy() for k, v in bands.items()}
    for n, (u, v, radius, mndwi) in enumerate(FLOODED):
        patch = _disc(shape, u, v, radius, 30 + n)
        green = 0.08
        out["green"][patch] = green
        out["swir16"][patch] = green * (1 - mndwi) / (1 + mndwi)
        out["nir"][patch] = 0.07
    return out


def scene_layers(demo, shape):
    """Per acquisition day: the reflectance bands and the cloud mask."""
    n = len(demo.days)
    clouds = [np.zeros(shape, bool) for _ in range(n)]
    clouds[0] = noise(shape, 18, 41) > 1.4  # a cloud on the first day, filled by the others
    if demo.scene.startswith("valley"):
        ndvi, river = valley_ndvi(shape)
        brightness = 0.42 + 0.03 * noise(shape, 10, 16)
        if demo.scene == "valley_september":
            drier = ndvi * 0.72 - 0.04 + 0.04 * noise(shape, 20, 17)
            ndvi = np.where(river, ndvi, np.clip(drier, 0.12, 0.8))
        if demo.scene == "valley_patches":
            for i, (u, v, radius, value) in enumerate(PATCHES):
                ndvi = np.where(_disc(shape, u, v, radius, 50 + i), value, ndvi)
        days = [_from_ndvi(ndvi, brightness)] * n
    elif demo.scene == "lake":
        days = [lake_bands(shape)] * n
    elif demo.scene == "lake_flood":
        dry = lake_bands(shape)
        days = [dry, _flooded(dry), _flooded(dry)]
    else:  # lake_cloudy: about half of the area is under cloud on both days
        days = [lake_bands(shape)] * n
        cover = noise(shape, 26, 42)
        both = cover < np.quantile(cover, 0.50)
        other = noise(shape, 15, 43)
        clouds = [both | (other > 1.0), both | (other < -1.0)]
    water = lake_shape(shape)[0] if demo.scene.startswith("lake") else valley_ndvi(shape)[1]
    return days, clouds, water


def build_cube(demo) -> xr.Dataset:
    """The scenes of one demo analysis as the loader returns them: DNs (reflectance * 1e4) and SCL."""
    x, y = grid(demo.bbox)
    shape = (y.size, x.size)
    days, clouds, water = scene_layers(demo, shape)
    stacks = {}
    for i, (bands, cloud) in enumerate(zip(days, clouds)):
        haze = 1 + 0.015 * noise(shape, 12, 100 + i)  # the same on every band: indices unchanged
        for j, (name, values) in enumerate(bands.items()):
            values = values * haze + 0.0008 * noise(shape, 2, 200 + 10 * i + j)
            stacks.setdefault(name, []).append(np.clip(np.round(values * 1e4), 1, 10000).astype(np.uint16))
        scl = np.where(water, 6, 4).astype(np.uint8)  # water, vegetation
        scl[cloud] = 9
        stacks.setdefault("scl", []).append(scl)
    ds = xr.Dataset(
        {name: (("time", "y", "x"), dsk.from_array(np.stack(arrays), chunks=(1, 128, 128)))
         for name, arrays in stacks.items()},
        coords={"time": pd.to_datetime([f"{d}T10:20:00" for d in demo.days]), "y": y, "x": x},
    )
    for name in ds.data_vars:
        ds[name].attrs["nodata"] = 0
    return rad.attach_radiometry(ds, [rad.S2_L2A_OFFSET_REMOVED] * len(demo.days))


# ---------------------------------------------------------------- the worker on those scenes

def _items(demo):
    # What Earth Search says of a recent scene, so the real radiometry rule applies.
    return [SimpleNamespace(id=f"SYNTHETIC-{day}", properties={
        "s2:processing_baseline": "05.11", "earthsearch:boa_offset_applied": True,
    }) for day in demo.days]


class SyntheticCube:
    """Stands in for core.datacube.DataCube: search and load only."""

    def __init__(self, demo, provider):
        self.demo, self.provider = demo, get_provider(provider)

    def search(self, params):
        return _items(self.demo)

    def load_items(self, items, bbox, bands, config):
        return LoadResult(data=build_cube(self.demo)[bands], provider=self.provider, crs=CRS, bbox=bbox,
                          slice_rules=[rad.S2_L2A_OFFSET_REMOVED] * len(self.demo.days))


def _selection(demo, items):
    n = len(items)
    block = {"method": "pixel_mask", "found": n + 2, "too_cloudy": 2, "screened": n, "with_clear": n,
             "scene_ids": [item.id for item in items], "note": "synthetic scenes"}
    return SimpleNamespace(items=items, to_dict=lambda: dict(block))


def _utc(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(tzinfo=timezone.utc)


def run_demo(demo):
    """Create the job row as the agent does, run the worker on it, fix its dates."""
    request = api.AnalysisRequest(
        bbox=list(demo.bbox), algorithm=demo.algorithm, provider=PROVIDER, resolution_m=RES,
        start_date=_utc(demo.start), end_date=_utc(demo.end),
    )
    params = {"resolution_m": RES, "geocoded_name": demo.place, "apply_cloud_mask": True}
    west, south, east, north = demo.bbox
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO jobs (id, algorithm, provider, bbox, start_date, end_date, params) "
                "VALUES (%s, %s, %s, ST_MakeEnvelope(%s, %s, %s, %s, 4326), %s, %s, %s)",
                (str(demo.id), demo.algorithm, PROVIDER, west, south, east, north,
                 request.start_date, request.end_date, Json(params)),
            )
    with mock.patch.object(api, "DataCube", lambda provider: SyntheticCube(demo, provider)), \
            mock.patch.object(api, "select_scenes",
                              lambda provider, items, *args, **kwargs: _selection(demo, items)):
        api._run_analysis_sync(demo.id, request, PROVIDER)
    created = _utc(demo.created) + timedelta(hours=9)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE jobs SET created_at = %s, completed_at = %s WHERE id = %s",
                        (created, created + timedelta(seconds=90), str(demo.id)))
    return api.job_repo.get(demo.id)


def remove() -> int:
    """
    Delete the demo analyses; their zones, value intervals and class areas go
    with them (ON DELETE CASCADE). Nothing is deleted if a row with one of the
    ids is not labelled as demo data.
    """
    ids = [str(d.id) for d in DEMOS]
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id::text, params ->> 'geocoded_name' FROM jobs "
                        "WHERE id = ANY(%s::uuid[]) FOR UPDATE", (ids,))
            rows = cur.fetchall()
            foreign = sorted(job_id for job_id, name in rows if name not in LABELS)
            if foreign:
                raise RuntimeError(
                    f"refusing to delete: {', '.join(foreign)} is not labelled as demo data. "
                    "Nothing was changed."
                )
            cur.execute("DELETE FROM jobs WHERE id = ANY(%s::uuid[])", (ids,))
    for job_id in ids:
        cog_mod.cleanup_job_cogs(job_id)
    return len(rows)


def _check_database():
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('jobs')")
            if cur.fetchone()[0] is None:
                raise RuntimeError("the database has no jobs table: apply eo_brain/db/schema.sql first")


def seed() -> int:
    remove()
    lines = []
    for demo in DEMOS:
        job = run_demo(demo)
        if job is None or job.status != "completed":
            message = job.message if job else "the job row disappeared"
            print(f"seed_demo: {demo.algorithm} {demo.id} failed: {message}", file=sys.stderr)
            return 1
        coverage = job.result["coverage"]["coverage_pct"]
        lines.append(f"{demo.id}  {demo.algorithm:<5}  {demo.place:<28}  coverage {coverage:g}%")
    print("\n".join(lines))
    print("Synthetic data. Remove it with: python scripts/seed_demo.py --remove")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Seed a few finished analyses on synthetic data.")
    parser.add_argument("--remove", action="store_true", help="delete the demo analyses and stop")
    args = parser.parse_args(argv)
    logging.getLogger().setLevel(logging.WARNING)  # api.main sets INFO on import
    try:
        with warnings.catch_warnings():
            # medians of pixels that are all cloud; dask and rioxarray deprecations
            for category in (RuntimeWarning, FutureWarning, DeprecationWarning, PendingDeprecationWarning):
                warnings.simplefilter("ignore", category)
            _check_database()
            if args.remove:
                print(f"Removed {remove()} demo analyses.")
                return 0
            return seed()
    except (psycopg2.Error, RuntimeError) as e:
        print(f"seed_demo: {' '.join(str(e).split())}", file=sys.stderr)
        return 1
    finally:
        close_pool()


if __name__ == "__main__":
    sys.exit(main())
