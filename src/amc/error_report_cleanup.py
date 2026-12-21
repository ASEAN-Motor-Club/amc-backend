"""Scheduled surgical cleanup of Django error-report HTML pages.

Background (amc-server PR #835 plan): ``DiscordExceptionHandler`` writes one
full Django technical HTML page per exception record into
``/var/lib/amc/error-reports``.  It has no dedupe/retention by design, so a
repeated error flood filled prod's disk twice (Sep 2026 ~15.7 GiB, Dec 2026
146.38 GiB / 2,002,013 files).

This module prunes **only duplicate pages** — it is deliberately conservative:

- Signature = exception type + normalised value (digits -> N, hex/UUID -> X)
  + normalised location (``/nix/store/<hash>-`` stripped; line + function kept)
  + request path, read from the page's ``<title>`` / ``Exception Type`` /
  ``Exception Value`` / ``Exception Location`` / ``Request URL`` rows.
- Per signature keep: the newest file, the 3 newest files, 1 per hourly bucket
  for the last 48 h, 1 per daily bucket for 2–30 days, 1 per monthly bucket
  older than 30 days, and the oldest file (first occurrence).  The newest file
  of a signature is never deleted; a signature with <= 4 files is untouched.
- Files younger than the 24 h grace period are never deleted (a live incident
  keeps its raw evidence; it is pruned on the next run).
- Zero-byte files (ENOSPC-cut writes, no trace) are deleted once older than 1 h.
- Unparsed pages and non-``.html`` entries are **never** deleted — they are
  counted and reported instead.
- Global backstop: if the dir still exceeds ``max_files`` / ``max_bytes`` after
  signature pruning, bucket keepers (never the newest / oldest / 3 newest /
  unparsed) are dropped oldest-first until under the cap.
- ``apply_plan`` unlinks only planned files (capped by ``max_delete`` per run,
  zero-byte first then oldest first), writes a JSON manifest line per unlink,
  and is idempotent: a second run plans zero deletions.
"""

import hashlib
import html
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

KEEP_NEWEST = 3
KEEP_HOURLY_HOURS = 48
KEEP_DAILY_DAYS = 30
GRACE_HOURS = 24
ZERO_BYTE_GRACE_HOURS = 1
HEAD_BYTES = 150_000

_WS = re.compile(r"\s+")
_TAGS = re.compile(r"<[^>]+>")
_STORE_HASH = re.compile(r"/nix/store/[^/\s]+?-")
_NUM = re.compile(r"\d+")
_HEX = re.compile(r"\b[0-9a-fA-F]{8,}\b")

_EXC_TYPE_RE = re.compile(r"Exception Type:</th>\s*<td>(.*?)</td>", re.S)
_EXC_VALUE_RE = re.compile(r"Exception Value:</th>\s*<td>(.*?)</td>", re.S)
_EXC_LOC_RE = re.compile(r"Exception Location:</th>\s*<td>(.*?)</td>", re.S)
_REQ_URL_RE = re.compile(r"Request URL:</th>\s*<td>(.*?)</td>", re.S)


@dataclass(frozen=True)
class Report:
    path: Path
    size: int
    mtime: float
    signature: str | None  # None when unparsed (or zero-byte)
    label: str = ""


@dataclass
class PrunePlan:
    delete: list[Report] = field(default_factory=list)
    total_files: int = 0
    total_bytes: int = 0
    signatures: int = 0
    unparsed_files: int = 0
    unparsed_bytes: int = 0
    skipped_entries: int = 0
    groups: dict[str, list[Report]] = field(default_factory=dict)

    @property
    def delete_bytes(self) -> int:
        return sum(r.size for r in self.delete)

    @property
    def keep_files(self) -> int:
        return self.total_files - len(self.delete)

    def top_signatures(self, limit=15):
        del_paths = {r.path for r in self.delete}
        rows = []
        for sig, files in self.groups.items():
            deletable = sum(1 for r in files if r.path in del_paths)
            if deletable:
                rows.append(
                    (
                        files[0].label or sig,
                        len(files),
                        deletable,
                        sum(r.size for r in files),
                    )
                )
        rows.sort(key=lambda t: t[2], reverse=True)
        return rows[:limit]


