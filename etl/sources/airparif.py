"""Airparif modelled annual concentrations, the input to the air quality criterion.

Airparif models the whole Ile-de-France as a continuous surface, at 6.25 m,
combining its measurement network with traffic counts, emissions and weather.
It is published as a raster per pollutant per year, so unlike every other
source here it carries no commune at all: the communes come from intersecting
the surface with communes_ref's polygons, which is what build() does.

Only 2 of the 4 pollutants feed the score, combined into indice_oms.
  - NO2 and PM2.5 are the two with the clearest health basis.
  - PM10 is carried for the popup but not scored. It tracks PM2.5 closely
    (they are the same particles, one being a subset of the other), so
    scoring it too would weight particles twice against NO2.
  - O3 is carried for the popup but not scored, and it is not a
    concentration: Airparif publishes ozone as the number of days exceeding
    120 ug/m3 over 8 hours.

Known limitations:
  - the commune mean is area weighted, not population weighted. Nothing here
    publishes population on a grid, so a commune with a large forest and a
    dense core on the A86 reads better than its residents experience. The
    same effect flatters big rural communes generally.
  - it is a single figure for a territory the pollution gradient cuts across.
    A commune's peripherique edge can read twice its parkland edge. The
    criterion answers "how polluted is this commune", not "how polluted is
    this street".
  - modelled, not measured. The surface is fitted to a network of a few dozen
    stations; it is at its most reliable near them and near the roads whose
    traffic feeds the model.
  - downsampled. The source is 6.25 m and is requested at RESOLUTION_M below,
    to keep the data file small.
"""

import logging
import time
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
import requests
from rasterio.features import rasterize
from rasterio.io import MemoryFile
from rasterio.merge import merge

from etl.common import logs
from etl.common.cache import RAW_DIR

logger = logging.getLogger(__name__)

WCS_URL = "https://namek.airparif.fr/geoserver/Moyenne_annuelle/wcs"

# Latest year in the coverage's time domain. Pinned rather than taking the
# server's default, so a re-publication cannot silently change which year the
# map is showing. DescribeCoverage lists what is available.
YEAR = 2025

# The source grid is 6.25 m over a 180 km square. Requested coarser: the
# smallest Ile-de-France commune (9.6 ha) still covers 18 cells, and every
# pollutant then fits in one ~12 MB download instead of ~3 GB.
RESOLUTION_M = 100
NATIVE_RESOLUTION_M = 6.25

# Ile-de-France, in the coverage's own CRS (Lambert II etendu), with a little
# margin. Hardcoded rather than derived from ref so that the URL, and so the
# cache filename and the manual download path, stay identical run to run.
IDF_BBOX = (534_000, 2_346_000, 691_000, 2_472_000)

# GeoServer caps what one GetCoverage may read at 488 MB, counted at the
# native 6.25 m before scaleFactor applies: the whole box is ~3.9 GB. So the
# box is requested as a grid of squares of this side and mosaicked back. 40 km
# reads ~300 MB. GeoServer snaps each tile to its own grid, a pixel of 99.9 to
# 100.1 m, so the mosaic is resampled back onto one exact RESOLUTION_M grid.
TILE_M = 40_000

# The ImageMosaic behind the WCS fails some requests with '"startTime" is
# null', depending on nothing more than the exact box asked for: the same tile
# grown by 100 m usually goes through. So a failing tile is retried grown by
# this much each time, and the overlap is cut off again when mosaicking. As of
# 2026-11, no tile of any pollutant needed more than 500 m.
TILE_GROWTH_M = 100
TILE_MAX_GROWTH_M = 1_000

# coverage name on the WCS -> the column it contributes. The first three are
# annual mean concentrations in ug/m3; o3 is a count of exceedance days, and
# is named for it so nothing downstream can mistake it for one.
POLLUTANT_COLUMNS = {
    "no2": "no2",
    "pm25": "pm25",
    "pm10": "pm10",
    "o3": "o3_jours_depassement",
}

