"""
NAME: lf_interop_reset_summary.py

PURPOSE:
    Merge the reconnect summary CSVs written by lf_interop_port_reset_test.py
    (one per run) into a single CSV with one row per client.

EXAMPLE:
    python3 lf_interop_reset_summary.py --summary_dir ./reset_summaries --output all_runs.csv
    python3 lf_interop_reset_summary.py --summary_dir ./reset_summaries --since 2h
"""
import argparse
import csv
import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)


def duration_to_seconds(text):
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    return int(text[:-1]) * units[text[-1]] if text[-1] in units else int(text)


def merge_summaries(summary_dir, since_sec=None):
    """Read every reconnect_summary_*.csv in SUMMARY_DIR and group the rows by client.

    -> {"1.29.en0": [{"Average (s)": "4.2", ...}, ...]}"""
    merged = {}
    now = time.time()
    for path in sorted(Path(summary_dir).glob("reconnect_summary_*.csv")):
        if since_sec and now - path.stat().st_mtime > since_sec:
            continue
        with path.open(newline="") as handle:
            for row in csv.DictReader(handle):
                merged.setdefault(row["Client"], []).append(row)
    return merged


def write_merged(merged, output):
    """Write one row per client: runs seen, best and worst average, total failures."""
    with open(output, "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["Client", "Runs", "Best average (s)", "Worst average (s)", "Failed resets"])
        for client, rows in sorted(merged.items()):
            averages = [float(r["Average (s)"]) for r in rows if r["Average (s)"] not in ("", "-")]
            failed = sum(int(r["Failed"]) for r in rows)
            writer.writerow([client, len(rows),
                             min(averages) if averages else "-",
                             max(averages) if averages else "-",
                             failed])


def main():
    help_summary = "Merge the reconnect summary CSVs of several port reset runs into one CSV."
    parser = argparse.ArgumentParser(prog="lf_interop_reset_summary.py", description=__doc__,
                                     formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--summary_dir", required=False, help="folder with reconnect_summary_*.csv files")
    parser.add_argument("--output", default="reconnect_summary_all.csv", help="CSV file to write")
    parser.add_argument("--since", default=None, help="only runs newer than this, e.g. 30m, 2h, 1d")
    parser.add_argument("--help_summary", action="store_true", help="Show summary of what this script does")
    args = parser.parse_args()
    if args.help_summary:
        print(help_summary)
        return
    if not args.summary_dir:
        parser.error("--summary_dir is required")
    merged = merge_summaries(args.summary_dir, duration_to_seconds(args.since) if args.since else None)
    write_merged(merged, args.output)
    logger.info("wrote %d client(s) to %s", len(merged), args.output)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
