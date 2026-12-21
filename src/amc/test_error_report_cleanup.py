"""Tests for the surgical error-report cleanup (prune_error_reports)."""

import html
import io
import json
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

from django.core.management import call_command

from amc.error_report_cleanup import (
    Report,
    apply_plan,
    iter_reports,
    parse_signature,
    plan_prune,
)

NOW = 1_800_000_000.0


def _page(exc_type, value, loc, url, title=None):
    path = urlsplit(url).path if "://" in url else url
    title = title or f"{exc_type} at {path}"
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n'
        f"  <title>{html.escape(title)}</title>\n</head>\n<body>\n<table>\n"
        '<tr><th scope="row">Exception Type:</th>\n'
        f"  <td>{html.escape(exc_type)}</td></tr>\n"
        '<tr><th scope="row">Exception Value:</th>\n'
        f"  <td><pre>{html.escape(value)}</pre></td></tr>\n"
        '<tr><th scope="row">Exception Location:</th>\n'
        f'  <td><span class="fname">{html.escape(loc)}</span>, line 191, in get_host</td></tr>\n'
        '<tr><th scope="row">Request URL:</th>\n'
        f"  <td>{html.escape(url)}</td></tr>\n"
        "</table>\n</body>\n</html>\n"
    )


def _write(
    directory,
    name,
    mtime,
    exc_type="ValueError",
    value="Unable to withdraw more than balance",
    loc="/nix/store/aaaa1111aaaa1111-amc-backend-env/lib/python3.12/site-packages/django/http/request.py",
    url="https://server.aseanmotorclub.com/api/status/",
    extra="",
):
    p = Path(directory) / name
    p.write_text(_page(exc_type, value, loc, url) + extra, encoding="utf-8")
    os.utime(p, (mtime, mtime))
    return p


def _rep(name, mtime, size=1000, signature="sig", label="ValueError at /api/"):
    return Report(Path(f"/nonexistent/{name}"), size, mtime, signature, label)


# --- signature extraction ---------------------------------------------------


def test_parse_signature_normalises_volatile_parts(tmp_path):
    a = _write(
        tmp_path,
        "a.html",
        NOW,
        exc_type="DisallowedHost",
        value="Invalid HTTP_HOST header: '100.127.35.95:9000'.",
        loc="/nix/store/aaaa1111aaaa1111-amc-backend-env/lib/python3.12/site-packages/django/core/handlers/exception.py",
        url="https://server.aseanmotorclub.com/api/bot_events/",
    )
    b = _write(
        tmp_path,
        "b.html",
        NOW,
        exc_type="DisallowedHost",
        value="Invalid HTTP_HOST header: '45.77.171.81:9000'.",
        loc="/nix/store/bbbb2222bbbb2222-amc-backend-env/lib/python3.12/site-packages/django/core/handlers/exception.py",
        url="http://100.127.35.95:9000/api/bot_events/?x=1",
    )
    assert parse_signature(a)[0] == parse_signature(b)[0]


def test_parse_signature_distinguishes_type_and_path(tmp_path):
    base = _write(tmp_path, "base.html", NOW)
    other_type = _write(tmp_path, "t.html", NOW, exc_type="KeyError")
    other_path = _write(tmp_path, "p.html", NOW, url="https://x.test/api/other/")
    s0 = parse_signature(base)[0]
    assert parse_signature(other_type)[0] != s0
    assert parse_signature(other_path)[0] != s0


def test_parse_signature_none_for_unparsed(tmp_path):
    p = tmp_path / "junk.html"
    p.write_text("<html><body>not a django report</body></html>", encoding="utf-8")
    assert parse_signature(p) is None


# --- plan_prune retention ----------------------------------------------------


def test_recent_duplicates_inside_grace_are_kept():
    files = [_rep(f"{i}.html", NOW - 30 * 60 - i) for i in range(50)]
    plan = plan_prune(files, NOW)
    assert plan.delete == []


