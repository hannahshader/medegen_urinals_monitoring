"""Key-driven labeling session and JSONL decision log for frame sorting.

Implements the key map, the append-only decision log, and the ``session``
function that offers sampled frames one at a time and records each choice.

The key source is a plain callable so this module can be tested without a
display or a browser.  ``browser_label`` drives the HTTP-based labeling UI.

Key map (documented here for reference; the window title mirrors it):
    a  — save to cup directory and advance
    d  — save to corner directory and advance
    s  — save to both directories and advance
    f  — skip current frame and all pending frames within the next 2 seconds
    g  — skip all remaining frames, write ``complete``, return ``"next"``
    h  — skip only the current frame and advance
    q  — return ``"quit"`` without writing ``complete``
"""
import hashlib
import http.server
import json
import queue
import re
import shutil
import socketserver
import sys
import tempfile
import textwrap
import threading
import webbrowser
from pathlib import Path
from typing import Callable, Literal, Optional

from sample_frames import Frame


# ---------------------------------------------------------------------------
# Filename helpers
# ---------------------------------------------------------------------------

def _make_stem(uri: str) -> str:
    """Return the sanitized object stem from an S3 URI.

    Takes the final path component, strips the ``.mp4`` suffix, and replaces
    every character outside ``[A-Za-z0-9._-]`` with ``_``.
    """
    name = uri.rstrip("/").split("/")[-1]
    if name.endswith(".mp4"):
        name = name[:-4]
    return re.sub(r"[^A-Za-z0-9._\-]", "_", name)


def _make_hash8(uri: str) -> str:
    """Return the first 8 hex characters of the SHA-256 of *uri*."""
    return hashlib.sha256(uri.encode()).hexdigest()[:8]


def make_filename(uri: str, index: int) -> str:
    """Return ``{stem}_{hash8}_{index:04d}.jpg`` for the given URI and index."""
    return f"{_make_stem(uri)}_{_make_hash8(uri)}_{index:04d}.jpg"


# ---------------------------------------------------------------------------
# Decision log
# ---------------------------------------------------------------------------

class LogError(ValueError):
    """Raised when a decision-log line is not valid JSON."""


def _read_log(log_path: Path) -> tuple[set[str], dict[str, set[int]]]:
    """Parse the decision log and return ``(complete_uris, decided_indices)``.

    ``complete_uris`` is the set of video URIs that have a ``complete``
    record.  ``decided_indices`` maps each video URI to the set of frame
    indices that already have any non-complete row.

    Raises ``LogError`` with the 1-based line number if any line is not valid
    JSON.  A malformed line is never silently skipped.
    """
    complete_uris: set[str] = set()
    decided: dict[str, set[int]] = {}

    if not log_path.exists():
        return complete_uris, decided

    with open(log_path) as fh:
        for lineno, raw in enumerate(fh, 1):
            line = raw.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise LogError(f"malformed JSONL at line {lineno}: {exc}") from exc

            video = record.get("video", "")
            action = record.get("action", "")
            if action == "complete":
                complete_uris.add(video)
            else:
                idx = record.get("index")
                if idx is not None:
                    decided.setdefault(video, set()).add(int(idx))

    return complete_uris, decided


def _append_record(log_path: Path, record: dict) -> None:
    """Append one JSON record to *log_path*, flushing immediately."""
    with open(log_path, "a") as fh:
        fh.write(json.dumps(record) + "\n")
        fh.flush()


# ---------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------

