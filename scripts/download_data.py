"""Скачивает публичные данные: документы в data/public/docs, датасет Berka в data/public/berka.

Только stdlib — запускается любым python3 (в т.ч. 3.9 на хосте):
    python3 scripts/download_data.py
"""

import hashlib
import io
import json
import sys
import zipfile
import urllib.parse
import urllib.request
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data" / "public"
OUT = DATA / "docs"
BERKA_DIR = DATA / "berka"

# PKDD'99 Discovery Challenge — анонимизированные данные чешского банка (1993–1998).
# Оригинальный сайт закрыт; архив сохранён в Web Archive. «id_» — исходные байты файла
# (без него Wayback иногда отдаёт HTML-страницу). Контрольная сумма — от этого снимка.
BERKA_URL = "https://web.archive.org/web/20070214120527id_/http://lisp.vse.cz/pkdd99/DATA/data_berka.zip"
BERKA_SHA256 = "affa4477572e9d8f2de6beff8a525d37c056d5d8e4a9670dd8c7636208c002ce"
# UCI Bank Marketing: 45 211 клиентов португальского банка и итоги маркетинговых звонков.
# Это пример «своей таблицы» для загрузки в чат (CSV → GenBI). Лицензия CC BY 4.0.
UCI_URL = "https://archive.ics.uci.edu/static/public/222/bank+marketing.zip"
UCI_SHA256 = "e0bf5f5de5b846e2f18e9d90606637267d46dfa260e0f17bb12e605db5efbeb4"
UCI_DIR = DATA / "uci"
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


def download_berka() -> None:
    if (BERKA_DIR / "trans.asc").exists():
        print("= berka (уже есть)")
        return
    data = fetch(BERKA_URL)
    digest = hashlib.sha256(data).hexdigest()
    if digest != BERKA_SHA256:
        raise ValueError(f"контрольная сумма не совпала: {digest}")
    BERKA_DIR.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for name in z.namelist():
            if name.endswith(".asc"):
                (BERKA_DIR / Path(name).name).write_bytes(z.read(name))
    print(f"✓ berka ({len(data) // 1024 // 1024} МБ, 8 таблиц)")


def download_uci() -> None:
    target = UCI_DIR / "bank_marketing.csv"
    if target.exists():
        print("= uci bank marketing (уже есть)")
        return
    data = fetch(UCI_URL)
    digest = hashlib.sha256(data).hexdigest()
    if digest != UCI_SHA256:
        raise ValueError(f"контрольная сумма не совпала: {digest}")
    with zipfile.ZipFile(io.BytesIO(data)) as outer:
        with zipfile.ZipFile(io.BytesIO(outer.read("bank.zip"))) as inner:
            csv = inner.read("bank-full.csv")
    UCI_DIR.mkdir(parents=True, exist_ok=True)
    target.write_bytes(csv)
    rows = csv.count(b"\n") - 1
    print(f"✓ uci bank marketing ({rows} строк) → {target}")


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    errors = 0

    for name, step in (("berka", download_berka), ("uci", download_uci)):
        try:
            step()
        except Exception as e:
            print(f"✗ {name}: {e}", file=sys.stderr)
            errors += 1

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
