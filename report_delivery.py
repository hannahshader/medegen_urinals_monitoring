"""Delivery helpers for the daily PDF report.

Steps covered:
  13 — collect_upload_urls, fetch_upload_urls
  14 — require_drive_folder_link, upload_videos
  16 — purge_old_reports
  17 — drive_existing_names
  18 — per-video timeout and skip-and-continue
  19 — deliver_report retired (main orchestrates upload, render, email)

Run tests from medegen_urinals_monitoring:
    .venv/bin/python -m unittest tests.test_report_delivery -v
"""

from incomplete_videos import SQL


# ---------------------------------------------------------------------------
# Step 13 — Upload-URL list over the three completed shift windows
# ---------------------------------------------------------------------------

def collect_upload_urls(rows) -> list:
    """Return unique non-empty s3_video URLs from *rows* in first-seen order.

    *rows* is an iterable of query tuples from ``incomplete_videos.SQL``.
    That query selects ``s3_video`` as its last column, the same convention
    ``sort_frames.py`` uses (``row[-1]``).  ``None`` and empty-string values
    are silently skipped; callers are responsible for warning the operator
    about blank rows before calling this function.
    """
    seen: set = set()
    urls: list = []
    for row in rows:
        url = row[-1]
        if not url:
            continue
        if url in seen:
            continue
        seen.add(url)
        urls.append(url)
    return urls


def fetch_upload_urls(cursor, shift_windows) -> list:
    """Execute ``SQL`` once per window in *shift_windows* and return unique URLs.

    *shift_windows* is an iterable of ``(shift_num, start, end)`` triples as
    returned by ``completed_shift_windows(anchor)`` (Step 9).  The same
    ``SQL`` object imported from ``incomplete_videos`` is used so the upload
    set is identical to the PDF's listed videos.

    Duplicate URLs that appear in more than one shift window are collapsed to
    their first-seen occurrence.
    """
    all_rows: list = []
    for _shift_num, start, end in shift_windows:
        cursor.execute(SQL, (start, end))
        all_rows.extend(cursor.fetchall())
    return collect_upload_urls(all_rows)


# ---------------------------------------------------------------------------
# Step 14 — Sequential Drive uploads with a per-date skip-log
# ---------------------------------------------------------------------------

def require_drive_folder_link(link: str) -> None:
    """Raise ``ValueError`` if *link* is blank (missing or whitespace-only)."""
    if not link or not link.strip():
        raise ValueError(
            "DRIVE_FOLDER_LINK is not set; set it in .env before running delivery."
        )


def _load_skip_log(log_path) -> set:
    """Return the set of s3_url values already recorded in *log_path*.

    Returns an empty set if *log_path* does not exist.  Malformed lines are
    silently skipped so a truncated log does not block re-runs.
    """
    import json
    from pathlib import Path

    skip: set = set()
    p = Path(log_path)
    if not p.exists():
        return skip
    with p.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                url = json.loads(line).get("s3_url")
                if url:
                    skip.add(url)
            except (json.JSONDecodeError, AttributeError):
                pass
    return skip


def _upload_one(client, url, drive_folder_link, timeout_s):
    """Upload one URL, bounded by *timeout_s*.

    Runs ``client.upload_from_s3`` in a daemon thread and joins with
    *timeout_s*.  If the thread is still alive after the join, raise
    ``TimeoutError`` and abandon the daemon (it dies with the process).
    If the worker captured an exception, re-raise it.  Otherwise return
    the file id.
    """
    import threading

    box: dict = {}

    def _worker():
        try:
            box["file_id"] = client.upload_from_s3(
                s3_url=url, drive_folder_link=drive_folder_link
            )
        except Exception as exc:
            box["exc"] = exc

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join(timeout_s)
    if thread.is_alive():
        raise TimeoutError
    if "exc" in box:
        raise box["exc"]
    return box["file_id"]