def session(
    uri: str,
    frames: list[Frame],
    get_key: Callable[[], str],
    cup_dir: Path,
    corner_dir: Path,
    log_path: Path,
    *,
    on_display: Optional[Callable[["Frame"], None]] = None,
) -> Literal["next", "quit"]:
    """Label the sampled frames of one video and record each decision.

    ``get_key`` is called once per displayed frame and must return a single
    character from the key map above.  Unrecognised characters leave the
    current frame on screen and call ``get_key`` again.

    Frames whose index already has a row in *log_path* are silently skipped;
    a URI with an existing ``complete`` row causes an immediate ``"next"``
    return without offering any frames.

    The saved file for each chosen frame is a byte copy of the JPEG extracted
    by ``sample_frames``; no legend or annotation is baked in.  ``s`` writes
    two copies with the same filename.  If the second copy fails the first is
    deleted and no row is appended.

    Returns ``"next"`` when all pending frames are decided or ``g`` is
    pressed.  Returns ``"quit"`` when the operator presses ``q``.
    """
    cup_dir = Path(cup_dir)
    corner_dir = Path(corner_dir)
    log_path = Path(log_path)

    complete_uris, decided = _read_log(log_path)
    if uri in complete_uris:
        return "next"

    already = decided.get(uri, set())
    n_frames = len(frames)

    # Frames still needing a decision, in ascending index order.
    pending = [f for f in sorted(frames, key=lambda x: x.index) if f.index not in already]

    i = 0
    while i < len(pending):
        frame = pending[i]
        if on_display is not None:
            on_display(frame)
        key = get_key()

        if key == "a":
            filename = make_filename(uri, frame.index)
            shutil.copyfile(frame.path, cup_dir / filename)
            _append_record(log_path, {
                "video": uri, "index": frame.index, "t_ms": frame.t_ms,
                "n_frames": n_frames, "action": "cup",
            })
            i += 1

        elif key == "d":
            filename = make_filename(uri, frame.index)
            shutil.copyfile(frame.path, corner_dir / filename)
            _append_record(log_path, {
                "video": uri, "index": frame.index, "t_ms": frame.t_ms,
                "n_frames": n_frames, "action": "corner",
            })
            i += 1

        elif key == "s":
            # Both copies must succeed before the row is appended.  If the
            # second fails, the first is removed so neither directory has the
            # file and no incomplete state is logged.
            filename = make_filename(uri, frame.index)
            cup_dest = cup_dir / filename
            corner_dest = corner_dir / filename
            shutil.copyfile(frame.path, cup_dest)
            try:
                shutil.copyfile(frame.path, corner_dest)
            except Exception:
                cup_dest.unlink(missing_ok=True)
                raise
            _append_record(log_path, {
                "video": uri, "index": frame.index, "t_ms": frame.t_ms,
                "n_frames": n_frames, "action": "both",
            })
            i += 1

        elif key == "h":
            # Skip only the current frame; advance one index.
            _append_record(log_path, {
                "video": uri, "index": frame.index, "t_ms": frame.t_ms,
                "n_frames": n_frames, "action": "skip",
            })
            i += 1

        elif key == "f":
            # Skip the current frame and every subsequent pending frame whose
            # source timestamp is strictly less than (current t_ms + 2000 ms).
            cutoff_ms = frame.t_ms + 2000
            while i < len(pending) and pending[i].t_ms < cutoff_ms:
                f2 = pending[i]
                _append_record(log_path, {
                    "video": uri, "index": f2.index, "t_ms": f2.t_ms,
                    "n_frames": n_frames, "action": "skip",
                })
                i += 1

        elif key == "g":
            # Skip every remaining pending frame and mark the video complete.
            while i < len(pending):
                f2 = pending[i]
                _append_record(log_path, {
                    "video": uri, "index": f2.index, "t_ms": f2.t_ms,
                    "n_frames": n_frames, "action": "skip",
                })
                i += 1
            _append_record(log_path, {"video": uri, "action": "complete"})
            return "next"

        elif key == "q":
            # Return without writing a complete row; current index has no row.
            return "quit"

        # Any other key: same frame stays on screen; loop repeats with same i.

    # All pending frames decided — mark the video complete.
    _append_record(log_path, {"video": uri, "action": "complete"})
    return "next"


# ---------------------------------------------------------------------------
# Catalog loop
# ---------------------------------------------------------------------------

