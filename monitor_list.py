#!/usr/bin/env python3
"""Usage: python monitor_list.py 1                 # shift 1, today (Central)
          python monitor_list.py 3 2026-11-24
          python monitor_list.py 1 --first-2h      # first 2 hours of the shift
          python monitor_list.py 1 --image-url     # print image_url, not s3_video
          python monitor_list.py 1 --counts        # total rows and incomplete_box count
          python monitor_list.py --timestamp 2026-11-24T10:15:00 --tz central
          python monitor_list.py --timestamp 2026-11-24T11:15:00 --tz ny
          python monitor_list.py --timestamp 2026-11-24T16:15:00 --tz utc
"""
import argparse, sys, psycopg2
from datetime import datetime, date
from constant import DB_CONFIG
from incomplete_videos import (
    CT, TZS, TIMESTAMP_MATCH_SECONDS,
    window, SQL, SQL_AT, SQL_COUNTS, SQL_AT_COUNTS,
    parse_timestamp, select_image_url,
)


def print_videos(rows):
    """Print one tab-separated line per incomplete_box row.

    The last column is that row's s3_video (or image_url when requested).
    A null column prints as an empty field.
    """
    for row in rows:
        print("\t".join("" if value is None else str(value) for value in row))

def print_counts(row):
    if row is None:
        raise SystemExit("count query returned no row")
    total, incomplete_box = row
    print(f"total: {total}")
    print(f"incomplete_box: {incomplete_box}")

def main():
    p = argparse.ArgumentParser()
    p.add_argument("shift", type=int, nargs="?")
    p.add_argument("day", nargs="?", type=date.fromisoformat)
    p.add_argument("--first-2h", action="store_true",
                   help="only videos from the first 2 hours of the shift")
    p.add_argument("--image-url", action="store_true",
                   help="print pd.image_url instead of meta.s3_video")
    p.add_argument("--counts", action="store_true",
                   help="print how many plastic_defect rows are in the window "
                        "and how many include incomplete_box")
    p.add_argument("--timestamp",
                   help="find videos with start_time <= this instant <= end_time")
    p.add_argument("--tz", choices=(*TZS,),
                   help="timezone of --timestamp: ny (New York), central, or utc")
    args = p.parse_args()

    if args.counts and args.image_url:
        p.error("--counts cannot be combined with --image-url")

    if args.timestamp:
        if args.shift is not None or args.day is not None or args.first_2h:
            p.error("--timestamp replaces shift, day, and --first-2h")
        if not args.tz:
            p.error("--timestamp requires --tz {ny,central,utc}")
        moment = parse_timestamp(args.timestamp, args.tz)
        print(f"# {args.timestamp} {args.tz} -> {moment.isoformat()}", file=sys.stderr)
        if args.counts:
            sql, params = SQL_AT_COUNTS, (moment, moment, moment, TIMESTAMP_MATCH_SECONDS)
        else:
            sql, params = SQL_AT, (moment, moment, moment, TIMESTAMP_MATCH_SECONDS)
    else:
        if args.shift is None:
            p.error("shift is required (or pass --timestamp and --tz)")
        if args.tz is not None:
            p.error("--tz is only used with --timestamp")
        day = args.day or datetime.now(CT).date()
        start, end = window(args.shift, day, args.first_2h)
        if args.counts:
            sql, params = SQL_COUNTS, (start, end)
        else:
            sql, params = SQL, (start, end)
    if args.image_url:
        sql = select_image_url(sql)

    conn = psycopg2.connect(**DB_CONFIG)
    with conn.cursor() as cur:
        if args.timestamp:
            cur.execute("SET TIME ZONE 'UTC'")
        cur.execute(sql, params)
        if args.counts:
            print_counts(cur.fetchone())
            return
        rows = cur.fetchall()
    print_videos(rows)

if __name__ == "__main__":
    main()
