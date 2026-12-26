"""
Builds the real-Sentinel-2 data behind the "Live Dashboard" draw-your-own-
area tool - docs/_template/live_dashboard.html (embedded per-client, at
docs/c/<slug>/live_dashboard.html) and the standalone
docs/sensors/live-dashboard-<slug>.html demo. Same idea as
docs/sensors/live-dashboard-groningen.html (grid.json + yearly_stats.json),
pulled through this repo's own openEO/CDSE pipeline (utils/openeo_client.py,
utils/cloud_masking.py, utils/indices.py) instead of
reference/fop-groningen's separate STAC/rasterio toolchain.

Deliberately NOT clipped to the client's plot polygon - same "any bbox,
not just the plot" posture as bfast_alert.py - because the whole point is
to let a user draw an arbitrary rectangle/polygon anywhere inside
config.ALERT_BBOX and get real per-pixel stats back, not just the plot
shape.

Pulls ONE multi-year WEEKLY NDVI/NDWI cube (cached + re-pulled on
staleness, same pattern as pilot_historical_analysis.py) and derives three
products locally from it, no second download needed:

  grid.json          one real per-pixel JJA (Jun-Aug) median composite per
                      year, full 10 m resolution - "typical summer canopy
                      condition that year" for the yearly area-stats tool.
                      Years ranked the same way
                      reference/fop-groningen/scripts/s2_yearly_analysis.py
                      does (z(NDVI JJA mean) + z(NDWI JJA mean)).
  yearly_stats.json  whole-bbox weekly time series + the year ranking table.
  weekly_grid.json   every week, spatially block-downsampled (BLOCK x BLOCK
                      pixels per cell - same aggregation idea as
                      build_sector_explorer_data.py) so a user can pick a
                      year and see within-year (week-by-week) dynamics for
                      whatever area they draw, without publishing a
                      per-PIXEL weekly grid (which would be tens of MB of
                      JSON for little extra value at this bbox size).
  weekly_imagery.json whole-plot (clipped to the plot polygon, like
                      build_sector_explorer_data.py's monthly imagery, NOT
                      the bbox-wide grid.json above) NDVI/NDWI quicklook
                      images for historical.html's imagery slider's weekly
                      granularity option - last IMAGERY_WEEKS weeks only
                      (shorter than the monthly slider's 2-year window:
                      weekly resolution at that same span would be a much
                      bigger payload for a pilot feature). Written to
                      outputs/<slug>/ (not docs/sensors/data/) since
                      publish_site.py copies it straight into
                      docs/c/<slug>/data/, same as monthly_imagery.json -
                      this one is for the per-client Historical Pilot page,
                      not the bbox-wide Live Dashboard.

Run:    python build_live_explorer_grid.py --client <slug>
Setup:  run openeo-size-guard first if you change YEARS_BACK/bbox - this
        was sized for Valice's small alert_bbox (~1 km^2), not a 5x5 km AOI.
"""
import argparse
import json
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pyproj

import clients
import config
from utils.openeo_client import connect
from utils.cloud_masking import build_cloud_mask, apply_cloud_mask
from utils.indices import ndvi_band, ndwi_band, combine_as_bands
from utils.plot_geometry import load_plot
from utils.plotting import png_data_uri
from utils.raster_analysis import open_cube, clip_to_geometry, TIME_DIM
from utils.downloads import download_to_path

YEARS_BACK = 8             # how many past years to rank, plus the current one
SEASON_MONTHS = (6, 7, 8)  # JJA = same "growing-season condition" window as
                            # reference/fop-groningen's s2_yearly_analysis.py
MIN_SEASON_DATES = 2       # below this a year is flagged low_confidence
BLOCK = 5                  # weekly grid block size in pixels (5x5 -> 50 m
                            # cells), same aggregation idea as
                            # build_sector_explorer_data.py's own BLOCK
IMAGERY_WEEKS = 52         # historical.html's weekly-imagery window, in
                            # weeks - deliberately shorter than the monthly
                            # slider's 2-year (24-month) span; see module
                            # docstring for why


