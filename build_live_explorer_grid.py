"""
Builds the real-Sentinel-2 per-pixel yearly grid behind
docs/sensors/live-dashboard-<slug>.html's "draw your own area" tool - the
same idea as docs/sensors/live-dashboard-groningen.html (grid.json +
yearly_stats.json), but pulled through this repo's own openEO/CDSE
pipeline (utils/openeo_client.py, utils/cloud_masking.py, utils/indices.py)
instead of reference/fop-groningen's separate STAC/rasterio toolchain.

Deliberately NOT clipped to the client's plot polygon - same "any bbox,
not just the plot" posture as bfast_alert.py - because the whole point of
this grid is to let a user draw an arbitrary rectangle/polygon anywhere
inside config.ALERT_BBOX and get real per-pixel stats back, not just the
plot shape.

Pulls one multi-year monthly NDVI/NDMI cube (cached + re-pulled on
staleness, same pattern as pilot_historical_analysis.py), then locally
collapses it to one JJA (Jun-Aug) median composite per pixel per year -
"typical summer canopy condition that year" - and ranks years the same
way reference/fop-groningen/scripts/s2_yearly_analysis.py does (z(NDVI
JJA mean) + z(NDMI JJA mean)).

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
from utils.indices import ndvi_band, ndmi_band, combine_as_bands
from utils.raster_analysis import open_cube, TIME_DIM
from utils.downloads import download_to_path

YEARS_BACK = 8          # how many past years to rank, plus the current one
SEASON_MONTHS = (6, 7, 8)  # JJA = same "growing-season condition" window as
                            # reference/fop-groningen's s2_yearly_analysis.py
MIN_SEASON_DATES = 2       # below this a year is flagged low_confidence


def build_monthly_cube(connection, bbox, temporal_extent):
    spatial_extent = {"west": bbox[0], "south": bbox[1], "east": bbox[2], "north": bbox[3], "crs": "EPSG:4326"}
    raw = connection.load_collection(
        config.COLLECTION_ID, spatial_extent=spatial_extent, temporal_extent=temporal_extent,
        bands=["B04", "B08", "B8A", "B11"], max_cloud_cover=config.MAX_CLOUD_COVER,
    )
    cloud_mask = build_cloud_mask(connection, bbox, temporal_extent)
    masked = apply_cloud_mask(raw, cloud_mask)
    indices = combine_as_bands(NDVI=ndvi_band(masked), NDMI=ndmi_band(masked))
    return indices.aggregate_temporal_period(period="month", reducer=config.MONTHLY_REDUCER)


def pixel_lonlat(ds):
    """Pixel-center (lon, lat) for every cell of the cube's native (UTM)
    grid - CDSE returns the grid in the tile's UTM CRS, not degrees (see
    utils/raster_analysis.open_cube's docstring)."""
    transformer = pyproj.Transformer.from_crs(ds.rio.crs.to_string(), "EPSG:4326", always_xy=True)
    xx, yy = np.meshgrid(ds["x"].values, ds["y"].values)
    lon, lat = transformer.transform(xx.ravel(), yy.ravel())
    return lon, lat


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
    expected_last_month = pd.Period(end, freq="M") - 1

    out_netcdf = config.OUTPUT_DIR / "live_explorer_monthly.nc"
    stale = True
    if out_netcdf.exists():
        cached_last_month = pd.Period(str(open_cube(out_netcdf)[TIME_DIM].values[-1])[:7], freq="M")
        stale = cached_last_month < expected_last_month
        print(("Re-pulling - " if stale else "Reusing cached ") + f"{out_netcdf} (cached through {cached_last_month}).")

    if stale:
        print(f"Connecting to {config.OPENEO_BACKEND_URL} ...")
        connection = connect(config.OPENEO_BACKEND_URL)
        print(f"Building request for {temporal_extent[0]} to {temporal_extent[1]} over the client's alert_bbox ...")
        cube = build_monthly_cube(connection, bbox, temporal_extent)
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

    ts_rows, year_rows, data = [], [], {}
    for year in years:
        year_mask = times.year == year
        ndvi_y = ds["NDVI"].isel({TIME_DIM: np.where(year_mask)[0]})
        ndmi_y = ds["NDMI"].isel({TIME_DIM: np.where(year_mask)[0]})
        year_times = times[year_mask]
        med_ndvi = ndvi_y.mean(dim=("x", "y"), skipna=True).values
        med_ndmi = ndmi_y.mean(dim=("x", "y"), skipna=True).values
        for t, nd, nm in zip(year_times, med_ndvi, med_ndmi):
            ts_rows.append({"date": t.date().isoformat(), "year": year, "ndvi_median": _f(nd), "ndmi_median": _f(nm)})

        season_mask = year_mask & np.isin(months, SEASON_MONTHS)
        idx = np.where(season_mask)[0]
        n_dates = len(idx)
        if n_dates == 0:
            continue
        ndvi_season = ds["NDVI"].isel({TIME_DIM: idx}).median(dim=TIME_DIM, skipna=True).values.ravel()
        ndmi_season = ds["NDMI"].isel({TIME_DIM: idx}).median(dim=TIME_DIM, skipna=True).values.ravel()
        data[year] = {
            "ndvi": [_f(v, 3) for v in ndvi_season],
            "ndmi": [_f(v, 3) for v in ndmi_season],
        }
        v_ndvi = ndvi_season[np.isfinite(ndvi_season)]
        v_ndmi = ndmi_season[np.isfinite(ndmi_season)]
        if not len(v_ndvi):
            continue
        yr_ts = [r for r in ts_rows if r["year"] == year and r["ndvi_median"] is not None]
        peak = max(yr_ts, key=lambda r: r["ndvi_median"]) if yr_ts else {"ndvi_median": None, "date": None}
        year_rows.append({
            "year": year, "n_dates_jja": n_dates,
            "ndvi_jja_mean": _f(np.nanmean(v_ndvi)), "ndmi_jja_mean": _f(np.nanmean(v_ndmi)),
            "ndvi_peak_date": peak["date"], "low_confidence": n_dates < MIN_SEASON_DATES,
        })

    if not year_rows:
        raise SystemExit("No usable years - check network/openEO access and alert_bbox.")

    ys = pd.DataFrame(year_rows).set_index("year")
    ok = ~ys.low_confidence
    ys["score"] = np.nan
    ys.loc[ok, "score"] = zscore(ys.loc[ok, "ndvi_jja_mean"]) + zscore(ys.loc[ok, "ndmi_jja_mean"])
    best, worst = int(ys.score.idxmax()), int(ys.score.idxmin())
    ys["flag"] = ""
    ys.loc[best, "flag"], ys.loc[worst, "flag"] = "best", "worst"

    west, south, east, north = bbox
    center_lat = (south + north) / 2
    size_km = (east - west) * 111.320 * np.cos(np.radians(center_lat))

    grid = {
        "meta": {
            "synthetic": False, "source": "Real Sentinel-2 L2A (Copernicus Data Space Ecosystem, openEO)",
            "cell_m": 10, "nx": int(ds.sizes["x"]), "ny": int(ds.sizes["y"]), "years": years, "best": best, "worst": worst,
            "season": "JJA median composite",
        },
        "lon": [round(v, 6) for v in lon], "lat": [round(v, 6) for v in lat], "data": data,
    }
    out_dir = Path("docs") / "sensors" / "data" / args.client / "s2"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "grid.json").write_text(json.dumps(grid, allow_nan=False), encoding="utf-8")

    yearly_stats = {
        "best": best, "worst": worst, "method": "z(NDVI JJA mean) + z(NDMI JJA mean)",
        "timeseries": ts_rows,
        "years": [{**row, "score": _f(ys.loc[row["year"], "score"], 2), "flag": ys.loc[row["year"], "flag"]}
                   for row in year_rows],
    }
    (out_dir / "yearly_stats.json").write_text(json.dumps(yearly_stats, allow_nan=False), encoding="utf-8")
    print(f"Wrote {out_dir / 'grid.json'} ({len(lon)} pixels x {len(years)} years) and yearly_stats.json.")
    print(f"AOI size ~ {size_km:.2f} x {size_km:.2f} km, best year {best}, worst year {worst}.")


if __name__ == "__main__":
    main()