# WHO 2021 annual guideline values, in ug/m3. indice_oms is the mean of each
# scored pollutant over its guideline, so it reads as "n times the level the
# WHO recommends" and stays meaningful when a commune is good on one and bad
# on the other. Raw ug/m3 could not be combined at all: 10 of NO2 and 10 of
# PM2.5 are not the same news.
WHO_GUIDELINES = {"no2": 10, "pm25": 5}

# GeoServer writes the coverage's own nodata, but the modelled domain is not
# rectangular, so the corners of the requested box come back NaN as well.
NODATA = -9999.0


def _coverage_url(pollutant: str, bbox: tuple[int, int, int, int]) -> str:
    """The WCS GetCoverage request for one pollutant in YEAR over bbox."""
    xmin, ymin, xmax, ymax = bbox
    return (
        f"{WCS_URL}?service=WCS&version=2.0.1&request=GetCoverage"
        f"&coverageId=Moyenne_annuelle__{pollutant}"
        "&format=image/geotiff"
        f"&subset=X({xmin},{xmax})&subset=Y({ymin},{ymax})"
        f'&subset=time("{YEAR}-01-01T00:00:00.000Z")'
        f"&scaleFactor={NATIVE_RESOLUTION_M / RESOLUTION_M}"
    )


def _zonal_mean(path: Path, ref: gpd.GeoDataFrame) -> pd.Series:
    """The raster's mean value inside each commune, indexed by code_insee.

    Area weighted, every valid cell counting once. The commune polygons are
    reprojected onto the raster rather than the other way round: reprojecting
    1 285 polygons is cheap and leaves the modelled values untouched, where
    warping the grid would resample them.
    """
    with rasterio.open(path) as coverage:
        band = coverage.read(1)
        # 1-based, so that 0 can mean "outside every commune" in the one array.
        communes = ref.geometry.to_crs(coverage.crs)
        labels = rasterize(
            ((geometry, index) for index, geometry in enumerate(communes, start=1)),
            out_shape=(coverage.height, coverage.width),
            transform=coverage.transform,
            fill=0,
            dtype="int32",
            # Without it a commune narrower than a cell could rasterise to
            # nothing at all, and the smallest here is 9.6 ha.
            all_touched=True,
        )

    usable = (labels > 0) & np.isfinite(band) & (band != NODATA)
    bins = len(ref) + 1
    total = np.bincount(labels[usable], weights=band[usable], minlength=bins)
    cells = np.bincount(labels[usable], minlength=bins)

    means = np.where(cells > 0, total / np.maximum(cells, 1), np.nan)
    return pd.Series(means[1:], index=ref.index)


def _tiles() -> list[tuple[int, int, int, int]]:
    """IDF_BBOX cut into TILE_M squares, the last row and column clipped."""
    xmin, ymin, xmax, ymax = IDF_BBOX
    return [
        (x, y, min(x + TILE_M, xmax), min(y + TILE_M, ymax))
        for x in range(xmin, xmax, TILE_M)
        for y in range(ymin, ymax, TILE_M)
    ]


def _download_tile(pollutant: str, bbox: tuple[int, int, int, int]) -> bytes:
    """One tile's GeoTIFF bytes, grown until GeoServer agrees to serve it.

    GeoServer answers its failures with a 200 and an XML exception report, so
    what came back is checked to be a TIFF rather than trusted.
    """
    xmin, ymin, xmax, ymax = bbox
    for growth in range(0, TILE_MAX_GROWTH_M + 1, TILE_GROWTH_M):
        grown = (xmin - growth, ymin - growth, xmax + growth, ymax + growth)
        response = requests.get(_coverage_url(pollutant, grown), timeout=600)
        response.raise_for_status()
        if response.content[:2] in (b"II", b"MM"):
            if growth:
                logger.debug("tile %s of %s served once grown by %d m", bbox, pollutant, growth)
            return response.content
        if "startTime" not in response.text:
            break
    raise ValueError(f"Airparif WCS returned no GeoTIFF for {pollutant} {bbox}: {response.text[:500]}")


