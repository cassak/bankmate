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


def cmd_load_berka(source: str) -> int:
    import psycopg

    from bankmate.config import get_settings
    from bankmate.genbi import berka
    from bankmate.genbi.catalog import ensure_reader_role
    from bankmate.mcp_bank.core import ensure_core_role

    db.init_schema()
    print(f"Загружаю датасет Berka из {source} в схему bank…")
    with psycopg.connect(get_settings().database_url, autocommit=True) as conn:
        counts = berka.load(conn, Path(source))
        ensure_reader_role(conn)  # права на только что созданные таблицы
        ensure_core_role(conn, get_settings().mcp_core_password)
    print(f"✓ Готово: {sum(counts.values()):,} строк".replace(",", " "))
    return 0


def cmd_replay_dlq() -> int:
    from bankmate.config import get_settings
    from bankmate.ingestion.worker import replay_dlq

    n = replay_dlq(get_settings().kafka_bootstrap)
    print(f"✓ Возвращено в очередь: {n}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="bankmate")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_ingest = sub.add_parser("ingest", help="Загрузить документы в базу знаний")
    p_ingest.add_argument("paths", nargs="+")
    p_berka = sub.add_parser("load-berka", help="Загрузить банковский датасет Berka в PostgreSQL")
    p_berka.add_argument("source", nargs="?", default="data/public/berka")
    sub.add_parser("replay-dlq", help="Вернуть события из DLQ загрузок в очередь")
    args = parser.parse_args()
    if args.cmd == "ingest":
        sys.exit(cmd_ingest(args.paths))
    if args.cmd == "load-berka":
        sys.exit(cmd_load_berka(args.source))
    if args.cmd == "replay-dlq":
        sys.exit(cmd_replay_dlq())


if __name__ == "__main__":
    main()