def upload_videos(
    client,
    urls,
    drive_folder_link,
    log_path,
    existing_names=None,
    timeout_s=None,
) -> tuple:
    """Upload each URL, skipping Drive duplicates, skip-log hits, and failures.

    Parameters
    ----------
    client:
        A ``VideoShareClient`` (or fake in tests) with ``upload_from_s3``.
    urls:
        Iterable of non-empty S3 URLs to upload.
    drive_folder_link:
        Drive folder URL passed verbatim to ``upload_from_s3``.
    log_path:
        Path to the per-date JSONL skip-log.  Created if absent.
    existing_names:
        Filenames already present in the Drive folder.  A URL whose
        basename is in this set is skipped as available.
    timeout_s:
        Per-video upload cap in seconds.  Defaults to
        ``REPORT_UPLOAD_TIMEOUT_S`` from ``report_config``.

    Returns
    -------
    tuple[list[str], set[str]]
        ``(file_ids, unavailable)``.  *file_ids* are uploads performed on
        *this* call.  *unavailable* holds basenames that timed out or
        raised.  Skip-log hits and Drive-name hits are available and
        appear in neither collection as failures.

    Raises
    ------
    ValueError
        If *drive_folder_link* is blank.
    """
    import json
    import sys
    from pathlib import Path
    from report_config import REPORT_UPLOAD_TIMEOUT_S

    if timeout_s is None:
        timeout_s = REPORT_UPLOAD_TIMEOUT_S

    require_drive_folder_link(drive_folder_link)

    existing = set(existing_names or ())
    already = _load_skip_log(log_path)
    unavailable: set = set()
    file_ids: list = []

    with Path(log_path).open("a") as log_fh:
        for url in urls:
            name = url.rstrip("/").rsplit("/", 1)[-1]
            if url in already or name in existing:
                print(f"skip {name}: already present", file=sys.stderr)
                continue
            try:
                fid = _upload_one(client, url, drive_folder_link, timeout_s)
                log_fh.write(json.dumps({"s3_url": url, "file_id": fid}) + "\n")
                log_fh.flush()
                file_ids.append(fid)
                existing.add(name)
            except Exception as exc:
                print(
                    f"skip {name}: {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
                unavailable.add(name)
                continue

    return (file_ids, unavailable)


# ---------------------------------------------------------------------------
# Step 16 — Delete local reports a week old
# ---------------------------------------------------------------------------

def purge_old_reports(output_dir, anchor_date, retention_days=None) -> list:
    """Delete local report files whose filename date is at or before the cutoff.

    Deletes files whose names match:
      daily_report_YYYY-MM-DD.pdf
      .drive_uploads_YYYY-MM-DD.jsonl
    when the filename date <= anchor_date - retention_days.

    Other filenames in *output_dir* are left untouched.  Missing *output_dir*
    is a no-op (returns an empty list).

    Parameters
    ----------
    output_dir:
        Directory to scan.
    anchor_date:
        ``datetime.date`` of the current run.
    retention_days:
        How many days to keep.  Defaults to ``REPORT_RETENTION_DAYS`` from
        ``report_config`` (7).

    Returns
    -------
    list[pathlib.Path]
        Paths that were deleted.
    """
    import re
    from datetime import date as _date, timedelta
    from pathlib import Path
    from report_config import REPORT_RETENTION_DAYS

    if retention_days is None:
        retention_days = REPORT_RETENTION_DAYS

    output_dir = Path(output_dir)
    if not output_dir.exists():
        return []

    cutoff = anchor_date - timedelta(days=retention_days)
    _PAT = re.compile(
        r'^(daily_report|\.drive_uploads)_(\d{4}-\d{2}-\d{2})(\.pdf|\.jsonl)$'
    )

    deleted = []
    for p in sorted(output_dir.iterdir()):
        m = _PAT.match(p.name)
        if not m:
            continue
        try:
            file_date = _date.fromisoformat(m.group(2))
        except ValueError:
            continue
        if file_date <= cutoff:
            p.unlink()
            deleted.append(p)

    return deleted


# ---------------------------------------------------------------------------
# Step 17 — List filenames already present in the Drive folder
# ---------------------------------------------------------------------------

def drive_existing_names(client, drive_folder_link) -> set:
    """Return the set of filenames currently in the Drive folder.

    Lists the folder once with a paginated ``files().list`` call, following
    ``nextPageToken`` until it is absent.  Names are the Drive filenames as
    stored (case-sensitive).  The library has no public list-folder method, so
    this reads ``client._drive._service`` (the Drive v3 service).

    Parameters
    ----------
    client:
        A ``VideoShareClient`` (or fake in tests) exposing ``_drive._service``.
    drive_folder_link:
        Drive folder URL or bare folder ID accepted by
        ``parse_drive_folder_link``.

    Returns
    -------
    set[str]
        Every ``name`` returned across all pages.  An empty folder yields an
        empty set.
    """
    from gdrive_video_share.links import parse_drive_folder_link

    folder_id = parse_drive_folder_link(drive_folder_link)
    service = client._drive._service
    names: set = set()
    token = None
    while True:
        response = service.files().list(
            q=f"'{folder_id}' in parents and trashed=false",
            fields="nextPageToken, files(name)",
            spaces="drive",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
            pageToken=token,
        ).execute()
        for f in response.get("files", []):
            names.add(f["name"])
        token = response.get("nextPageToken")
        if not token:
            break
    return names
