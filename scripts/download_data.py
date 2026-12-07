"""Скачивает публичные банковские документы в data/public/docs.

Только stdlib — запускается любым python3 (в т.ч. 3.9 на хосте):
    python3 scripts/download_data.py
"""

import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "data" / "public" / "docs"
UA = "bankmate-data-fetcher/0.1 (pet project; public data)"

PDFS = {
    # EBA: Руководство по выдаче и мониторингу кредитов (EBA/GL/2020/06), ~100 стр.
    "EBA_GL_2020_06_loan_origination.pdf": (
        "https://www.eba.europa.eu/sites/default/files/document_library/Publications/"
        "Guidelines/2020/Guidelines%20on%20loan%20origination%20and%20monitoring/884283/"
        "EBA%20GL%202020%2006%20Final%20Report%20on%20GL%20on%20loan%20origination%20and%20monitoring.pdf"
    ),
}

WIKI = {
    "ru": ["Базель III", "Кредитный риск", "Знай своего клиента", "Отмывание денег"],
    "en": ["Basel III", "Liquidity coverage ratio", "Know your customer", "Credit risk"],
}


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def wiki_article(lang: str, title: str) -> str:
    qs = urllib.parse.urlencode(
        {
            "action": "query",
            "prop": "extracts",
            "explaintext": 1,
            "redirects": 1,
            "format": "json",
            "titles": title,
        }
    )
    data = json.loads(fetch(f"https://{lang}.wikipedia.org/w/api.php?{qs}"))
    page = next(iter(data["query"]["pages"].values()))
    return page.get("extract", "")


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    errors = 0

    for name, url in PDFS.items():
        path = OUT / name
        if path.exists():
            print(f"= {name} (уже есть)")
            continue
        try:
            data = fetch(url)
            if not data.startswith(b"%PDF"):
                raise ValueError("сервер вернул не PDF")
            path.write_bytes(data)
            print(f"✓ {name} ({len(data) // 1024} КБ)")
        except Exception as e:
            print(f"✗ {name}: {e}", file=sys.stderr)
            errors += 1

    for lang, titles in WIKI.items():
        for title in titles:
            path = OUT / f"wiki_{lang}_{title.replace(' ', '_')}.md"
            if path.exists():
                print(f"= {path.name} (уже есть)")
                continue
            try:
                text = wiki_article(lang, title)
                if not text:
                    raise ValueError("статья не найдена")
                src = f"https://{lang}.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}"
                path.write_text(
                    f"# {title}\n\nИсточник: {src} (CC BY-SA 4.0)\n\n{text}\n", encoding="utf-8"
                )
                print(f"✓ {path.name}")
            except Exception as e:
                print(f"✗ {lang}:{title}: {e}", file=sys.stderr)
                errors += 1

    print(f"\nГотово: {OUT}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