def _download_coverage(pollutant: str, path: Path) -> None:
    """Fetch every tile of one pollutant and write their mosaic to path.

    Not through cached_download: the cache entry is the mosaic, and no single
    URL produces it.
    """
    started = time.perf_counter()
    tiles = [MemoryFile(_download_tile(pollutant, bbox)) for bbox in _tiles()]

    datasets = [tile.open() for tile in tiles]
    try:
        mosaic, transform = merge(datasets, bounds=IDF_BBOX, res=RESOLUTION_M, nodata=NODATA)
        profile = datasets[0].profile | {
            "driver": "GTiff",
            "height": mosaic.shape[1],
            "width": mosaic.shape[2],
            "transform": transform,
            "nodata": NODATA,
        }
    finally:
        for dataset in datasets:
            dataset.close()
        for tile in tiles:
            tile.close()

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    with rasterio.open(path, "w", **profile) as out:
        out.write(mosaic)

    logger.info(
        "downloaded %s (%d tiles, %.1f MB in %.1fs)",
        path.name,
        len(datasets),
        path.stat().st_size / 1_000_000,
        time.perf_counter() - started,
    )


def fetch() -> dict[str, Path]:
    """Return the local GeoTIFF path of every pollutant, downloading once.

    Paths rather than a frame, unlike the other sources: a raster has no
    tabular shape until it meets the commune polygons, and that join is
    build()'s job. Nothing here is project specific -- it is Airparif's
    surface, in Airparif's CRS, at the resolution it was asked for.
    """
    paths = {}
    for pollutant in POLLUTANT_COLUMNS:
        path = RAW_DIR / f"airparif_{pollutant}_{YEAR}_{RESOLUTION_M}m.tif"
        if path.exists():
            logger.info("cache hit  %s", path.name)
        else:
            logger.info("cache miss %s, downloading %d tiles from %s", path.name, len(_tiles()), WCS_URL)
            _download_coverage(pollutant, path)
        paths[pollutant] = path

    logger.info("fetched %d coverages for %d at %d m", len(paths), YEAR, RESOLUTION_M)
    return paths


def build(ref: gpd.GeoDataFrame) -> pd.DataFrame:
    """The four pollutants averaged over each commune, plus indice_oms.

    indice_oms is what the criterion scores, and it is a ratio rather than a
    concentration on purpose: the two pollutants worth scoring have guideline
    values a factor of two apart, so only their distance from those guidelines
    is comparable, and only that can be averaged into one number.
    """
    paths = fetch()
    air = pd.DataFrame(
        {column: _zonal_mean(paths[pollutant], ref) for pollutant, column in POLLUTANT_COLUMNS.items()}
    ).round(1)

    # A coverage that came back empty would take the criterion down with it
    # silently: every commune would simply stop being scored on air.
    blank = [column for column in air.columns if air[column].isna().all()]
    if blank:
        raise ValueError(f"Airparif coverages produced no value for any commune: {blank}")

    ratios = pd.concat([air[column] / guideline for column, guideline in WHO_GUIDELINES.items()], axis=1)
    air["indice_oms"] = ratios.mean(axis=1).round(2)

    logger.info(
        "built %s, indice_oms median %.2f x the WHO guideline (%.2f-%.2f), NO2 %.1f-%.1f ug/m3, %d communes unscored",
        logs.shape(air),
        air["indice_oms"].median(),
        air["indice_oms"].min(),
        air["indice_oms"].max(),
        air["no2"].min(),
        air["no2"].max(),
        int(air["indice_oms"].isna().sum()),
    )
    return air


def metadata() -> dict:
    """Which year, at which resolution, and against which guideline values, so
    the popup can state the index it is showing rather than keep its own copy.
    """
    return {
        "air": {
            "annee": YEAR,
            "resolution_m": RESOLUTION_M,
            "seuils_oms": WHO_GUIDELINES,
        }
    }
