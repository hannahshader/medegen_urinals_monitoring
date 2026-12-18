"""Delivery helpers for the daily PDF report.

Steps covered:
  13 — collect_upload_urls, fetch_upload_urls
  14 — require_drive_folder_link, upload_videos
  15 — deliver_report
  16 — purge_old_reports

Run tests from medegen_urinals_monitoring:
    .venv/bin/python -m unittest tests.test_report_delivery -v
"""

from incomplete_videos import SQL


# ---------------------------------------------------------------------------
# Step 13 — Upload-URL list over the three completed shift windows
# ---------------------------------------------------------------------------

def collect_upload_urls(rows) -> list:
    """Return unique non-empty s3_video URLs from *rows* in first-seen order.

    *rows* is an iterable of objects with an ``s3_video`` attribute or
    indexable by the string ``"s3_video"``.  ``None`` and empty-string values
    are silently skipped; callers are responsible for warning the operator
    about blank rows before calling this function.
    """
    seen: set = set()
    urls: list = []
    for row in rows:
        # Support both RealDictRow-style and tuple/namedtuple access.
        try:
            url = row["s3_video"]
        except (TypeError, KeyError):
            url = row.s3_video  # type: ignore[union-attr]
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


def upload_videos(client, urls, drive_folder_link, log_path) -> list:
    """Upload each URL not already in the skip-log to Drive.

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

    Returns
    -------
    list[str]
        File IDs of uploads performed on *this* call.  URLs that were already
        in the skip-log are omitted from the return value.

    Raises
    ------
    ValueError
        If *drive_folder_link* is blank.
    VideoShareError (or subclass)
        On the first upload failure.  URLs after the failing one are not
        attempted.
    """
    import json
    from pathlib import Path

    require_drive_folder_link(drive_folder_link)

    already_uploaded = _load_skip_log(log_path)
    file_ids: list = []

    with Path(log_path).open("a") as log_fh:
        for url in urls:
            if url in already_uploaded:
                continue
            file_id = client.upload_from_s3(
                s3_url=url, drive_folder_link=drive_folder_link
            )
            log_fh.write(json.dumps({"s3_url": url, "file_id": file_id}) + "\n")
            log_fh.flush()
            file_ids.append(file_id)

    return file_ids


# ---------------------------------------------------------------------------
# Step 15 — Email the local PDF only after uploads succeed
# ---------------------------------------------------------------------------

def deliver_report(
    client,
    urls,
    drive_folder_link,
    pdf_path,
    log_path,
    destination_email=None,
) -> str:
    """Upload all *urls* to Drive, then email *pdf_path* to *destination_email*.

    Parameters
    ----------
    client:
        A ``VideoShareClient`` (or fake in tests) with ``upload_from_s3`` and
        ``send_pdf_email``.
    urls:
        Iterable of non-empty S3 URLs to upload (may be empty; email still
        sent).
    drive_folder_link:
        Drive folder URL passed verbatim to ``upload_from_s3``.
    pdf_path:
        Local path to the PDF to attach.  Raises ``FileNotFoundError`` if the
        file does not exist — checked before any upload attempt.
    log_path:
        Path to the per-date JSONL skip-log forwarded to ``upload_videos``.
    destination_email:
        Recipient address.  Defaults to ``REPORT_EMAIL`` from
        ``report_config``.

    Returns
    -------
    str
        The Gmail message ID returned by ``send_pdf_email``.

    Raises
    ------
    FileNotFoundError
        If *pdf_path* does not exist on disk (before any upload).
    ValueError
        If *drive_folder_link* is blank (propagated from ``upload_videos``).
    VideoShareError (or subclass)
        On the first upload failure; ``send_pdf_email`` is not called.
    """
    from pathlib import Path
    from report_config import REPORT_EMAIL

    if destination_email is None:
        destination_email = REPORT_EMAIL

    if not Path(pdf_path).exists():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")

    upload_videos(client, urls, drive_folder_link, log_path)

    return client.send_pdf_email(
        destination_email=destination_email,
        pdf_path=pdf_path,
    )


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
