# shrink-images

Fail-safe image compression tool for large reference libraries.

It scans images, compresses only oversized files, and atomically replaces originals **only when the result is valid and smaller**.

## What it does

- Finds images over a size threshold (default: `3 MB`)
- Tries multiple conversion candidates and keeps the best valid one
- Replaces files in place with rollback safety (`.origtmp` during swap)
- Tracks progress in a SQLite manifest so interrupted runs resume cleanly
- Runs in parallel with per-worker logs (`W01 START`, `W01 DONE`, ...)

## Requirements

- Python 3.10+
- ImageMagick CLI tools available in `PATH` (`magick`, `identify`)

## Quick start

Run full flow (scan + run + verify + report):

```bash
python3 shrink_images.py run "/path/to/images"
```

With explicit manifest path:

```bash
python3 shrink_images.py run "/path/to/images" --db "/path/to/images.shrink.sqlite"
```

Resume an existing manifest directly:

```bash
python3 shrink_images.py run --db "/path/to/images.shrink.sqlite"
```

## Defaults

- `workers`: `6`
- `threshold-mb`: `3.0` (files above this are candidates)
- `target-mb`: `3.2` (aimed output)
- `max-ok-mb`: `4.0` (acceptable upper bound)
- `min-side`: `900` (minimum resized dimension)
- `magick-thread-limit`: `1` (threads per ImageMagick process)
- verification after run: **enabled**

## Useful options

- `--workers N` / `-j N`: number of parallel workers
- `--db PATH`: manifest path (auto-generated if omitted with one root)
- `--rescan`: rebuild manifest from disk before run
- `--no-verify`: skip verification pass
- `--limit N`: process only first N pending files
- `--line-progress`: force line-by-line progress output
- `--threshold-mb FLOAT`, `--target-mb FLOAT`, `--max-ok-mb FLOAT`
- `--min-side INT`, `--magick-thread-limit INT`

## Advanced subcommands

```bash
python3 shrink_images.py scan --db manifest.sqlite --roots "/path"
python3 shrink_images.py run --db manifest.sqlite
python3 shrink_images.py verify --db manifest.sqlite
python3 shrink_images.py report --db manifest.sqlite
```

## Safety model

- Never keeps a larger output
- Validates output decode before replacing original
- Uses atomic move + rollback temp (`.origtmp`)
- Stores statuses: `pending`, `processing`, `done`, `skipped`, `failed`