def test_same_day_burst_keeps_core_and_one_bucket():
    # 30 files in one hour 3 days ago -> older than 48h -> one day bucket
    t0 = NOW - 3 * 86400
    files = [_rep(f"{i}.html", t0 + i) for i in range(30)]
    plan = plan_prune(files, NOW)
    deleted = {r.path.name for r in plan.delete}
    # Keep: 3 newest + 1 day bucket (newest) + oldest
    keep = {"29.html", "28.html", "27.html", "0.html"}
    assert deleted == {f"{i}.html" for i in range(30)} - keep
    assert len(plan.delete) == 26


def test_small_group_never_pruned():
    t0 = NOW - 10 * 86400
    files = [_rep(f"{i}.html", t0 + i * 60) for i in range(4)]
    plan = plan_prune(files, NOW)
    assert plan.delete == []


def test_newest_and_oldest_never_deleted():
    t0 = NOW - 400 * 86400
    files = [_rep(f"{i}.html", t0 + i * 86400) for i in range(400)]
    plan = plan_prune(files, NOW)
    deleted = {r.path.name for r in plan.delete}
    assert "0.html" not in deleted  # oldest (first occurrence)
    assert "399.html" not in deleted  # newest
    assert "398.html" not in deleted and "397.html" not in deleted  # 3 newest