def catalog_loop(
    uris: list[str],
    log_path: Path,
    fetch: Callable[[str, Path], Path],
    sample: Callable[[Path, Path], "list[Frame]"],
    label: Callable[[str, "list[Frame]"], Literal["next", "quit"]],
) -> None:
    """Download and label videos one at a time.

    For each URI in *uris*:

    1. Skip it without calling *fetch* if the decision log already has a
       ``complete`` row for it.
    2. Call ``fetch(uri, work_dir)`` where *work_dir* is a fresh temporary
       directory.  On failure, print the URI and exception to stderr, remove
       *work_dir*, and continue with the next URI.  *sample* is not called
       until *fetch* has returned successfully for the same URI.
    3. Call ``sample(mp4_path, work_dir)`` with the path returned by *fetch*.
       On failure, print the URI and exception to stderr, remove *work_dir*,
       and continue with the next URI.
    4. Call ``label(uri, frames)``.  *work_dir* is removed after *label*
       returns, whether the result is ``"next"`` or ``"quit"``.
    5. If *label* returns ``"quit"``, stop — later URIs are not fetched.
    """
    for uri in uris:
        complete_uris, _ = _read_log(log_path)
        if uri in complete_uris:
            continue

        work_dir = Path(tempfile.mkdtemp())

        # Phase 1: fetch — failure skips this URI and continues the loop.
        try:
            mp4_path = fetch(uri, work_dir)
        except Exception as exc:
            print(f"{uri}: {type(exc).__name__}: {exc}", file=sys.stderr)
            shutil.rmtree(work_dir, ignore_errors=True)
            continue

        # Phase 2: sample — failure skips this URI and continues the loop.
        try:
            frames = sample(mp4_path, work_dir)
        except Exception as exc:
            print(f"{uri}: {type(exc).__name__}: {exc}", file=sys.stderr)
            shutil.rmtree(work_dir, ignore_errors=True)
            continue

        # Phase 3: label — work_dir is always cleaned up after label returns.
        try:
            result = label(uri, frames)
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

        if result == "quit":
            break


# ---------------------------------------------------------------------------
# Key map
# ---------------------------------------------------------------------------

_KEY_MAP: dict[str, str] = {
    "a": "save to cup directory and advance",
    "d": "save to corner directory and advance",
    "s": "save to both directories and advance",
    "f": "skip current frame and all within the next 2 seconds",
    "g": "skip all remaining frames and go to next video",
    "h": "skip only the current frame and advance",
    "q": "quit (remaining frames will show up again on next run)",
}

# ---------------------------------------------------------------------------
# Browser-tab UI  (Step 5)
# ---------------------------------------------------------------------------

_state: dict = {"path": None, "meta": {}, "version": 0, "done": False}
_state_lock = threading.Lock()
_key_queue: queue.Queue = queue.Queue(maxsize=1)
_server_url: Optional[str] = None
_browser_opened: bool = False

_PAGE_HTML = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Frame Sorter</title>
<style>
  #frame { max-width: 640px; max-height: 480px; object-fit: contain; }
  body { font-family: monospace; padding: 1em; }
  #meta { margin: 0.5em 0; color: #555; }
  #banner { font-size: 1.5em; color: green; }
  table { border-collapse: collapse; margin-top: 0.5em; }
  td { padding: 2px 8px; }
  td:first-child { font-weight: bold; }
