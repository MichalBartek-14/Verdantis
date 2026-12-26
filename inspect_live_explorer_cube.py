"""
Manual inspection tool for the weekly Sentinel-2 cube
build_live_explorer_grid.py downloads and caches at
outputs/<slug>/live_explorer_weekly.nc - for when a farmer/client asks for
the concrete imagery behind one specific date, not just the aggregated
JSON stats the live dashboard shows. Reads the already-cached .nc
straight off disk - no openEO call, no network, nothing published to
docs/.

What this does and doesn't give you: every time step in that cube is
already a per-WEEK median composite (aggregate_temporal_period(period=
"week", ...) - see build_live_explorer_grid.py), not the single raw
Sentinel-2 scene for one exact acquisition date. Most weeks over Valice's
small alert_bbox only have 0-1 clear scene anyway, so in practice a week's
composite usually *is* that week's one scene, but this script cannot give
you a specific capture TIME, only the week a requested date falls into -
be upfront about that if a client asks for "the image from Tuesday the
14th" specifically.

Dependencies: everything here is already in requirements.txt (xarray,
rioxarray, matplotlib, pandas, numpy) - nothing extra to install.

Usage:
    python inspect_live_explorer_cube.py --client valice --list
    python inspect_live_explorer_cube.py --client valice --date 2023-07-10
    python inspect_live_explorer_cube.py --client valice --date 2023-07-10 --show
    python inspect_live_explorer_cube.py --client valice --date 2023-07-10 --out my_week.png

Setup: run build_live_explorer_grid.py --client <slug> at least once first
(this script only reads its cache, never downloads).
"""
import argparse
from pathlib import Path

import matplotlib.pyplot as plt
import pandas as pd

import clients
import config
from utils.raster_analysis import open_cube, TIME_DIM


def nearest_week(times: pd.DatetimeIndex, requested: pd.Timestamp) -> int:
    """Index of the time step whose week-start date is closest to
    `requested` - cube time steps are weekly, so an exact match isn't
    guaranteed for an arbitrary date."""
    deltas = (times - requested).to_series().abs()
    return int(deltas.values.argmin())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--client", required=True)
    ap.add_argument("--list", action="store_true", help="print every cached week's date and exit")
    ap.add_argument("--date", help="YYYY-MM-DD - the nearest cached week is used")
    ap.add_argument("--out", help="PNG path (default: outputs/<slug>/inspect_<date>.png)")
    ap.add_argument("--show", action="store_true", help="also open an interactive matplotlib window")
    args = ap.parse_args()

    clients.apply_client_overrides(config, clients.load_client(args.client))
    nc_path = config.OUTPUT_DIR / "live_explorer_weekly.nc"
    if not nc_path.exists():
        raise SystemExit(f"No cached cube at {nc_path} - run build_live_explorer_grid.py --client {args.client} first.")

    ds = open_cube(nc_path)
    times = pd.to_datetime(ds[TIME_DIM].values)

    if args.list:
        for t in times:
            print(t.date().isoformat())
        return

    if not args.date:
        raise SystemExit("Pass --date YYYY-MM-DD (or --list to see what's available).")

    requested = pd.Timestamp(args.date)
    i = nearest_week(times, requested)
    actual_date = times[i].date().isoformat()
    if actual_date != args.date:
        print(f"No exact week for {args.date} - showing the nearest cached week, starting {actual_date}.")

    ndvi = ds["NDVI"].isel({TIME_DIM: i}).values
    ndwi = ds["NDWI"].isel({TIME_DIM: i}).values

    fig, axes = plt.subplots(1, 2, figsize=(11, 5.5))
    im0 = axes[0].imshow(ndvi, cmap="RdYlGn", vmin=0.0, vmax=0.9)
    axes[0].set_title(f"NDVI - week of {actual_date}")
    axes[0].set_xticks([]); axes[0].set_yticks([])
    fig.colorbar(im0, ax=axes[0], fraction=0.046, pad=0.04)

    im1 = axes[1].imshow(ndwi, cmap="BrBG", vmin=-0.3, vmax=0.5)
    axes[1].set_title(f"NDWI - week of {actual_date}")
    axes[1].set_xticks([]); axes[1].set_yticks([])
    fig.colorbar(im1, ax=axes[1], fraction=0.046, pad=0.04)

    fig.suptitle(f"{args.client} - live explorer cube - requested {args.date}")
    fig.tight_layout()

    out_path = Path(args.out) if args.out else config.OUTPUT_DIR / f"inspect_{actual_date}.png"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=140)
    print(f"Saved: {out_path}")

    if args.show:
        plt.show()
    plt.close(fig)


if __name__ == "__main__":
    main()
