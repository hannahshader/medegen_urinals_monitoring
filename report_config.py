"""Configuration for the daily PDF report.

Follows the constant.py style: plain Python module, repo-relative paths,
env override for the output directory. No I/O at import time.
"""

import os
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

REPORT_TZ = ZoneInfo("America/Chicago")

# Shift windows as America/Chicago times of day.
# A shift whose end time-of-day <= start time-of-day crosses midnight
# (the end falls on the next calendar day).
SHIFTS = {
    1: (time(6, 30),  time(14, 30)),
    2: (time(14, 30), time(22, 0)),
    3: (time(22, 30), time(6, 30)),
}

# Daily anchor time (CT). Reports are keyed on the anchor date at this time.
DAILY_REPORT_TIME = time(22, 30)

# Output directory for generated PDFs.
# Overridable by the REPORT_OUTPUT_DIR environment variable so no
# machine-specific absolute path is hard-coded (portability guardrail).
_default_output_dir = Path(__file__).resolve().parent / "reports"
REPORT_OUTPUT_DIR = Path(os.environ.get("REPORT_OUTPUT_DIR", str(_default_output_dir)))

# ---------------------------------------------------------------------------
# Delivery constants (Steps 13–16)
# ---------------------------------------------------------------------------

# Destination email for the daily PDF.
REPORT_EMAIL = "hannah@tristar.ai"

# Path to the gdrive_video_share library config (repo-relative; no inline secrets).
GDRIVE_CONFIG_PATH = Path(__file__).resolve().parent / "config.toml"

# Local PDF retention: delete reports whose anchor date is this many days old.
REPORT_RETENTION_DAYS = 7