</style>
</head>
<body>
<img id="frame" src="/frame" alt="frame">
<div id="meta"></div>
<table id="legend"></table>
<p id="banner" hidden>Session complete</p>
<script>
(function () {
  var busy = false;

  function updateMeta(m) {
    var el = document.getElementById('meta');
    el.textContent =
      'Video ' + m.video_pos + '/' + m.n_videos +
      '  frame ' + m.frame_index + '/' + m.n_frames +
      '  t=' + (m.t_ms / 1000).toFixed(2) + 's';
  }

  function updateLegend(legend) {
    var tbl = document.getElementById('legend');
    tbl.innerHTML = '';
    if (!legend) return;
    legend.forEach(function (pair) {
      var tr = document.createElement('tr');
      var k = document.createElement('td');
      k.textContent = pair[0];
      var d = document.createElement('td');
      d.textContent = pair[1];
      tr.appendChild(k);
      tr.appendChild(d);
      tbl.appendChild(tr);
    });
  }

  function applyState(data) {
    if (data.done) {
      document.getElementById('frame').hidden = true;
      document.getElementById('legend').innerHTML = '';
      document.getElementById('banner').hidden = false;
    } else {
      document.getElementById('frame').src = '/frame?v=' + data.version;
      document.getElementById('frame').hidden = false;
      var m = data.meta || {};
      updateMeta(m);
      updateLegend(m.legend);
    }
  }

  document.addEventListener('DOMContentLoaded', function () {
    fetch('/meta')
      .then(function (r) { return r.json(); })
      .then(function (data) { applyState(data); });
  });

  document.addEventListener('keydown', function onKey(e) {
    if (busy) return;
    busy = true;
    fetch('/key', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key: e.key })
    })
      .then(function () { return fetch('/meta'); })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        applyState(data);
        busy = false;
      })
      .catch(function () { busy = false; });
  });
}());
</script>
</body>
</html>
"""


class _Handler(http.server.BaseHTTPRequestHandler):
    """Minimal HTTP handler for the browser labeling UI."""

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]

        if path == "/":
            body = _PAGE_HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        elif path == "/frame":
            with _state_lock:
                frame_path = _state.get("path")
            if frame_path is None:
                self.send_response(503)
                self.end_headers()
                return
            data = Path(frame_path).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        elif path == "/meta":
            with _state_lock:
                body = json.dumps(_state).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/key":
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            try:
                data = json.loads(body)
                char = str(data.get("key", ""))[:1]
            except (json.JSONDecodeError, KeyError, TypeError):
                self.send_response(400)
                self.end_headers()
                return
            try:
                _key_queue.put_nowait(char)
            except queue.Full:
                pass
            resp = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args, **kwargs) -> None:  # noqa: N802
        pass


def _start_server() -> socketserver.TCPServer:
    """Bind a TCPServer on a free port and start serving in a daemon thread.

    Sets ``_server_url`` and prints it to stderr so the operator can open it
    manually if ``webbrowser.open`` fails.  Returns the server instance.
    """
    global _server_url
    server = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    _server_url = f"http://127.0.0.1:{server.server_address[1]}"
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    print(f"# labeling server: {_server_url}", file=sys.stderr)
    return server


def browser_label(
    uri: str,
    frames: list[Frame],
    session_fn: Callable,
    *,
    log_path: Path,
    cup_dir: Path,
    corner_dir: Path,
    video_pos: int = 0,
    n_videos: int = 0,
) -> Literal["next", "quit"]:
    """Label *frames* from *uri* using the browser-tab UI.

    Updates ``_state`` for each offered frame and blocks on ``_key_queue``
    until the browser posts a keypress.  On the very first call across the
    whole session, opens the browser at ``_server_url``.
    """
    global _browser_opened

    legend = [[k, v] for k, v in _KEY_MAP.items()]

    def on_display(frame: Frame) -> None:
        global _browser_opened
        with _state_lock:
            _state["version"] += 1
            _state["path"] = str(frame.path)
            _state["done"] = False
            _state["meta"] = {
                "version": _state["version"],
                "done": False,
                "video_pos": video_pos,
                "n_videos": n_videos,
                "frame_index": frame.index,
                "n_frames": len(frames),
                "t_ms": frame.t_ms,
                "legend": legend,
            }
        if not _browser_opened and _server_url is not None:
            webbrowser.open(_server_url)
            _browser_opened = True

    def get_key() -> str:
        char = _key_queue.get()
        # Drain any extra presses that arrived while the last frame was processed.
        while True:
            try:
                _key_queue.get_nowait()
            except queue.Empty:
                break
        return char

    result = session_fn(
        uri, frames, get_key, cup_dir, corner_dir, log_path, on_display=on_display
    )
    with _state_lock:
        _state["done"] = True

    return result


# ---------------------------------------------------------------------------
# S3 download helper
# ---------------------------------------------------------------------------

def _download_object(uri: str, work_dir: Path) -> Path:
    """Download the S3 object at *uri* into *work_dir* and return its path."""
    import boto3  # noqa: PLC0415
    without_scheme = uri[len("s3://"):]
    bucket, _, key = without_scheme.partition("/")
    dest = work_dir / key.split("/")[-1]
    boto3.client("s3").download_file(bucket, key, str(dest))
    return dest


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    import argparse  # noqa: PLC0415
    import psycopg2  # noqa: PLC0415
    from datetime import date, datetime  # noqa: PLC0415
    from constant import DB_CONFIG  # noqa: PLC0415
    from incomplete_videos import (  # noqa: PLC0415
        CT, TZS, TIMESTAMP_MATCH_SECONDS,
        window as _shift_window, SQL, SQL_AT, parse_timestamp,
    )
    from sample_frames import sample_last_window  # noqa: PLC0415

    p = argparse.ArgumentParser(
        description=(
            "Keystroke labeling: sort incomplete_box video frames into "
            "cup-set and corner-set directories."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            Key map:
              a  save frame to --cup-dir and advance
              d  save frame to --corner-dir and advance
              s  save frame to both directories and advance
              f  skip current frame and all within the next 2 seconds
              g  skip all remaining frames of this video and go to next video
              h  skip only the current frame and advance
              q  quit (remaining frames will show up again on next run)
        """),
    )
    p.add_argument("shift", type=int, nargs="?")
    p.add_argument("day", nargs="?", type=date.fromisoformat)
    p.add_argument("--first-2h", action="store_true",
                   help="only videos from the first 2 hours of the shift")
    p.add_argument("--timestamp",
                   help="find videos with start_time <= this instant <= end_time")
    p.add_argument("--tz", choices=(*TZS,),
                   help="timezone of --timestamp: ny (New York), central, or utc")
    p.add_argument("--cup-dir", required=True, metavar="DIR",
                   help="directory to write cup-set frames into")
    p.add_argument("--corner-dir", required=True, metavar="DIR",
                   help="directory to write corner-set frames into")
    args = p.parse_args()

    if args.timestamp:
        if args.shift is not None or args.day is not None or args.first_2h:
            p.error("--timestamp replaces shift, day, and --first-2h")
        if not args.tz:
            p.error("--timestamp requires --tz {ny,central,utc}")
        moment = parse_timestamp(args.timestamp, args.tz)
        print(f"# {args.timestamp} {args.tz} -> {moment.isoformat()}", file=sys.stderr)
        sql, params = SQL_AT, (moment, moment, moment, TIMESTAMP_MATCH_SECONDS)
    else:
        if args.shift is None:
            p.error("shift is required (or pass --timestamp and --tz)")
        if args.tz is not None:
            p.error("--tz is only used with --timestamp")
        day = args.day or datetime.now(CT).date()
        start, end = _shift_window(args.shift, day, args.first_2h)
        sql, params = SQL, (start, end)

    cup_dir = Path(args.cup_dir)
    corner_dir = Path(args.corner_dir)
    cup_dir.mkdir(parents=True, exist_ok=True)
    corner_dir.mkdir(parents=True, exist_ok=True)
    log_path = cup_dir / ".frame_sort_decisions.jsonl"

    conn = psycopg2.connect(**DB_CONFIG)
    try:
        with conn.cursor() as cur:
            if args.timestamp:
                cur.execute("SET TIME ZONE 'UTC'")
            cur.execute(sql, params)
            rows = cur.fetchall()
    finally:
        conn.close()

    uris: list[str] = []
    for row in rows:
        s3_video = row[-1]
        if not s3_video:
            print(
                "incomplete_box row has no s3_video: "
                + "\t".join("" if value is None else str(value) for value in row[:-1]),
                file=sys.stderr,
            )
            continue
        uris.append(s3_video)

    print(f"# {len(uris)} video(s) matched", file=sys.stderr)
    if not uris:
        return

    uri_total = len(uris)

    def fetch(uri: str, work_dir: Path) -> Path:
        return _download_object(uri, work_dir)

    def sample(mp4_path: Path, work_dir: Path) -> "list[Frame]":
        frames_dir = work_dir / "frames"
        frames_dir.mkdir()
        return sample_last_window(str(mp4_path), frames_dir)

    _start_server()

    def label(uri: str, frames: "list[Frame]") -> Literal["next", "quit"]:
        return browser_label(
            uri, frames, session,
            log_path=log_path,
            cup_dir=cup_dir,
            corner_dir=corner_dir,
            video_pos=uris.index(uri) + 1,
            n_videos=uri_total,
        )

    catalog_loop(uris, log_path, fetch, sample, label)


if __name__ == "__main__":
    main()