def _clean(fragment: str) -> str:
    text = _TAGS.sub(" ", fragment)
    text = html.unescape(text)
    return _WS.sub(" ", text).strip()


def parse_signature(path, head_bytes: int = HEAD_BYTES):
    """Return ``(signature_id, label)`` from a Django error page, or None."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(head_bytes)
    except OSError:
        return None
    text = raw.decode("utf-8", "replace")
    type_match = _EXC_TYPE_RE.search(text)
    if not type_match:
        return None
    exc_type = _clean(type_match.group(1))
    if not exc_type:
        return None

    value = ""
    m = _EXC_VALUE_RE.search(text)
    if m:
        value = _clean(m.group(1))
        value = _NUM.sub("N", _HEX.sub("X", value))[:160]

    location = ""
    m = _EXC_LOC_RE.search(text)
    if m:
        loc = _clean(m.group(1))
        loc = _STORE_HASH.sub("/nix/store/*-", loc)
        location = _WS.sub(" ", loc)[:200]

    req_path = ""
    m = _REQ_URL_RE.search(text)
    if m:
        url = _clean(m.group(1))
        if "://" in url:
            try:
                req_path = urlsplit(url).path
            except ValueError:
                req_path = url
        else:
            req_path = url

    sig = hashlib.sha1(
        f"{exc_type}|{value}|{location}|{req_path}".encode("utf-8")
    ).hexdigest()[:12]
    label = f"{exc_type} at {req_path or '-'}"
    return sig, label


def iter_reports(directory, head_bytes: int = HEAD_BYTES):
    """Scan ``directory``. Returns (reports, skipped_entries_count)."""
    reports: list[Report] = []
    skipped = 0
    with os.scandir(directory) as it:
        for entry in it:
            if not entry.is_file(follow_symlinks=False):
                skipped += 1
                continue
            path = Path(entry.path)
            if path.suffix != ".html":
                skipped += 1
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if st.st_size == 0:
                reports.append(Report(path, 0, st.st_mtime, None, "zero-byte"))
                continue
            parsed = parse_signature(path, head_bytes)
            if parsed is None:
                reports.append(Report(path, st.st_size, st.st_mtime, None, "unparsed"))
            else:
                sig, label = parsed
                reports.append(Report(path, st.st_size, st.st_mtime, sig, label))
    return reports, skipped


def plan_prune(
    reports,
    now: float,
    max_bytes: int = 4 * 1024**3,
    max_files: int = 25_000,
):
    """Build a PrunePlan. Pure function over ``reports`` (no filesystem writes)."""
    plan = PrunePlan(
        total_files=len(reports),
        total_bytes=sum(r.size for r in reports),
    )
    grace_cutoff = now - GRACE_HOURS * 3600
    zero_cutoff = now - ZERO_BYTE_GRACE_HOURS * 3600
    hourly_cutoff = now - KEEP_HOURLY_HOURS * 3600
    daily_cutoff = now - KEEP_DAILY_DAYS * 86400

    groups: dict[str, list[Report]] = {}
    unparsed = 0
    unparsed_bytes = 0
    for r in reports:
        if r.size == 0:
            if r.mtime < zero_cutoff:
                plan.delete.append(r)
            continue
        if r.signature is None:
            unparsed += 1
            unparsed_bytes += r.size
            continue
        groups.setdefault(r.signature, []).append(r)

    plan.groups = groups
    plan.signatures = len(groups)
    plan.unparsed_files = unparsed
    plan.unparsed_bytes = unparsed_bytes

    soft_keepers: list[Report] = []  # bucket keepers; droppable under global cap
    core_paths: set[Path] = set()
    for files in groups.values():
        files.sort(key=lambda r: r.mtime, reverse=True)
        keep: set[Path] = set()
        # Core (never deleted): newest + 3 newest + oldest (first occurrence)
        for r in files[:KEEP_NEWEST]:
            keep.add(r.path)
        keep.add(files[-1].path)
        core_paths |= keep

        seen_hours: set[int] = set()
        seen_days: set[int] = set()
        seen_months: set[int] = set()
        for r in files:
            if r.mtime >= hourly_cutoff:
                key = int(r.mtime // 3600)
                if key in seen_hours:
                    continue
                seen_hours.add(key)
            elif r.mtime >= daily_cutoff:
                key = int(r.mtime // 86400)
                if key in seen_days:
                    continue
                seen_days.add(key)
            else:
                tm = time.gmtime(r.mtime)
                key = tm.tm_year * 12 + tm.tm_mon
                if key in seen_months:
                    continue
                seen_months.add(key)
            if r.path not in keep:
                keep.add(r.path)
                soft_keepers.append(r)

        for r in files:
            if r.path in keep:
                continue
            if r.mtime > grace_cutoff:
                continue  # 24 h grace keeps a live incident's raw evidence
            plan.delete.append(r)

    # Global backstop: still over cap -> drop bucket keepers oldest first.
    remaining_files = plan.total_files - len(plan.delete)
    remaining_bytes = plan.total_bytes - plan.delete_bytes
    if remaining_files > max_files or remaining_bytes > max_bytes:
        soft_keepers.sort(key=lambda r: r.mtime)
        for r in soft_keepers:
            if remaining_files <= max_files and remaining_bytes <= max_bytes:
                break
            if r.path in core_paths:
                continue
            plan.delete.append(r)
            remaining_files -= 1
            remaining_bytes -= r.size

    plan.delete.sort(key=lambda r: r.mtime)
    return plan


def apply_plan(
    plan: PrunePlan,
    manifest_path,
    max_delete: int = 20_000,
    now: float | None = None,
):
    """Unlink up to ``max_delete`` planned files; append JSON manifest lines."""
    now = time.time() if now is None else now
    targets = list(plan.delete)
    # Zero-byte files first (no diagnostic value), then oldest first.
    targets.sort(key=lambda r: (r.size != 0, r.mtime))
    capped = targets[:max_delete]

    deleted = 0
    freed = 0
    errors = 0
    manifest_path = Path(manifest_path)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    with open(manifest_path, "a", encoding="utf-8") as mf:
        for r in capped:
            try:
                os.unlink(r.path)
            except FileNotFoundError:
                pass
            except OSError:
                errors += 1
                continue
            deleted += 1
            freed += r.size
            mf.write(
                json.dumps(
                    {
                        "path": str(r.path),
                        "size": r.size,
                        "mtime": r.mtime,
                        "signature": r.signature,
                        "label": r.label,
                        "ts": now,
                    }
                )
                + "\n"
            )
    return {
        "deleted": deleted,
        "bytes_freed": freed,
        "manifest": str(manifest_path),
        "remaining_due_to_cap": len(plan.delete) - len(capped),
        "errors": errors,
    }


def summarize_plan(
    plan: PrunePlan,
    directory,
    now: float,
    dry_run: bool = True,
    apply_result: dict | None = None,
    skipped_entries: int = 0,
):
    summary = {
        "dir": str(directory),
        "dry_run": dry_run,
        "total_files": plan.total_files,
        "total_bytes": plan.total_bytes,
        "signatures": plan.signatures,
        "unparsed_files": plan.unparsed_files,
        "unparsed_bytes": plan.unparsed_bytes,
        "delete_files": len(plan.delete),
        "delete_bytes": plan.delete_bytes,
        "keep_files": plan.keep_files,
        "skipped_entries": skipped_entries,
        "top_signatures": [
            {"label": label, "files": total, "deletable": n, "bytes": b}
            for label, total, n, b in plan.top_signatures()
        ],
    }
    if apply_result is not None:
        summary.update(apply_result)
    return summary
