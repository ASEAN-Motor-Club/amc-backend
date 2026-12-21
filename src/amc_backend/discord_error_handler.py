import json
import logging
import os
import re
import threading
import time
import urllib.request
import uuid
from pathlib import Path

from django.conf import settings
from django.core.exceptions import SuspiciousOperation
from django.views.debug import get_exception_reporter_class

logger = logging.getLogger(__name__)

_SPACES = re.compile(r"\s+")
_HEX = re.compile(r"\b[0-9a-fA-F]{8,}\b")
_DIGITS = re.compile(r"\d+")


def _normalise(text, limit=200):
    """Collapse a message to a stable signature fragment."""
    text = _SPACES.sub(" ", str(text or "")).strip()
    text = _HEX.sub("X", text)
    text = _DIGITS.sub("N", text)
    return text[:limit]


def _signature(exc_info, request):
    exc_type, exc_value = exc_info[0], exc_info[1]
    if exc_type is not None:
        type_name = f"{exc_type.__module__}.{exc_type.__name__}"
    else:
        type_name = "none"
    path = getattr(request, "path", "") or ""
    return f"{type_name}|{_normalise(exc_value)}|{path}"


class DiscordExceptionHandler(logging.Handler):
    """
    Exception log handler that sends errors to Discord via webhook
    and saves Django HTML debug reports for viewing.

    Guards (added after the Dec 2026 DisallowedHost flood filled prod's disk
    with 2M ~79 KB HTML pages — see the amc-error-report-flood skill):

    - SuspiciousOperation subclasses (DisallowedHost etc. = 4xx client
      errors) are not reported at all: no file, no Discord embed.
    - Identical exception signatures (type + normalised value + request path)
      are reported at most once per ``ERROR_REPORT_DEDUPE_SECONDS`` (1 h).
    - At most ``ERROR_REPORT_MAX_PER_MINUTE`` reports are written per minute
      regardless of signature (unknown-bug storms still cannot fill the disk).
    - No HTML report is written once the report dir exceeds
      ``ERROR_REPORT_MAX_FILES`` (50,000) or ``ERROR_REPORT_MAX_BYTES`` (2 GiB);
      the embed (without report link) still fires, dedupe/rate limits apply.
    - Suppressed reports are counted and summarised in one WARNING per minute.
    """

    def __init__(self, **kwargs):
        self.error_report_dir = Path(
            getattr(settings, "ERROR_REPORT_DIR", "/var/lib/amc/error-reports")
        )
        self.admin_domain = getattr(
            settings, "ERROR_REPORT_DOMAIN", "https://server.aseanmotorclub.com"
        )
        self.webhook_url = getattr(settings, "DISCORD_ERRORS_WEBHOOK", None)
        self.dedupe_seconds = float(
            getattr(settings, "ERROR_REPORT_DEDUPE_SECONDS", 3600)
        )
        self.max_per_minute = int(getattr(settings, "ERROR_REPORT_MAX_PER_MINUTE", 30))
        self.max_dir_bytes = int(
            getattr(settings, "ERROR_REPORT_MAX_BYTES", 2 * 1024**3)
        )
        self.max_dir_files = int(getattr(settings, "ERROR_REPORT_MAX_FILES", 50_000))
        logging.Handler.__init__(self)
        self._lock = threading.Lock()
        self._last_sent: dict[str, float] = {}
        self._write_times: list[float] = []
        self._dir_usage_cache = (0.0, 0, 0)  # (checked_at, files, bytes)
        self._suppressed = 0
        self._last_suppressed_log = 0.0

    def _dir_usage(self, now):
        checked_at, files, total = self._dir_usage_cache
        if now - checked_at < 30.0:
            return files, total
        files = total = 0
        try:
            with os.scandir(self.error_report_dir) as it:
                for entry in it:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    files += 1
                    try:
                        total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except FileNotFoundError:
            pass
        except OSError:
            # If the dir cannot be scanned, do not block reporting on it.
            return 0, 0
        self._dir_usage_cache = (now, files, total)
        return files, total

    def _log_suppressed(self, now):
        if now - self._last_suppressed_log >= 60.0:
            logger.warning(
                "DiscordExceptionHandler suppressed %d error report(s) "
                "(duplicate signature / rate limit / report-dir cap)",
                self._suppressed,
            )
            self._suppressed = 0
            self._last_suppressed_log = now

    def _allow(self, exc_info, request):
        """Return (allowed, reason) for this exception record."""
        exc_type = exc_info[0]
        if isinstance(exc_type, type) and issubclass(exc_type, SuspiciousOperation):
            return False, "client-error"

        now = time.monotonic()
        sig = _signature(exc_info, request)
        with self._lock:
            last = self._last_sent.get(sig)
            if last is not None and now - last < self.dedupe_seconds:
                self._suppressed += 1
                self._log_suppressed(now)
                return False, "duplicate"

            cutoff = now - 60.0
            self._write_times = [t for t in self._write_times if t > cutoff]
            if len(self._write_times) >= self.max_per_minute:
                self._suppressed += 1
                self._log_suppressed(now)
                return False, "rate-limit"

            files, total = self._dir_usage(now)
            if files >= self.max_dir_files or total >= self.max_dir_bytes:
                self._suppressed += 1
                self._log_suppressed(now)
                return False, "dir-cap"

            self._last_sent[sig] = now
            self._write_times.append(now)
            return True, "ok"

    def emit(self, record):
        try:
            if not self.webhook_url:
                return

            request = getattr(record, "request", None)

            # Get exception info
            if record.exc_info:
                exc_info = record.exc_info
            else:
                exc_info = (None, record.getMessage(), None)

            allowed, reason = self._allow(exc_info, request)
            if not allowed and reason != "dir-cap":
                return

            # Build subject
            try:
                if request:
                    internal_ips = getattr(settings, "INTERNAL_IPS", ())
                    internal = (
                        "internal"
                        if request.META.get("REMOTE_ADDR") in internal_ips
                        else "EXTERNAL"
                    )
                    subject = "{} ({} IP): {}".format(
                        record.levelname,
                        internal,
                        record.getMessage(),
                    )
                else:
                    subject = "{}: {}".format(record.levelname, record.getMessage())
            except Exception:
                subject = "{}: {}".format(record.levelname, record.getMessage())

            subject = self._format_subject(subject)

            # Generate HTML debug report (skipped when the report dir is at cap)
            report_url = (
                None
                if reason == "dir-cap"
                else self._save_html_report(request, exc_info)
            )

            # Build Discord embed
            self._send_discord_embed(record, subject, request, report_url)

        except Exception:
            self.handleError(record)

    def _save_html_report(self, request, exc_info):
        """Save Django's HTML debug report to file and return URL."""
        try:
            # Ensure directory exists
            self.error_report_dir.mkdir(parents=True, exist_ok=True)

            # Generate HTML report
            # pyrefly: ignore [not-callable]
            reporter = get_exception_reporter_class(request)(
                request, is_email=False, *exc_info
            )
            html_content = reporter.get_traceback_html()

            # Save to file
            file_id = str(uuid.uuid4())
            file_path = self.error_report_dir / f"{file_id}.html"
            file_path.write_text(html_content, encoding="utf-8")

            return f"{self.admin_domain}/errors/{file_id}.html"

        except Exception:
            return None

    def _send_discord_embed(self, record, subject, request, report_url):
        """Send error notification to Discord via webhook."""
        webhook_url = self.webhook_url
        if not webhook_url:
            return

        # Color based on level
        colors = {
            "CRITICAL": 0x8B0000,  # Dark red
            "ERROR": 0xE74C3C,  # Red
            "WARNING": 0xF39C12,  # Orange
        }
        color = colors.get(record.levelname, 0xE74C3C)

        # Build fields
        fields = []

        if request:
            try:
                fields.append(
                    {"name": "🌐 Path", "value": request.path[:100], "inline": True}
                )
                fields.append(
                    {"name": "🔌 Method", "value": request.method, "inline": True}
                )
                ip = request.META.get("REMOTE_ADDR", "Unknown")
                fields.append({"name": "📍 IP", "value": ip, "inline": True})
            except Exception:
                pass

        fields.append(
            {
                "name": "📁 Location",
                "value": f"`{record.pathname}:{record.lineno}`"[:100],
                "inline": False,
            }
        )

        # Build embed
        embed = {
            "title": f"🚨 {subject[:250]}",
            "color": color,
            "fields": fields,
            "footer": {"text": f"Logger: {record.name}"},
        }

        # Add link to full report
        if report_url:
            embed["url"] = report_url
            embed["description"] = f"[📄 View Full Debug Report]({report_url})"

        try:
            data = json.dumps({"embeds": [embed]}).encode("utf-8")
            req = urllib.request.Request(
                webhook_url,
                data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=10)
        except Exception:
            pass  # Don't let webhook failure cause more errors

    def _format_subject(self, subject):
        """Escape CR and LF characters, and limit length."""
        formatted = subject.replace("\n", "\\n").replace("\r", "\\r")
        return formatted[:250]
