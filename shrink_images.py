#!/usr/bin/env python3
from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


SUPPORTED_EXTS = {".jpg", ".jpeg", ".jfif", ".png", ".webp"}
ALL_IMAGE_EXTS = {
    ".jpg",
    ".jpeg",
    ".jfif",
    ".png",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
    ".gif",
    ".avif",
    ".heic",
}


@dataclass
class Config:
    threshold_bytes: int
    target_bytes: int
    max_ok_bytes: int
    min_side: int
    keep_orig: bool
    magick_thread_limit: int


def to_bytes(mb: float) -> int:
    return int(mb * 1024 * 1024)


def fmt_bytes(n: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    x = float(n)
    for u in units:
        if x < 1024.0 or u == units[-1]:
            return f"{x:.2f} {u}"
        x /= 1024.0
    return f"{n} B"


def now_ts() -> int:
    return int(time.time())


def init_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            orig_size INTEGER NOT NULL,
            new_size INTEGER,
            error TEXT,
            updated_at INTEGER NOT NULL,
            touched INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_status ON files(status)")
    conn.commit()
    return conn


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def iter_files(roots: Iterable[Path]) -> Iterable[Path]:
    for root in roots:
        for p in root.rglob("*"):
            if p.is_file():
                yield p


def is_image(path: Path) -> bool:
    return path.suffix.lower() in ALL_IMAGE_EXTS


def is_supported(path: Path) -> bool:
    return path.suffix.lower() in SUPPORTED_EXTS


def identify_dims(path: Path) -> tuple[int, int] | None:
    try:
        r = subprocess.run(
            ["identify", "-format", "%w %h", str(path)],
            capture_output=True,
            text=True,
            check=True,
        )
        w, h = r.stdout.strip().split()
        wi, hi = int(w), int(h)
        if wi > 0 and hi > 0:
            return wi, hi
    except Exception:
        return None
    return None


def validate_image(path: Path) -> bool:
    dims = identify_dims(path)
    return bool(dims and dims[0] > 0 and dims[1] > 0)


def run_convert(
    src: Path,
    out: Path,
    ext: str,
    quality: int,
    resize_side: int | None,
    magick_thread_limit: int,
) -> None:
    cmd = ["convert", str(src), "-strip"]
    if resize_side is not None:
        cmd += ["-resize", f"{resize_side}x{resize_side}>"]

    if ext in {".jpg", ".jpeg", ".jfif"}:
        cmd += ["-sampling-factor", "4:2:0", "-interlace", "Plane", "-quality", str(quality)]
    elif ext == ".webp":
        cmd += ["-quality", str(quality)]
    elif ext == ".png":
        cmd += ["-colors", "256", "-quality", str(quality)]
    else:
        raise ValueError(f"Unsupported extension: {ext}")

    cmd += [str(out)]
    env = os.environ.copy()
    env["MAGICK_THREAD_LIMIT"] = str(max(1, int(magick_thread_limit)))
    subprocess.run(cmd, check=True, capture_output=True, timeout=25, env=env)


def choose_resize(orig_size: int, dims: tuple[int, int] | None, cfg: Config, heavy: bool) -> list[int | None]:
    if not dims:
        return [None]
    long_side = max(dims)
    if not heavy:
        return [None]

    if orig_size <= 0:
        return [None]
    ratio = (cfg.target_bytes / orig_size) ** 0.5
    base = max(cfg.min_side, int(long_side * max(0.45, min(0.98, ratio * 0.98))))
    cands = [base, max(cfg.min_side, int(base * 0.88))]
    uniq: list[int | None] = []
    for x in cands:
        if x not in uniq:
            uniq.append(x)
    return uniq


def candidate_qualities(ext: str, heavy: bool) -> list[int]:
    if ext in {".jpg", ".jpeg", ".jfif"}:
        return [82, 74] if not heavy else [76, 68]
    if ext == ".webp":
        return [80, 72] if not heavy else [72, 64]
    if ext == ".png":
        return [88] if not heavy else [78]
    return [80, 70]


def find_best_candidate(src: Path, cfg: Config) -> tuple[Path | None, int | None, str | None]:
    ext = src.suffix.lower()
    if ext not in SUPPORTED_EXTS:
        return None, None, "unsupported"

    orig_size = src.stat().st_size
    if orig_size <= cfg.threshold_bytes:
        return None, orig_size, "below-threshold"

    heavy = orig_size > to_bytes(6.0)
    dims = identify_dims(src) if heavy else None

    best_path: Path | None = None
    best_size: int | None = None

    tmp_parent = src.parent
    work_cand = tmp_parent / f"{src.name}.newtmp"
    best_cand = tmp_parent / f"{src.name}.besttmp"
    work_cand.unlink(missing_ok=True)
    best_cand.unlink(missing_ok=True)

    for resize_side in choose_resize(orig_size, dims, cfg, heavy=heavy):
        for q in candidate_qualities(ext, heavy=heavy):
            try:
                work_cand.unlink(missing_ok=True)
                run_convert(src, work_cand, ext, q, resize_side, cfg.magick_thread_limit)
                s = work_cand.stat().st_size
                if s <= 0:
                    work_cand.unlink(missing_ok=True)
                    continue
                if best_size is None or s < best_size:
                    os.replace(work_cand, best_cand)
                    best_path = best_cand
                    best_size = s
                if best_size is not None and best_size <= cfg.target_bytes:
                    work_cand.unlink(missing_ok=True)
                    if best_path and validate_image(best_path):
                        return best_path, best_size, None
            except Exception:
                work_cand.unlink(missing_ok=True)
                continue

    work_cand.unlink(missing_ok=True)
    if best_path and validate_image(best_path):
        return best_path, best_size, None
    best_cand.unlink(missing_ok=True)
    return best_path, best_size, None


def process_pending_row(path_s: str, orig_size: int, cfg: Config) -> tuple[str, str, int, int, str | None, int]:
    path = Path(path_s)
    if not path.exists():
        return path_s, "failed", orig_size, orig_size, "file missing", 0

    try:
        cand, cand_size, reason = find_best_candidate(path, cfg)
        if reason in {"below-threshold", "unsupported"}:
            return path_s, "skipped", orig_size, orig_size, reason, 0

        if cand is None or cand_size is None:
            return path_s, "failed", orig_size, orig_size, "no valid candidate", 0

        if cand_size >= orig_size:
            cand.unlink(missing_ok=True)
            return path_s, "done", orig_size, orig_size, "candidate-not-smaller", 0

        ok, err, final_size = atomic_swap_with_backup(path, cand, keep_orig=cfg.keep_orig)
        if ok and final_size is not None:
            return path_s, "done", orig_size, final_size, None, 1
        return path_s, "failed", orig_size, orig_size, err or "swap failed", 0
    except Exception as e:
        return path_s, "failed", orig_size, orig_size, str(e), 0


def atomic_swap_with_backup(src: Path, cand: Path, keep_orig: bool) -> tuple[bool, str | None, int | None]:
    backup = src.parent / f"{src.name}.origtmp"
    try:
        if backup.exists():
            backup.unlink()

        os.replace(src, backup)
        os.replace(cand, src)

        if not validate_image(src):
            try:
                if src.exists():
                    src.unlink()
            except Exception:
                pass
            os.replace(backup, src)
            return False, "post-swap validation failed; rolled back", None

        new_size = src.stat().st_size
        old_size = backup.stat().st_size
        if new_size > old_size:
            src.unlink(missing_ok=True)
            os.replace(backup, src)
            return False, "new file larger than original; rolled back", None

        if keep_orig:
            final_backup = src.parent / f"{src.name}.orig"
            if final_backup.exists():
                final_backup.unlink()
            os.replace(backup, final_backup)
        else:
            backup.unlink(missing_ok=True)

        return True, None, new_size
    except Exception as e:
        try:
            if not src.exists() and backup.exists():
                os.replace(backup, src)
        except Exception:
            pass
        return False, str(e), None
    finally:
        cand.unlink(missing_ok=True)


def render_progress(
    done: int,
    total: int,
    saved: int,
    failed: int,
    line_mode: bool = False,
    active: int | None = None,
    queued: int | None = None,
    spin: str = "",
) -> None:
    width = 28
    ratio = 1.0 if total <= 0 else done / total
    filled = int(width * ratio)
    bar = "#" * filled + "-" * (width - filled)
    extra = ""
    if active is not None and queued is not None:
        extra = f" | active {active} queued {queued}"
    msg = f"{spin}[{bar}] {done}/{total} {ratio*100:5.1f}%{extra} | saved {fmt_bytes(saved)} | failed {failed}"
    if line_mode:
        print(msg)
    else:
        sys.stdout.write("\r" + msg)
        sys.stdout.flush()


def render_event(msg: str, line_mode: bool) -> None:
    if line_mode:
        print(msg)
    else:
        # keep progress line readable in tty redraw mode
        sys.stdout.write("\n" + msg + "\n")
        sys.stdout.flush()


def cmd_scan(args: argparse.Namespace) -> int:
    db = Path(args.db).resolve()
    roots = [Path(p).resolve() for p in args.roots]
    cfg = Config(
        threshold_bytes=to_bytes(args.threshold_mb),
        target_bytes=to_bytes(args.target_mb),
        max_ok_bytes=to_bytes(args.max_ok_mb),
        min_side=args.min_side,
        keep_orig=args.keep_orig,
        magick_thread_limit=args.magick_thread_limit,
    )

    conn = init_db(db)
    conn.execute("DELETE FROM files")

    set_meta(conn, "created_at", str(now_ts()))
    set_meta(conn, "roots", json.dumps([str(r) for r in roots]))
    set_meta(
        conn,
        "config",
        json.dumps(
            {
                "threshold_mb": args.threshold_mb,
                "target_mb": args.target_mb,
                "max_ok_mb": args.max_ok_mb,
                "min_side": args.min_side,
                "keep_orig": args.keep_orig,
                "magick_thread_limit": args.magick_thread_limit,
            }
        ),
    )

    inserted = 0
    pending = 0
    for p in iter_files(roots):
        if not is_image(p):
            continue
        try:
            size = p.stat().st_size
        except Exception:
            continue

        status = "pending" if is_supported(p) and size > cfg.threshold_bytes else "skipped"
        if status == "pending":
            pending += 1
        conn.execute(
            "INSERT OR REPLACE INTO files(path,status,orig_size,new_size,error,updated_at,touched) VALUES(?,?,?,?,?,?,?)",
            (str(p), status, size, None, None, now_ts(), 0),
        )
        inserted += 1

    conn.commit()
    print(f"Scan complete: {inserted} images tracked")
    print(f"Pending compression: {pending}")
    print(f"Manifest DB: {db}")
    conn.close()
    return 0


def read_cfg(conn: sqlite3.Connection) -> Config:
    cfg_s = get_meta(conn, "config")
    if not cfg_s:
        raise RuntimeError("Manifest missing config. Run scan first.")
    d = json.loads(cfg_s)
    return Config(
        threshold_bytes=to_bytes(float(d["threshold_mb"])),
        target_bytes=to_bytes(float(d["target_mb"])),
        max_ok_bytes=to_bytes(float(d["max_ok_mb"])),
        min_side=int(d["min_side"]),
        keep_orig=bool(d["keep_orig"]),
        magick_thread_limit=int(d.get("magick_thread_limit", 1)),
    )


def cmd_run(args: argparse.Namespace) -> int:
    roots_arg = [str(p) for p in (getattr(args, "roots", None) or [])]
    if roots_arg:
        all_args = argparse.Namespace(
            roots=roots_arg,
            db=getattr(args, "db", None),
            workers=args.workers,
            threshold_mb=getattr(args, "threshold_mb", 3.0),
            target_mb=getattr(args, "target_mb", 3.2),
            max_ok_mb=getattr(args, "max_ok_mb", 4.0),
            min_side=getattr(args, "min_side", 900),
            magick_thread_limit=getattr(args, "magick_thread_limit", 1),
            keep_orig=getattr(args, "keep_orig", False),
            no_verify=getattr(args, "no_verify", False),
            rescan=getattr(args, "rescan", False),
            limit=args.limit,
            progress_every=args.progress_every,
            tty_progress=getattr(args, "tty_progress", False),
            line_progress=getattr(args, "line_progress", False),
        )
        return cmd_all(all_args)

    if not getattr(args, "db", None):
        print("Error: provide --db or root folder(s).")
        return 2

    db = Path(args.db).resolve()
    conn = init_db(db)
    cfg = read_cfg(conn)

    conn.execute("UPDATE files SET status='pending' WHERE status='processing'")
    conn.commit()

    total = conn.execute("SELECT COUNT(*) FROM files WHERE status='pending'").fetchone()[0]
    if total == 0:
        print("Nothing pending.")
        return 0

    print(f"Running compression for {total} files")

    saved = 0
    failed = 0
    done = 0

    rows = conn.execute(
        "SELECT path, orig_size FROM files WHERE status='pending' ORDER BY path"
    ).fetchall()
    if args.limit and args.limit > 0:
        rows = rows[: args.limit]
        total = len(rows)
        if total == 0:
            print("Nothing selected by --limit.")
            return 0

    ts = now_ts()
    conn.executemany(
        "UPDATE files SET status='processing', updated_at=? WHERE path=?",
        [(ts, path_s) for path_s, _ in rows],
    )
    conn.commit()

    workers = max(1, int(args.workers))
    print(f"Workers: {workers}")
    progress_every = max(1, int(args.progress_every))
    line_progress = bool(getattr(args, "line_progress", False))

    write_ops = 0
    spinner = ["|", "/", "-", "\\"]
    spin_idx = 0

    pool = ThreadPoolExecutor(max_workers=workers)
    future_to_meta: dict = {}
    free_worker_ids = list(range(1, workers + 1))
    interrupted = False
    next_idx = 0
    try:
        initial = min(workers, total)
        for _ in range(initial):
            path_s, orig_size = rows[next_idx]
            wid = free_worker_ids.pop(0)
            fut = pool.submit(process_pending_row, path_s, orig_size, cfg)
            future_to_meta[fut] = {"path": path_s, "wid": wid, "orig": orig_size, "started": time.time()}
            render_event(f"W{wid:02d} START {Path(path_s).name}", line_mode=line_progress)
            next_idx += 1

        if line_progress:
            render_progress(
                0,
                total,
                saved,
                failed,
                line_mode=True,
                active=len(future_to_meta),
                queued=total - done - len(future_to_meta),
                spin="",
            )
        else:
            render_progress(
                0,
                total,
                saved,
                failed,
                line_mode=False,
                active=len(future_to_meta),
                queued=total - done - len(future_to_meta),
                spin=spinner[spin_idx] + " ",
            )

        last_heartbeat = time.time()
        while future_to_meta:
            done_set, _ = wait(list(future_to_meta.keys()), timeout=1.0, return_when=FIRST_COMPLETED)
            if not done_set:
                now = time.time()
                if now - last_heartbeat >= (1.0 if not line_progress else 8.0):
                    spin_idx = (spin_idx + 1) % len(spinner)
                    render_progress(
                        done,
                        total,
                        saved,
                        failed,
                        line_mode=line_progress,
                        active=len(future_to_meta),
                        queued=total - done - len(future_to_meta),
                        spin=("" if line_progress else spinner[spin_idx] + " "),
                    )
                    last_heartbeat = now
                continue

            for fut in done_set:
                meta = future_to_meta.pop(fut)
                wid = int(meta["wid"])
                free_worker_ids.append(wid)
                path_s, status, orig_size, new_size, err, touched = fut.result()
                elapsed = max(0.0, time.time() - float(meta["started"]))
                if status == "failed":
                    conn.execute(
                        "UPDATE files SET status='failed', error=?, updated_at=? WHERE path=?",
                        (err or "failed", now_ts(), path_s),
                    )
                    failed += 1
                elif status == "skipped":
                    conn.execute(
                        "UPDATE files SET status='skipped', new_size=?, error=?, touched=?, updated_at=? WHERE path=?",
                        (new_size, err, touched, now_ts(), path_s),
                    )
                else:
                    saved += max(0, int(orig_size) - int(new_size))
                    conn.execute(
                        "UPDATE files SET status='done', new_size=?, error=?, touched=?, updated_at=? WHERE path=?",
                        (new_size, err, touched, now_ts(), path_s),
                    )

                delta = max(0, int(orig_size) - int(new_size))
                render_event(
                    f"W{wid:02d} DONE {Path(path_s).name} status={status} saved={fmt_bytes(delta)} t={elapsed:.1f}s",
                    line_mode=line_progress,
                )

                write_ops += 1
                if write_ops >= 5:
                    conn.commit()
                    write_ops = 0

                done += 1
                if line_progress:
                    if done == 1 or done == total or done % progress_every == 0:
                        spin_idx = (spin_idx + 1) % len(spinner)
                        render_progress(
                            done,
                            total,
                            saved,
                            failed,
                            line_mode=True,
                            active=len(future_to_meta),
                            queued=total - done - len(future_to_meta),
                            spin="",
                        )
                else:
                    spin_idx = (spin_idx + 1) % len(spinner)
                    render_progress(
                        done,
                        total,
                        saved,
                        failed,
                        line_mode=False,
                        active=len(future_to_meta),
                        queued=total - done - len(future_to_meta),
                        spin=spinner[spin_idx] + " ",
                    )

                if next_idx < total:
                    n_path_s, n_orig_size = rows[next_idx]
                    wid2 = free_worker_ids.pop(0)
                    n_fut = pool.submit(process_pending_row, n_path_s, n_orig_size, cfg)
                    future_to_meta[n_fut] = {
                        "path": n_path_s,
                        "wid": wid2,
                        "orig": n_orig_size,
                        "started": time.time(),
                    }
                    render_event(f"W{wid2:02d} START {Path(n_path_s).name}", line_mode=line_progress)
                    next_idx += 1

                if not line_progress:
                    render_progress(
                        done,
                        total,
                        saved,
                        failed,
                        line_mode=False,
                        active=len(future_to_meta),
                        queued=total - done - len(future_to_meta),
                        spin=spinner[spin_idx] + " ",
                    )
    except KeyboardInterrupt:
        interrupted = True
        print("\nInterrupted. Saving progress and returning remaining files to pending...")
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        queued_paths = [rows[i][0] for i in range(next_idx, total)]
        running_paths = [future_to_meta[f]["path"] for f in future_to_meta]
        remaining_paths = queued_paths + running_paths
        for fut in list(future_to_meta.keys()):
            fut.cancel()
        if remaining_paths:
            conn.executemany(
                "UPDATE files SET status='pending', updated_at=? WHERE path=?",
                [(now_ts(), p) for p in remaining_paths],
            )
        conn.commit()
        pool.shutdown(wait=False, cancel_futures=True)
        conn.close()
        return 130
    finally:
        if interrupted:
            pass
        else:
            pool.shutdown(wait=True, cancel_futures=False)

    if write_ops:
        conn.commit()

    if not line_progress:
        print()
    print("Run complete.")
    print(f"Estimated saved: {fmt_bytes(saved)}")
    print(f"Failed files: {failed}")
    conn.close()
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    db = Path(args.db).resolve()
    conn = init_db(db)

    rows = conn.execute("SELECT path, orig_size, new_size, status FROM files ORDER BY path").fetchall()

    bad_decode = 0
    bad_size = 0
    missing = 0
    total_checked = 0

    for path_s, orig_size, new_size, status in rows:
        if status not in {"done", "skipped"}:
            continue
        p = Path(path_s)
        total_checked += 1
        if not p.exists():
            missing += 1
            continue
        if not validate_image(p):
            bad_decode += 1
            continue
        current = p.stat().st_size
        if current > orig_size:
            bad_size += 1

    leftovers = 0
    roots = json.loads(get_meta(conn, "roots", "[]") or "[]")
    for r in roots:
        rp = Path(r)
        if not rp.exists():
            continue
        for p in rp.rglob("*.newtmp"):
            leftovers += 1
        for p in rp.rglob("*.besttmp"):
            leftovers += 1
        for p in rp.rglob("*.origtmp"):
            leftovers += 1

    print(f"Verified files: {total_checked}")
    print(f"Missing: {missing}")
    print(f"Decode failures: {bad_decode}")
    print(f"Size violations (new > orig): {bad_size}")
    print(f"Temp leftovers: {leftovers}")

    conn.close()
    if missing or bad_decode or bad_size or leftovers:
        return 2
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    db = Path(args.db).resolve()
    conn = init_db(db)

    counts = dict(conn.execute("SELECT status, COUNT(*) FROM files GROUP BY status").fetchall())
    size_row = conn.execute(
        "SELECT COALESCE(SUM(orig_size),0), COALESCE(SUM(COALESCE(new_size,orig_size)),0) FROM files"
    ).fetchone()
    orig_total = int(size_row[0])
    new_total = int(size_row[1])
    saved = orig_total - new_total

    print("Status counts:")
    for k in ["pending", "processing", "done", "skipped", "failed"]:
        print(f"- {k}: {counts.get(k, 0)}")

    print("Totals:")
    print(f"- original: {fmt_bytes(orig_total)}")
    print(f"- current:  {fmt_bytes(new_total)}")
    print(f"- saved:    {fmt_bytes(saved)}")
    if orig_total > 0:
        print(f"- saved %:  {saved * 100.0 / orig_total:.2f}%")

    failed_rows = conn.execute(
        "SELECT path, error FROM files WHERE status='failed' ORDER BY path LIMIT 20"
    ).fetchall()
    if failed_rows:
        print("Sample failures (up to 20):")
        for p, e in failed_rows:
            print(f"- {p} :: {e}")

    conn.close()
    return 0


def auto_manifest_path(roots: list[Path]) -> Path:
    if len(roots) == 1:
        return roots[0].parent / f"{roots[0].name}.shrink.sqlite"
    return Path.cwd() / "shrink_manifest.sqlite"


def cmd_all(args: argparse.Namespace) -> int:
    if not args.roots:
        print("Error: provide at least one root folder.")
        return 2

    roots = [Path(p).resolve() for p in args.roots]
    db = Path(args.db).resolve() if args.db else auto_manifest_path(roots)

    do_scan = True
    if db.exists() and not args.rescan:
        try:
            conn = init_db(db)
            tracked = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            pending = conn.execute("SELECT COUNT(*) FROM files WHERE status IN ('pending','processing')").fetchone()[0]
            conn.close()
            if tracked > 0:
                do_scan = False
                print(f"Using existing manifest: {db}")
                print(f"Pending/resumable files: {pending}")
                print("Tip: add --rescan to rebuild manifest from disk.")
        except Exception:
            do_scan = True

    if do_scan:
        scan_args = argparse.Namespace(
            db=str(db),
            roots=[str(r) for r in roots],
            threshold_mb=args.threshold_mb,
            target_mb=args.target_mb,
            max_ok_mb=args.max_ok_mb,
            min_side=args.min_side,
            keep_orig=args.keep_orig,
            magick_thread_limit=args.magick_thread_limit,
        )
        ret = cmd_scan(scan_args)
        if ret != 0:
            return ret

    run_args = argparse.Namespace(
        db=str(db),
        workers=args.workers,
        limit=args.limit,
        progress_every=args.progress_every,
        tty_progress=args.tty_progress,
        line_progress=args.line_progress,
    )
    ret = cmd_run(run_args)
    if ret != 0:
        return ret

    if not args.no_verify:
        verify_args = argparse.Namespace(db=str(db))
        ret = cmd_verify(verify_args)
        if ret != 0:
            return ret

    report_args = argparse.Namespace(db=str(db))
    return cmd_report(report_args)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Fail-safe image shrinker.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s run /path/to/folder
  %(prog)s /path/to/folder --workers 10
  %(prog)s /path/to/folder --workers 10 --db custom.sqlite
  %(prog)s /mnt/ssd/refs --workers 8 --threshold-mb 3

Advanced subcommands (use if you need step-by-step control):
  %(prog)s scan --db x --roots /path ...
  %(prog)s run --db x --workers 8
  %(prog)s verify --db x
  %(prog)s report --db x
""",
    )

    sub = p.add_subparsers(dest="cmd", help="Advanced subcommands")

    a = sub.add_parser("all", help="Scan + run + verify + report")
    a.add_argument("roots", nargs="+", help="Folder(s) to process")
    a.add_argument("--db", help="Manifest path (auto-generated if not set)")
    a.add_argument("--workers", "-j", type=int, default=6)
    a.add_argument("--threshold-mb", type=float, default=3.0, help="Min size to compress (default 3)")
    a.add_argument("--target-mb", type=float, default=3.2, help="Target output size (default 3.2)")
    a.add_argument("--max-ok-mb", type=float, default=4.0, help="Max acceptable output size (default 4)")
    a.add_argument("--min-side", type=int, default=900, help="Min dimension when resizing (default 900)")
    a.add_argument("--magick-thread-limit", type=int, default=1, help="Threads per ImageMagick process (default 1)")
    a.add_argument("--keep-orig", action="store_true", help="Keep .orig backup after success")
    a.add_argument("--no-verify", action="store_true", help="Skip final verification pass")
    a.add_argument("--rescan", action="store_true", help="Force rebuild manifest before run")
    a.add_argument("--limit", type=int, default=0, help="Process only first N files (0=all)")
    a.add_argument("--progress-every", type=int, default=25)
    a.add_argument("--tty-progress", action="store_true", help="Deprecated: tty redraw is default")
    a.add_argument("--line-progress", action="store_true", help="Force line-by-line progress output")
    a.set_defaults(func=cmd_all)

    s = sub.add_parser("scan", help="Scan roots and build manifest")
    s.add_argument("--db", required=True)
    s.add_argument("--roots", nargs="+", required=True)
    s.add_argument("--threshold-mb", type=float, default=3.0)
    s.add_argument("--target-mb", type=float, default=3.2)
    s.add_argument("--max-ok-mb", type=float, default=4.0)
    s.add_argument("--min-side", type=int, default=900)
    s.add_argument("--magick-thread-limit", type=int, default=1)
    s.add_argument("--keep-orig", action="store_true")
    s.set_defaults(func=cmd_scan)

    r = sub.add_parser("run", help="Process pending files")
    r.add_argument("--db", help="Manifest path (optional if root folder is provided)")
    r.add_argument("roots", nargs="*", help="Optional root folder(s); run full flow when provided")
    r.add_argument("--workers", "-j", type=int, default=6)
    r.add_argument("--limit", type=int, default=0)
    r.add_argument("--progress-every", type=int, default=25)
    r.add_argument("--tty-progress", action="store_true", help="Deprecated: tty redraw is default")
    r.add_argument("--line-progress", action="store_true", help="Force line-by-line progress output")
    r.add_argument("--threshold-mb", type=float, default=3.0)
    r.add_argument("--target-mb", type=float, default=3.2)
    r.add_argument("--max-ok-mb", type=float, default=4.0)
    r.add_argument("--min-side", type=int, default=900)
    r.add_argument("--magick-thread-limit", type=int, default=1)
    r.add_argument("--keep-orig", action="store_true")
    r.add_argument("--no-verify", action="store_true")
    r.add_argument("--rescan", action="store_true")
    r.set_defaults(func=cmd_run)

    v = sub.add_parser("verify", help="Verify outputs")
    v.add_argument("--db", required=True)
    v.set_defaults(func=cmd_verify)

    rp = sub.add_parser("report", help="Show summary")
    rp.add_argument("--db", required=True)
    rp.set_defaults(func=cmd_report)

    return p


def main(argv: list[str]) -> int:
    parser = build_parser()
    if not argv:
        parser.print_help()
        return 2

    command_names = {"all", "scan", "run", "verify", "report", "-h", "--help"}
    if argv[0] not in command_names:
        argv = ["all", *argv]

    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        parser.print_help()
        return 2
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
