"""Shared listing helpers for medegen_urinals_monitoring tools.

Provides the shift window, SQL queries, and timestamp parser that both
monitor_list.py and sort_frames.py use.  Nothing here connects to the
database or S3; callers supply those resources.

Each incomplete_box row stores its own video at meta.s3_video. Callers
use that URL directly.
"""
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
UTC = ZoneInfo("UTC")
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
    pd.meta->>'s3_video' AS s3_video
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
pd.meta->>'s3_video' AS s3_video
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

_VIDEO_SELECT = "pd.meta->>'s3_video' AS s3_video"


def select_image_url(sql: str) -> str:
    """Return *sql* with the s3_video column replaced by pd.image_url.

    The WHERE clause and parameter order stay the same. Callers print the
    column as-is.
    """
    if sql.count(_VIDEO_SELECT) != 1:
        raise ValueError("query does not select s3_video exactly once")
    return sql.replace(_VIDEO_SELECT, "pd.image_url")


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