def test_hourly_buckets_last_48h():
    # files older than grace but inside 48h hourly window (25..47h ago)
    files = [_rep(f"n{i}.html", NOW - 3600 * (i + 1)) for i in range(3)]
    for h in range(25, 47):
        base = int((NOW - h * 3600) // 3600) * 3600  # bucket-aligned
        files.append(_rep(f"h{h}a.html", base + 100))
        files.append(_rep(f"h{h}b.html", base + 10))
    plan = plan_prune(files, NOW)
    deleted = {r.path.name for r in plan.delete}
    for h in range(25, 47):
        assert f"h{h}a.html" not in deleted  # newest of each hour bucket kept
        if h != 46:  # h46b is the oldest file: kept as first occurrence
            assert f"h{h}b.html" in deleted  # same-hour duplicate deleted


def test_daily_and_monthly_buckets():
    # 2-30 days old: one per day; older than 30d: one per month
    files = [_rep(f"n{i}.html", NOW - 3600 * (i + 1)) for i in range(3)]  # newest 3
    for d in range(2, 30):
        for i in range(3):
            files.append(_rep(f"d{d}_{i}.html", NOW - d * 86400 - 3600 * (i + 1)))
    files.append(_rep("m1a.html", NOW - 60 * 86400))
    files.append(_rep("m1b.html", NOW - 60 * 86400 + 60))
    files.append(_rep("m2a.html", NOW - 200 * 86400))  # oldest file
    plan = plan_prune(files, NOW)
    deleted = {r.path.name for r in plan.delete}
    for d in range(2, 30):
        assert f"d{d}_0.html" not in deleted  # newest per day kept
        assert f"d{d}_1.html" in deleted
        assert f"d{d}_2.html" in deleted
    assert "m1b.html" not in deleted  # newest in its month bucket
    assert "m1a.html" in deleted
    assert "m2a.html" not in deleted  # oldest file + its month


def test_zero_byte_files_deleted_after_grace():
    old = Report(Path("/x/old0.html"), 0, NOW - 7200, None, "zero-byte")
    new = Report(Path("/x/new0.html"), 0, NOW - 600, None, "zero-byte")
    plan = plan_prune([old, new], NOW)
    assert [r.path for r in plan.delete] == [old.path]


def test_unparsed_files_are_never_deleted():
    files = [
        Report(Path(f"/x/u{i}.html"), 500, NOW - 100 * 86400, None, "")
        for i in range(10)
    ]
    plan = plan_prune(files, NOW)
    assert plan.delete == []
    assert plan.unparsed_files == 10


def test_global_cap_drops_bucket_keepers_not_core():
    files = [_rep(f"{i}.html", NOW - (i + 2) * 86400) for i in range(30)]
    files.append(Report(Path("/x/u.html"), 500, NOW - 9 * 86400, None, ""))
    plan = plan_prune(files, NOW, max_files=5, max_bytes=10**12)
    remaining = plan.total_files - len(plan.delete)
    assert remaining == 5
    kept = {r.path.name for r in files} - {r.path.name for r in plan.delete}
    assert kept == {"0.html", "1.html", "2.html", "29.html", "u.html"}


# --- filesystem round trip: iter / apply / command ---------------------------


def test_iter_plan_apply_manifest_and_idempotence(tmp_path):
    d = tmp_path / "reports"
    d.mkdir()
    t0 = NOW - 10 * 86400
    for i in range(6):
        _write(d, f"e{i}.html", t0 + i * 60)
    (d / "notes.txt").write_text("not html")

    reports, skipped = iter_reports(d)
    assert len(reports) == 6
    assert skipped == 1
    plan = plan_prune(reports, NOW)
    assert len(plan.delete) == 2  # 6 files -> keep newest 3 + oldest = 4

    manifest = tmp_path / "manifest.jsonl"
    res = apply_plan(plan, manifest, max_delete=100, now=NOW)
    assert res["deleted"] == 2
    assert res["bytes_freed"] > 0
    lines = manifest.read_text().strip().splitlines()
    assert len(lines) == 2
    entry = json.loads(lines[0])
    assert {"path", "size", "mtime", "signature", "label", "ts"} <= set(entry)
    assert len(list(d.glob("*.html"))) == 4
    assert (d / "notes.txt").exists()

    # second run: nothing more to delete (idempotent)
    reports2, _ = iter_reports(d)
    assert plan_prune(reports2, NOW).delete == []


def test_apply_plan_respects_max_delete(tmp_path):
    d = tmp_path / "reports"
    d.mkdir()
    t0 = NOW - 100 * 86400
    reps = []
    for i in range(10):
        p = d / f"{i}.html"
        p.write_text("x")
        mt = t0 + i * 60  # same hour/day 100 days ago
        os.utime(p, (mt, mt))
        reps.append(Report(p, 1, mt, "sig", "ValueError at /"))
    plan = plan_prune(reps, NOW)
    assert len(plan.delete) >= 3
    res = apply_plan(plan, tmp_path / "m.jsonl", max_delete=2, now=NOW)
    assert res["deleted"] == 2
    assert res["remaining_due_to_cap"] == len(plan.delete) - 2


def test_command_dry_run_then_apply(tmp_path):
    d = tmp_path / "reports"
    d.mkdir()
    t0 = time.time() - 20 * 86400
    for i in range(8):
        _write(d, f"c{i}.html", t0 + i * 60)

    out = io.StringIO()
    call_command("prune_error_reports", dir=str(d), json=True, stdout=out)
    summary = json.loads(out.getvalue())
    assert summary["dry_run"] is True
    assert summary["delete_files"] == 4  # 8 files -> newest 3 + daily bucket + oldest
    assert len(list(d.glob("*.html"))) == 8  # nothing deleted on dry-run

    out = io.StringIO()
    call_command(
        "prune_error_reports",
        dir=str(d),
        apply=True,
        json=True,
        manifest=str(tmp_path / "manifest.jsonl"),
        stdout=out,
    )
    applied = json.loads(out.getvalue())
    assert applied["dry_run"] is False
    assert applied["deleted"] == summary["delete_files"]
    assert len(list(d.glob("*.html"))) == 8 - summary["delete_files"]
    assert Path(tmp_path / "manifest.jsonl").exists()


def test_command_missing_dir_is_noop(tmp_path):
    out = io.StringIO()
    call_command(
        "prune_error_reports", dir=str(tmp_path / "nope"), json=True, stdout=out
    )
    summary = json.loads(out.getvalue())
    assert summary["skipped"] == "directory missing"
