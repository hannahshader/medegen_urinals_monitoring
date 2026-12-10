"""Shared listing helpers for medegen_urinals_monitoring tools.

Provides the shift window, SQL queries, timestamp parser, and S3 URI
iterator that both monitor_list.py and sort_frames.py use.  Nothing here
connects to the database or S3; callers supply those resources.
"""
from datetime import datetime, date, time, timedelta
from typing import Iterator
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
UTC = ZoneInfo("UTC")
BUCKET = "tristar-ai"
# Defect rows are stored a few seconds after end_time, and the clock time
# shown for a defect is that timestamp rounded down to the second.
TIMESTAMP_MATCH_SECONDS = 2

TZS = {
    "ny": ZoneInfo("America/New_York"),
    "central": CT,
    "utc": UTC,
}


def window(shift: int, day: date, first_two_hours: bool = False):
    at = lambda dd, h, m: datetime.combine(dd, time(h, m), CT)
    start, end = {
        1: (at(day, 6, 30), at(day, 14, 30)),
        2: (at(day, 14, 30), at(day, 22, 0)),
        3: (at(day, 22, 30), at(day + timedelta(1), 6, 30)),
    }[shift]
    if first_two_hours:
        end = start + timedelta(hours=2)
    return start, end


SQL = """
SELECT
    pd.meta->>'start_time' AS start_time,
    pd.meta->>'s3_video_bucket' AS bucket
FROM plastic_defect pd
WHERE
    (
        (pd.team_id = 28 AND pd.factory_id = 76 AND pd.station_id = 1)
        OR (pd.team_id = 7 AND pd.factory_id = 49 AND pd.station_id = 2)
        OR (pd.team_id = 7 AND pd.factory_id = 49 AND pd.station_id = 1)
    )
    AND pd.deleted_at IS NULL
    AND pd.defect_types @> ARRAY['incomplete_box']
    AND pd."timestamp" >= %s
    AND pd."timestamp" <= %s
ORDER BY pd."timestamp" DESC
"""

SQL_AT = """
SELECT pd.meta->>'start_time', pd.meta->>'end_time', pd.meta->>'s3_video_bucket' as bucket
FROM plastic_defect pd
WHERE
    (
        (pd.team_id = 28 AND pd.factory_id = 76 AND pd.station_id = 1)
        OR (pd.team_id = 7 AND pd.factory_id = 49 AND pd.station_id = 2)
        OR (pd.team_id = 7 AND pd.factory_id = 49 AND pd.station_id = 1)
    )
  AND pd.deleted_at IS NULL
  AND pd.defect_types @> ARRAY['incomplete_box']
  AND (
    (
      (pd.meta->>'start_time')::timestamptz <= %s
      AND (pd.meta->>'end_time')::timestamptz >= %s
    )
    OR abs(extract(epoch FROM (pd."timestamp" - %s))) <= %s
  )
ORDER BY pd."timestamp" DESC
"""

# Same stations and window as SQL / SQL_AT, but every non-deleted row counts.
# incomplete_box is a subset, so the two numbers can be compared.
SQL_COUNTS = """
SELECT
    COUNT(*) AS total,
    COUNT(*) FILTER (
        WHERE pd.defect_types @> ARRAY['incomplete_box']
    ) AS incomplete_box
FROM plastic_defect pd
WHERE
    (
        (pd.team_id = 28 AND pd.factory_id = 76 AND pd.station_id = 1)
        OR (pd.team_id = 7 AND pd.factory_id = 49 AND pd.station_id = 2)
        OR (pd.team_id = 7 AND pd.factory_id = 49 AND pd.station_id = 1)
    )
    AND pd.deleted_at IS NULL
    AND pd."timestamp" >= %s
    AND pd."timestamp" <= %s
"""

SQL_AT_COUNTS = """
SELECT
    COUNT(*) AS total,
    COUNT(*) FILTER (
        WHERE pd.defect_types @> ARRAY['incomplete_box']
    ) AS incomplete_box
FROM plastic_defect pd
WHERE
    (
        (pd.team_id = 28 AND pd.factory_id = 76 AND pd.station_id = 1)
        OR (pd.team_id = 7 AND pd.factory_id = 49 AND pd.station_id = 2)
        OR (pd.team_id = 7 AND pd.factory_id = 49 AND pd.station_id = 1)
    )
  AND pd.deleted_at IS NULL
  AND (
    (
      (pd.meta->>'start_time')::timestamptz <= %s
      AND (pd.meta->>'end_time')::timestamptz >= %s
    )
    OR abs(extract(epoch FROM (pd."timestamp" - %s))) <= %s
  )
"""

_BUCKET_SELECT = "pd.meta->>'s3_video_bucket' as bucket"


def select_image_url(sql: str) -> str:
    """Return *sql* with the video-bucket column replaced by pd.image_url.

    The WHERE clause and parameter order stay the same. Callers print the
    column as-is; it is a URL, not an S3 prefix to list.
    """
    if sql.count(_BUCKET_SELECT) != 1:
        raise ValueError("query does not select s3_video_bucket exactly once")
    return sql.replace(_BUCKET_SELECT, "pd.image_url")


def parse_timestamp(value: str, tz_name: str) -> datetime:
    try:
        dt = datetime.fromisoformat(value)
    except ValueError as exc:
        raise SystemExit(f"timestamp must be ISO-8601, got {value!r}") from exc
    if dt.tzinfo is not None:
        raise SystemExit(
            "pass the timestamp without an offset and set --tz to ny, central, or utc"
        )
    return dt.replace(tzinfo=TZS[tz_name]).astimezone(UTC)


def iter_video_uris(prefix: str, s3) -> Iterator[str]:
    """Yield s3:// URIs for every .mp4 key under *prefix* in BUCKET.

    *prefix* is the value of the s3_video_bucket meta field, e.g.
    ``s3://tristar-ai/some/path/``.  Keys that do not end in ``.mp4``
    are silently skipped.
    """
    key_prefix = prefix.removeprefix(f"s3://{BUCKET}/")
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=key_prefix)
    for page in pages:
        for obj in page.get("Contents", []):
            if obj["Key"].endswith(".mp4"):
                yield f"s3://{BUCKET}/{obj['Key']}"
