"""CLI: python -m bankmate.cli ingest <папка_или_файл> [...]"""

import argparse
import sys
from pathlib import Path

from bankmate import db
from bankmate.rag.ingest import EmptyDocumentError, ingest_file
from bankmate.rag.parsers import SUPPORTED_EXTENSIONS, UnsupportedFileError


def _iter_files(paths: list[str]):
    for p in map(Path, paths):
        if p.is_dir():
            yield from sorted(f for f in p.rglob("*") if f.suffix.lower() in SUPPORTED_EXTENSIONS)
        elif p.is_file():
            yield p
        else:
            print(f"! не найдено: {p}", file=sys.stderr)


def cmd_ingest(paths: list[str]) -> int:
    db.init_schema()
    failed = 0
    for f in _iter_files(paths):
        try:
            r = ingest_file(f.name, f.read_bytes())
        except (UnsupportedFileError, EmptyDocumentError) as e:
            print(f"✗ {f.name}: {e}")
            failed += 1
            continue
        status = "уже загружен" if r.duplicate else f"{r.chunks} чанков"
        print(f"✓ {f.name} (id={r.document_id}): {status}")
    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="bankmate")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_ingest = sub.add_parser("ingest", help="Загрузить документы в базу знаний")
    p_ingest.add_argument("paths", nargs="+")
    args = parser.parse_args()
    if args.cmd == "ingest":
        sys.exit(cmd_ingest(args.paths))


if __name__ == "__main__":
    main()
