"""Surgically prune duplicate Django error-report HTML pages.

See ``amc.error_report_cleanup`` docstring and the amc-server PR #835 plan.
Dry-run is the default; ``--apply`` deletes.

    amc-manage prune_error_reports                 # dry-run report
    amc-manage prune_error_reports --apply         # delete duplicates (<=20k)
    amc-manage prune_error_reports --json          # machine-readable summary
"""

import fcntl
import json
import time
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand

from amc.error_report_cleanup import (
    apply_plan,
    iter_reports,
    plan_prune,
    summarize_plan,
)

DEFAULT_DIR = "/var/lib/amc/error-reports"


class Command(BaseCommand):
    help = (
        "Prune duplicate Django error-report pages (signature-aware: every "
        "distinct error keeps a canonical trace). Dry-run unless --apply."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dir",
            default=None,
            help=f"Report directory (default: settings.ERROR_REPORT_DIR or {DEFAULT_DIR})",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Actually unlink planned duplicates (default: dry-run).",
        )
        parser.add_argument(
            "--max-delete",
            type=int,
            default=20000,
            help="Maximum files to delete in this run (default 20000).",
        )
        parser.add_argument(
            "--max-bytes",
            type=int,
            default=4 * 1024**3,
            help="Dir byte cap the plan tries to reach (default 4 GiB).",
        )
        parser.add_argument(
            "--max-files",
            type=int,
            default=25000,
            help="Dir file-count cap the plan tries to reach (default 25000).",
        )
        parser.add_argument(
            "--manifest",
            default=None,
            help="Manifest JSONL path (default: <dir>/../error-reports-prune-<date>.jsonl)",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help="Print the summary as JSON instead of text.",
        )

    def handle(self, *args, **options):
        directory = Path(
            options["dir"] or getattr(settings, "ERROR_REPORT_DIR", DEFAULT_DIR)
        )
        as_json = options["json"]

        if not directory.is_dir():
            summary = {"dir": str(directory), "skipped": "directory missing"}
            if as_json:
                self.stdout.write(json.dumps(summary))
            else:
                self.stdout.write(f"skip: {directory} does not exist")
            return

        now = time.time()
        date = time.strftime("%Y%m%d", time.gmtime(now))
        manifest = Path(
            options["manifest"]
            or directory.parent / f"error-reports-prune-{date}.jsonl"
        )
        lock_path = directory.parent / ".error-reports-prune.lock"

        lock_fh = None
        try:
            lock_fh = open(lock_path, "a+")
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            summary = {"dir": str(directory), "skipped": "another prune is running"}
            if as_json:
                self.stdout.write(json.dumps(summary))
            else:
                self.stdout.write("skip: another prune run holds the lock")
            return
        except OSError:
            # Parent dir not writable (e.g. unusual --dir): proceed unlocked.
            if lock_fh is not None:
                try:
                    lock_fh.close()
                except OSError:
                    pass
                lock_fh = None

        try:
            reports, skipped = iter_reports(directory)
            plan = plan_prune(
                reports,
                now,
                max_bytes=options["max_bytes"],
                max_files=options["max_files"],
            )
            if options["apply"]:
                result = apply_plan(
                    plan, manifest, max_delete=options["max_delete"], now=now
                )
                summary = summarize_plan(
                    plan,
                    directory,
                    now,
                    dry_run=False,
                    apply_result=result,
                    skipped_entries=skipped,
                )
            else:
                summary = summarize_plan(
                    plan,
                    directory,
                    now,
                    dry_run=True,
                    skipped_entries=skipped,
                )
        finally:
            if lock_fh is not None:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                    lock_fh.close()
                except OSError:
                    pass

        if as_json:
            self.stdout.write(json.dumps(summary))
            return

        mode = "APPLY" if not summary["dry_run"] else "DRY-RUN"
        self.stdout.write(
            f"[error-report prune {mode}] {directory}: "
            f"{summary['total_files']} files / {summary['total_bytes']} bytes / "
            f"{summary['signatures']} signatures / "
            f"{summary['unparsed_files']} unparsed"
        )
        self.stdout.write(
            f"  plan: delete {summary['delete_files']} files "
            f"({summary['delete_bytes']} bytes), keep {summary['keep_files']}"
            + (
                " — re-run --apply for the next batch"
                if summary.get("remaining_due_to_cap")
                else ""
            )
        )
        if "deleted" in summary:
            self.stdout.write(
                f"  applied: deleted {summary['deleted']} files "
                f"({summary['bytes_freed']} bytes); manifest {summary['manifest']}"
            )
            if summary.get("errors"):
                self.stdout.write(f"  unlink errors: {summary['errors']}")
        for row in summary["top_signatures"]:
            self.stdout.write(
                f"  - {row['label']}: {row['deletable']}/{row['files']} deletable "
                f"({row['bytes']} bytes total)"
            )