def build_weekly_cube(connection, bbox, temporal_extent):
    spatial_extent = {"west": bbox[0], "south": bbox[1], "east": bbox[2], "north": bbox[3], "crs": "EPSG:4326"}
    raw = connection.load_collection(
        config.COLLECTION_ID, spatial_extent=spatial_extent, temporal_extent=temporal_extent,
        bands=["B04", "B08", "B11"], max_cloud_cover=config.MAX_CLOUD_COVER,
    )
    cloud_mask = build_cloud_mask(connection, bbox, temporal_extent)
    masked = apply_cloud_mask(raw, cloud_mask)
    indices = combine_as_bands(NDVI=ndvi_band(masked), NDWI=ndwi_band(masked))
    return indices.aggregate_temporal_period(period="week", reducer=config.MONTHLY_REDUCER)


def pixel_lonlat(ds):
    """Pixel-center (lon, lat) for every cell of the cube's native (UTM)
    grid - CDSE returns the grid in the tile's UTM CRS, not degrees (see
    utils/raster_analysis.open_cube's docstring)."""
    transformer = pyproj.Transformer.from_crs(ds.rio.crs.to_string(), "EPSG:4326", always_xy=True)
    xx, yy = np.meshgrid(ds["x"].values, ds["y"].values)
    lon, lat = transformer.transform(xx.ravel(), yy.ravel())
    return lon, lat


