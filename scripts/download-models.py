#!/usr/bin/env python3
"""Pre-download TinyASR model packs into tinyasr's verified cache for offline use.

Run with the installed venv Python, from the repo clone:
  ~/.local/share/tinyasr/venv/bin/python scripts/download-models.py --languages fa,en,ar
  ~/.local/share/tinyasr/venv/bin/python scripts/download-models.py --all
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALLED_APP_DIR = Path.home() / ".local/share/tinyasr"
for candidate in (INSTALLED_APP_DIR, REPO_ROOT):
    if (candidate / "server.py").is_file() and str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

try:
    import server  # noqa: E402
except ImportError as exc:  # pragma: no cover - environment hint
    print(
        f"error: could not import server.py (run with the tinyasr venv python): {exc}",
        file=sys.stderr,
    )
    raise SystemExit(1)


def expand_packs(raw_values: list[str]) -> list[str]:
    packs: list[str] = []
    for value in raw_values:
        for token in value.split(","):
            token = token.strip()
            if not token:
                continue
            pack = server.resolve_language(token)
            if pack is None:
                print(
                    f"error: unknown language or pack {token!r}; try --list",
                    file=sys.stderr,
                )
                raise SystemExit(2)
            if pack not in packs:
                packs.append(pack)
    return packs


def cache_path_for(pack: str) -> Path:
    from platformdirs import user_cache_path

    asset = server.CATALOG[pack]
    return user_cache_path("tinyasr") / f"{asset['sha256']}.gz"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Download TinyASR model packs into tinyasr's verified cache.",
    )
    parser.add_argument(
        "--languages", "-l", action="append", default=[], metavar="CODES",
        help="comma-separated language codes or pack IDs (repeatable), e.g. fa,en,ar",
    )
    parser.add_argument(
        "--all", action="store_true",
        help=f"download all {len(server.PACK_IDS)} packs (~1.3 GB total)",
    )
    parser.add_argument("--list", action="store_true", help="list packs and exit")
    args = parser.parse_args(argv)

    if args.list:
        print("PACK\tLANGUAGES\tFORMAT\tSIZE_BYTES")
        for pack in server.PACK_IDS:
            asset = server.CATALOG[pack]
            print(f"{pack}\t{','.join(pack.split('-'))}\t{asset.get('format', '-')}\t{asset.get('size', '-')}")
        return 0

    if args.all:
        packs = list(server.PACK_IDS)
    else:
        packs = expand_packs(args.languages)
    if not packs:
        parser.error("give --languages CODES, --all, or --list")

    failures = 0
    for pack in packs:
        local = server.MODELS_DIR / f"{pack}.tzf.gz"
        if local.is_file():
            print(f"skip {pack}: local model file present at {local}")
            continue
        started = time.time()
        try:
            model = server.Model(pack, vad=server.find_vad_path(), offline=server.OFFLINE)
        except Exception as exc:
            failures += 1
            print(f"FAIL {pack}: {exc}", file=sys.stderr)
            continue
        cache_file = cache_path_for(pack)
        size = cache_file.stat().st_size if cache_file.is_file() else -1
        print(
            f"ok   {pack}: cached at {cache_file} ({size} bytes) and loaded "
            f"in {time.time() - started:.1f}s; model languages: {','.join(model.languages)}"
        )
        del model
    if failures:
        print(f"{failures} pack(s) failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
