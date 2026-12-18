"""Daily PDF report of incomplete-box activity grouped by shift.

Steps:
  9  — completed_shift_windows()          (this step)
  10 — data layer: REPORT_DETAIL_SQL, fetch_shift, build_report_model
  11 — PDF rendering: report_lines, render_pdf
  12 — CLI wiring: main()
  19 — unavailable-in-Drive annotations; main reordered (upload → render → email)
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from report_config import SHIFTS, REPORT_TZ

# ---------------------------------------------------------------------------
# Step 10 — Report data layer
# ---------------------------------------------------------------------------

REPORT_DETAIL_SQL = """
SELECT
    pd.meta->>'s3_video'   AS s3_video,
    pd.meta->>'start_time' AS start_time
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
ORDER BY pd.meta->>'start_time' ASC
"""

_UTC = ZoneInfo("UTC")


def video_name(s3_video):
    """Return the MP4 basename from an S3 URI, or '(no video)' for empty input."""
    if not s3_video:
        return "(no video)"
    return s3_video.rstrip("/").rsplit("/", 1)[-1]


def format_start_time(dt_ct):
    """Format a CT datetime as '01:56:18.357 AM' (zero-padded 12-hr, ms, AM/PM)."""
    ms = dt_ct.microsecond // 1000
    return dt_ct.strftime("%I:%M:%S") + f".{ms:03d} " + dt_ct.strftime("%p")


def fetch_shift(cursor, start, end):
    """Query counts and per-box detail for a shift window [start, end].

    Runs SQL_COUNTS then REPORT_DETAIL_SQL against the already-open cursor.
    Returns:
        {"total": int, "incomplete": int, "boxes": [(start_dt_ct, video_name_str), ...]}
    start_dt_ct in each box tuple is timezone-aware (America/Chicago).
    SQL handles the ascending start_time ordering; this function does not re-sort.
    """
    from incomplete_videos import SQL_COUNTS

    # 1. Total and incomplete-box counts.
    cursor.execute(SQL_COUNTS, (start, end))
    total, incomplete = cursor.fetchone()

    # 2. Per-box detail rows in start_time order (ORDER BY is in REPORT_DETAIL_SQL).
    cursor.execute(REPORT_DETAIL_SQL, (start, end))
    rows = cursor.fetchall()

    boxes = []
    for s3_video_val, start_time_str in rows:
        dt = datetime.fromisoformat(start_time_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_UTC)
        dt_ct = dt.astimezone(REPORT_TZ)
        boxes.append((dt_ct, video_name(s3_video_val)))

    return {"total": int(total), "incomplete": int(incomplete), "boxes": boxes}


def build_report_model(anchor_date, shift_rows):
    """Assemble a report model from the anchor date and per-shift query results.

    Args:
        anchor_date: date object — becomes the report's title date.
        shift_rows:  iterable of (shift_number, fetch_shift_result_dict), any order.

    Returns:
        {
            "title_date": anchor_date,
            "shifts": [{"number": n, "total": int, "incomplete": int, "boxes": [...]}, ...]
        }
    Shifts are returned in ascending shift-number order (1, 2, 3).
    """
    ordered = sorted(shift_rows, key=lambda item: item[0])
    shifts = [{"number": num, **data} for num, data in ordered]
    return {"title_date": anchor_date, "shifts": shifts}


# ---------------------------------------------------------------------------
# Step 11 — PDF rendering
# ---------------------------------------------------------------------------

def report_lines(model, unavailable_names=None):
    """Return the ordered text content of the report as a list of strings.

    Order: title, then for each shift in numeric order 1/2/3:
      - shift header: 'Shift N: {incomplete} incomplete of {total} total'
      - for each box in the shift: 'Start time: …' then 'Video name: …'
    An empty shift (no boxes) renders only its header.

    *unavailable_names* is a set of video basenames whose Drive upload failed
    or timed out.  When it is truthy and a box's ``vname`` is in it, the
    start-time line gains the suffix `` (Currently unavailable in Drive)``.
    ``None`` or an empty set produces no annotations.  A ``(no video)`` box
    is never annotated.
    """
    unavailable = unavailable_names or ()
    anchor = model["title_date"]
    lines = [f"Daily Report {anchor.strftime('%m/%d/%Y')}"]
    for shift in model["shifts"]:
        lines.append(
            f"Shift {shift['number']}: "
            f"{shift['incomplete']} incomplete of {shift['total']} total"
        )
        for dt_ct, vname in shift["boxes"]:
            start_line = f"Start time: {format_start_time(dt_ct)}"
            if (
                unavailable
                and vname != "(no video)"
                and vname in unavailable
            ):
                start_line += " (Currently unavailable in Drive)"
            lines.append(start_line)
            lines.append(f"Video name: {vname}")
    return lines


def _make_numbered_canvas_class():
    """Return a Canvas subclass that stamps '-- x of y --' footers on every page.

    Returned as a factory so the reportlab import stays inside render_pdf.
    Usage: pass the returned class as the ``canvasmaker`` argument to
    ``SimpleDocTemplate.build``.
    """
    from reportlab.pdfgen.canvas import Canvas

    class NumberedCanvas(Canvas):
        """Two-pass canvas: saves page state on showPage, writes footers in save()."""

        def __init__(self, *args, **kwargs):
            Canvas.__init__(self, *args, **kwargs)
            self._saved_page_states = []

        def showPage(self):
            # Snapshot the entire page dict before resetting for the next page.
            self._saved_page_states.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._saved_page_states)
            for page_num, state in enumerate(self._saved_page_states, start=1):
                self.__dict__.update(state)
                self._draw_page_footer(page_num, total)
                Canvas.showPage(self)
            Canvas.save(self)

        def _draw_page_footer(self, page_num, total):
            self.setFont("Helvetica", 9)
            self.drawCentredString(
                self._pagesize[0] / 2,
                0.4 * 72,  # 0.4 inch from bottom
                f"-- {page_num} of {total} --",
            )

    return NumberedCanvas


def render_pdf(model, out_path, unavailable_names=None):
    """Render *model* to a PDF at *out_path* using reportlab.

    Each page has a '-- x of y --' footer provided by _NumberedCanvas.
    *unavailable_names* is forwarded to ``report_lines``.
    """
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    from reportlab.lib.enums import TA_LEFT

    styles = getSampleStyleSheet()
    title_style = styles["Title"]
    heading_style = styles["Heading2"]
    normal_style = styles["Normal"]

    story = []
    for line in report_lines(model, unavailable_names):
        if line.startswith("Daily Report "):
            story.append(Paragraph(line, title_style))
            story.append(Spacer(1, 0.1 * inch))
        elif line.startswith("Shift "):
            story.append(Spacer(1, 0.05 * inch))
            story.append(Paragraph(line, heading_style))
        else:
            story.append(Paragraph(line, normal_style))

    doc = SimpleDocTemplate(
        str(out_path),
        pagesize=letter,
        topMargin=0.75 * inch,
        bottomMargin=0.75 * inch,
        leftMargin=1.0 * inch,
        rightMargin=1.0 * inch,
    )
    doc.build(story, canvasmaker=_make_numbered_canvas_class())


def completed_shift_windows(now, shifts=SHIFTS):
    """Return [(shift_number, start_dt, end_dt), ...] for shift numbers 1, 2, 3.

    Each entry is the latest completed instance of that shift number at *now*.
    *now* must be a timezone-aware datetime. start_dt and end_dt are
    timezone-aware (America/Chicago). A shift whose end instant equals *now*
    counts as completed (<=).

    Algorithm (per plan Shift-selection rule):
      o = 1 if the shift crosses midnight (end <= start), else 0
      k = now.date() (CT) if now.time() (CT) >= end-of-day else now.date() - 1
      start_dt = combine(k - o days, start-of-day, CT)
      end_dt   = combine(k,          end-of-day,   CT)
    """
    CT = REPORT_TZ
    now_ct = now.astimezone(CT)
    result = []
    for shift_num in sorted(shifts):
        s, e = shifts[shift_num]
        # Crosses midnight when the end time-of-day is at or before the start.
        o = 1 if e <= s else 0
        # k: calendar day (CT) on which this shift's end instant falls.
        k = now_ct.date() if now_ct.time() >= e else now_ct.date() - timedelta(days=1)
        start_dt = datetime.combine(k - timedelta(days=o), s, CT)
        end_dt = datetime.combine(k, e, CT)
        result.append((shift_num, start_dt, end_dt))
    return result


# ---------------------------------------------------------------------------
# Step 12 — CLI entry point
# ---------------------------------------------------------------------------

def main(argv=None):
    """Parse CLI arguments, build the report, write the PDF, and deliver it.

    Optional arguments:
      --date YYYY-MM-DD   Report date (default: today in America/Chicago)
      --out PATH          Output path (default: REPORT_OUTPUT_DIR/daily_report_<date>.pdf)
      --pdf-only          Write the PDF only; skip Drive upload and email

    Secrets stay out of stdout/stderr and the PDF.
    """
    import argparse
    import sys
    import psycopg2
    from datetime import date as _date
    from pathlib import Path
    from report_config import DAILY_REPORT_TIME, REPORT_OUTPUT_DIR, REPORT_TZ
    from constant import DB_CONFIG

    parser = argparse.ArgumentParser(
        description="Generate the daily incomplete-box PDF report.",
    )
    parser.add_argument(
        "--date",
        metavar="YYYY-MM-DD",
        help="Report date in America/Chicago (default: today)",
    )
    parser.add_argument(
        "--out",
        metavar="PATH",
        help="Output PDF path (default: REPORT_OUTPUT_DIR/daily_report_<date>.pdf)",
    )
    parser.add_argument(
        "--pdf-only",
        action="store_true",
        help="Write the PDF only; skip Drive upload and email",
    )
    args = parser.parse_args(argv)

    # Resolve anchor date.
    CT = REPORT_TZ
    if args.date:
        anchor_date = _date.fromisoformat(args.date)
    else:
        from datetime import datetime as _dt
        anchor_date = _dt.now(CT).date()

    # Build timezone-aware anchor instant and compute completed shift windows.
    from datetime import datetime as _dt
    anchor = _dt.combine(anchor_date, DAILY_REPORT_TIME, CT)
    shift_windows = completed_shift_windows(anchor)

    # Resolve output path.
    if args.out:
        out_path = Path(args.out)
    else:
        REPORT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        out_path = REPORT_OUTPUT_DIR / f"daily_report_{anchor_date}.pdf"

    # Ensure parent directory exists (covers --out pointing elsewhere).
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Query each shift and (unless --pdf-only) collect upload URLs on the same
    # connection so the Drive set matches the PDF's listed videos exactly.
    upload_urls = []
    conn = psycopg2.connect(**DB_CONFIG)
    try:
        with conn.cursor() as cursor:
            shift_rows = []
            for shift_num, start, end in shift_windows:
                result = fetch_shift(cursor, start, end)
                shift_rows.append((shift_num, result))
            if not args.pdf_only:
                import report_delivery
                upload_urls = report_delivery.fetch_upload_urls(cursor, shift_windows)
    finally:
        conn.close()

    model = build_report_model(anchor_date, shift_rows)

    # Upload first (unless --pdf-only) so the PDF can flag videos that
    # failed or timed out.  Per-video skips stay inside upload_videos and
    # never set delivery_ok = False.
    unavailable_names = set()
    delivery_ok = True
    client = None
    if not args.pdf_only:
        import os
        import report_delivery
        from report_config import GDRIVE_CONFIG_PATH
        from gdrive_video_share import VideoShareClient

        drive_folder_link = os.environ.get("DRIVE_FOLDER_LINK", "").strip()
        log_path = str(out_path.parent / f".drive_uploads_{anchor_date}.jsonl")
        try:
            report_delivery.require_drive_folder_link(drive_folder_link)
            client = VideoShareClient.from_config(GDRIVE_CONFIG_PATH)
            existing = report_delivery.drive_existing_names(
                client, drive_folder_link
            )
            _ids, unavailable_names = report_delivery.upload_videos(
                client, upload_urls, drive_folder_link, log_path, existing
            )
        except Exception as exc:
            print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
            delivery_ok = False

    render_pdf(model, out_path, unavailable_names)
    print(str(out_path))

    # Email the rendered PDF (unless --pdf-only, and only if setup succeeded).
    if not args.pdf_only and delivery_ok:
        from report_config import REPORT_EMAILS
        if not REPORT_EMAILS:
            print("REPORT_EMAILS is empty; no one to email the report to",
                  file=sys.stderr)
            delivery_ok = False
        # One message per recipient; a failure for one must not skip the rest.
        for addr in REPORT_EMAILS:
            try:
                msg_id = client.send_pdf_email(
                    destination_email=addr, pdf_path=str(out_path)
                )
                print(msg_id)
            except Exception as exc:
                print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
                delivery_ok = False

    # Retention (always runs, including --pdf-only).
    import report_delivery
    deleted = report_delivery.purge_old_reports(out_path.parent, anchor_date)
    for p in deleted:
        print(str(p))

    if not delivery_ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