def block_mean(arr2d, block):
    """Block-mean downsample a 2D (y, x) array by `block` x `block` pixels,
    partial blocks at the bottom/right edge included (same "full bbox
    coverage, smaller edge sectors" posture as build_sector_explorer_data.py).
    Returns a 2D array of shape (ceil(ny/block), ceil(nx/block))."""
    ny, nx = arr2d.shape
    by, bx = -(-ny // block), -(-nx // block)
    out = np.full((by, bx), np.nan)
    for j in range(by):
        for i in range(bx):
            cell = arr2d[j * block:(j + 1) * block, i * block:(i + 1) * block]
            if np.isfinite(cell).any():
                out[j, i] = np.nanmean(cell)
    return out


def zscore(s: pd.Series) -> pd.Series:
    return (s - s.mean()) / s.std(ddof=0) if s.std(ddof=0) > 0 else s * 0


def _f(v, digits=4):
    return None if v is None or not np.isfinite(v) else round(float(v), digits)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--client", required=True)
    args = ap.parse_args()

    clients.apply_client_overrides(config, clients.load_client(args.client))
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    bbox = config.ALERT_BBOX

    end = date.today().replace(day=1)
    start = end.replace(year=end.year - YEARS_BACK, month=1, day=1)
    temporal_extent = [start.isoformat(), end.isoformat()]
    expected_last_week = pd.Timestamp(end) - pd.Timedelta(days=7)

    out_netcdf = config.OUTPUT_DIR / "live_explorer_weekly.nc"
    stale = True
    if out_netcdf.exists():
        cached_last = pd.Timestamp(open_cube(out_netcdf)[TIME_DIM].values[-1])
        stale = cached_last < expected_last_week
        print(("Re-pulling - " if stale else "Reusing cached ") + f"{out_netcdf} (cached through {cached_last.date()}).")

    if stale:
        print(f"Connecting to {config.OPENEO_BACKEND_URL} ...")
        connection = connect(config.OPENEO_BACKEND_URL)
        print(f"Building request for {temporal_extent[0]} to {temporal_extent[1]} over the client's alert_bbox ...")
        cube = build_weekly_cube(connection, bbox, temporal_extent)
        print("Submitting batch job ...")
        job = cube.create_job(out_format="NetCDF", title="live_explorer_grid")
        job.start_and_wait()
        download_to_path(lambda tmp: job.get_results().download_file(tmp), out_netcdf)
        print(f"Downloaded: {out_netcdf}")

    ds = open_cube(out_netcdf)
    lon, lat = pixel_lonlat(ds)
    times = pd.to_datetime(ds[TIME_DIM].values)
    months = times.month
    years = sorted(set(times.year))

    # --- whole-bbox weekly time series (yearly_stats.json's "timeseries") ---
    ts_rows = []
    week_mean_ndvi = ds["NDVI"].mean(dim=("x", "y"), skipna=True).values
    week_mean_ndwi = ds["NDWI"].mean(dim=("x", "y"), skipna=True).values
    for t, nd, nw, yr in zip(times, week_mean_ndvi, week_mean_ndwi, times.year):
        ts_rows.append({"date": t.date().isoformat(), "year": int(yr), "ndvi_median": _f(nd), "ndwi_median": _f(nw)})

    # --- per-year, per-pixel JJA median composite (grid.json) + ranking ---
    year_rows, grid_data = [], {}
    for year in years:
        season_mask = (times.year == year) & np.isin(months, SEASON_MONTHS)
        idx = np.where(season_mask)[0]
        n_dates = len(idx)
        if n_dates == 0:
            continue
        ndvi_season = ds["NDVI"].isel({TIME_DIM: idx}).median(dim=TIME_DIM, skipna=True).values.ravel()
        ndwi_season = ds["NDWI"].isel({TIME_DIM: idx}).median(dim=TIME_DIM, skipna=True).values.ravel()
        grid_data[year] = {"ndvi": [_f(v, 3) for v in ndvi_season], "ndwi": [_f(v, 3) for v in ndwi_season]}

        v_ndvi, v_ndwi = ndvi_season[np.isfinite(ndvi_season)], ndwi_season[np.isfinite(ndwi_season)]
        if not len(v_ndvi):
            continue
        yr_ts = [r for r in ts_rows if r["year"] == year and r["ndvi_median"] is not None]
        peak = max(yr_ts, key=lambda r: r["ndvi_median"]) if yr_ts else {"ndvi_median": None, "date": None}
        year_rows.append({
            "year": year, "n_dates_jja": n_dates,
            "ndvi_jja_mean": _f(np.nanmean(v_ndvi)), "ndwi_jja_mean": _f(np.nanmean(v_ndwi)),
            "ndvi_peak_date": peak["date"], "low_confidence": n_dates < MIN_SEASON_DATES,
        })

    if not year_rows:
        raise SystemExit("No usable years - check network/openEO access and alert_bbox.")

    ys = pd.DataFrame(year_rows).set_index("year")
    ok = ~ys.low_confidence
    ys["score"] = np.nan
    ys.loc[ok, "score"] = zscore(ys.loc[ok, "ndvi_jja_mean"]) + zscore(ys.loc[ok, "ndwi_jja_mean"])
    best, worst = int(ys.score.idxmax()), int(ys.score.idxmin())
    ys["flag"] = ""
    ys.loc[best, "flag"], ys.loc[worst, "flag"] = "best", "worst"

    west, south, east, north = bbox
    center_lat = (south + north) / 2
    size_km = (east - west) * 111.320 * np.cos(np.radians(center_lat))

    grid = {
        "meta": {
            # NOT the raw `years` (every calendar year with ANY week of
            # data) - a year with zero clear JJA weeks (e.g. thin early-
            # archive coverage) never gets a grid_data[year] entry, so
            # listing it here too would have the frontend index into a
            # missing dict key. Only years actually present in grid_data.
            "synthetic": False, "source": "Real Sentinel-2 L2A (Copernicus Data Space Ecosystem, openEO)",
            "cell_m": 10, "nx": int(ds.sizes["x"]), "ny": int(ds.sizes["y"]), "years": sorted(grid_data.keys()),
            "best": best, "worst": worst, "season": "JJA median composite",
        },
        "lon": [round(v, 6) for v in lon], "lat": [round(v, 6) for v in lat], "data": grid_data,
    }
    out_dir = Path("docs") / "sensors" / "data" / args.client / "s2"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "grid.json").write_text(json.dumps(grid, allow_nan=False), encoding="utf-8")

    yearly_stats = {
        "best": best, "worst": worst, "method": "z(NDVI JJA mean) + z(NDWI JJA mean)",
        "timeseries": ts_rows,
        "years": [{**row, "score": _f(ys.loc[row["year"], "score"], 2), "flag": ys.loc[row["year"], "flag"]}
                   for row in year_rows],
    }
    (out_dir / "yearly_stats.json").write_text(json.dumps(yearly_stats, allow_nan=False), encoding="utf-8")

    # --- block-downsampled weekly grid (weekly_grid.json) for within-year dynamics ---
    ny, nx = ds.sizes["y"], ds.sizes["x"]
    lon2d, lat2d = np.asarray(lon).reshape(ny, nx), np.asarray(lat).reshape(ny, nx)
    block_lon, block_lat = block_mean(lon2d, BLOCK).ravel(), block_mean(lat2d, BLOCK).ravel()

    weeks, weekly_data = [], {}
    for i, t in enumerate(times):
        week_label = t.date().isoformat()
        ndvi_2d = ds["NDVI"].isel({TIME_DIM: i}).values
        ndwi_2d = ds["NDWI"].isel({TIME_DIM: i}).values
        weeks.append(week_label)
        weekly_data[week_label] = {
            "ndvi": [_f(v, 3) for v in block_mean(ndvi_2d, BLOCK).ravel()],
            "ndwi": [_f(v, 3) for v in block_mean(ndwi_2d, BLOCK).ravel()],
        }
    weekly_grid = {
        "meta": {
            "cell_m": BLOCK * 10, "nx": -(-nx // BLOCK), "ny": -(-ny // BLOCK),
            "weeks": weeks, "years": years, "source": grid["meta"]["source"],
        },
        "lon": [round(v, 6) for v in block_lon], "lat": [round(v, 6) for v in block_lat],
        "data": weekly_data,
    }
    (out_dir / "weekly_grid.json").write_text(json.dumps(weekly_grid, allow_nan=False), encoding="utf-8")

    # --- weekly quicklook imagery for historical.html's slider (plot-clipped) ---
    plot_gdf = load_plot(config.PLOT_SHAPEFILE)
    ds_plot = clip_to_geometry(ds, plot_gdf)
    imagery_window = min(IMAGERY_WEEKS, len(times))
    imagery_weeks = [t.date().isoformat() for t in times[-imagery_window:]]
    print(f"Rendering weekly imagery (NDVI + NDWI quicklooks, last {imagery_window} weeks) ...")
    imagery = {"weeks": imagery_weeks, "ndvi": [], "ndwi": []}
    for i in range(len(times) - imagery_window, len(times)):
        w = times[i].date().isoformat()
        imagery["ndvi"].append(png_data_uri(ds_plot["NDVI"].values[i], "RdYlGn", -0.1, 1.0, f"NDVI - week of {w}", "NDVI"))
        imagery["ndwi"].append(png_data_uri(ds_plot["NDWI"].values[i], "BrBG", -0.3, 0.3, f"NDWI - week of {w}", "NDWI"))
    weekly_imagery_path = config.OUTPUT_DIR / "weekly_imagery.json"
    weekly_imagery_path.write_text(json.dumps(imagery, allow_nan=False), encoding="utf-8")

    print(f"Wrote {out_dir / 'grid.json'} ({len(lon)} pixels x {len(years)} years),")
    print(f"      {out_dir / 'yearly_stats.json'} ({len(ts_rows)} weekly points),")
    print(f"      {out_dir / 'weekly_grid.json'} ({len(block_lon)} cells x {len(weeks)} weeks), and")
    print(f"      {weekly_imagery_path} ({len(imagery['ndvi'])} NDVI + {len(imagery['ndwi'])} NDWI quicklooks, "
          f"{weekly_imagery_path.stat().st_size / 1024:.0f} KB).")
    print(f"AOI size ~ {size_km:.2f} x {size_km:.2f} km, best year {best}, worst year {worst}.")


if __name__ == "__main__":
    main()
