"""Загрузка датасета Berka (PKDD'99, чешский банк, 1993–1998) в схему `bank`.

Исходные файлы на чешском и с «сырыми» кодами: даты YYMMDD, пол в номере рождения
(у женщин к месяцу прибавлено 50), типы операций PRIJEM/VYDAJ/VYBER. Загрузчик переводит
всё в понятную англоязычную схему с комментариями — по ним LLM пишет SQL.
"""

import csv
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import psycopg

SCHEMA = "bank"

DDL = """
DROP SCHEMA IF EXISTS bank CASCADE;
CREATE SCHEMA bank;
COMMENT ON SCHEMA bank IS 'Anonymized Czech bank data (PKDD''99 Berka dataset), 1993-01-01..1998-12-31, amounts in CZK';

CREATE TABLE bank.districts (
    district_id              integer PRIMARY KEY,
    name                     text NOT NULL,
    region                   text NOT NULL,
    inhabitants              integer,
    municipalities_lt_500    integer,
    municipalities_500_1999  integer,
    municipalities_2000_9999 integer,
    municipalities_ge_10000  integer,
    cities                   integer,
    urban_ratio_pct          numeric(5,1),
    avg_salary               integer,
    unemployment_rate_1995   numeric(5,2),
    unemployment_rate_1996   numeric(5,2),
    entrepreneurs_per_1000   integer,
    crimes_1995              integer,
    crimes_1996              integer
);
CREATE TABLE bank.accounts (
    account_id          integer PRIMARY KEY,
    district_id         integer NOT NULL REFERENCES bank.districts,
    statement_frequency text NOT NULL,
    opened_date         date NOT NULL
);
CREATE TABLE bank.clients (
    client_id   integer PRIMARY KEY,
    gender      char(1) NOT NULL,
    birth_date  date NOT NULL,
    district_id integer NOT NULL REFERENCES bank.districts
);
CREATE TABLE bank.dispositions (
    disp_id    integer PRIMARY KEY,
    client_id  integer NOT NULL REFERENCES bank.clients,
    account_id integer NOT NULL REFERENCES bank.accounts,
    type       text NOT NULL
);
CREATE TABLE bank.cards (
    card_id     integer PRIMARY KEY,
    disp_id     integer NOT NULL REFERENCES bank.dispositions,
    type        text NOT NULL,
    issued_date date NOT NULL
);
CREATE TABLE bank.loans (
    loan_id         integer PRIMARY KEY,
    account_id      integer NOT NULL REFERENCES bank.accounts,
    granted_date    date NOT NULL,
    amount          integer NOT NULL,
    duration_months integer NOT NULL,
    monthly_payment numeric(10,2) NOT NULL,
    status          text NOT NULL
);
CREATE TABLE bank.permanent_orders (
    order_id          integer PRIMARY KEY,
    account_id        integer NOT NULL REFERENCES bank.accounts,
    recipient_bank    text,
    recipient_account text,
    amount            numeric(12,2) NOT NULL,
    purpose           text
);
CREATE TABLE bank.transactions (
    trans_id        integer PRIMARY KEY,
    account_id      integer NOT NULL REFERENCES bank.accounts,
    trans_date      date NOT NULL,
    direction       text NOT NULL,
    operation       text,
    amount          numeric(12,2) NOT NULL,
    balance_after   numeric(12,2) NOT NULL,
    purpose         text,
    partner_bank    text,
    partner_account text
);
"""

INDEXES = """
CREATE INDEX ON bank.transactions (account_id, trans_date);
CREATE INDEX ON bank.transactions (trans_date);
CREATE INDEX ON bank.accounts (district_id);
CREATE INDEX ON bank.clients (district_id);
CREATE INDEX ON bank.dispositions (account_id);
CREATE INDEX ON bank.dispositions (client_id);
CREATE INDEX ON bank.loans (account_id);
"""

COMMENTS = {
    "districts": (
        "Districts (regions) of the Czech Republic with demographic data",
        {
            "name": "District name, e.g. 'Hl.m. Praha' (Prague)",
            "region": (
                "'Prague' | 'central Bohemia' | 'east Bohemia' | 'north Bohemia' | 'south Bohemia' "
                "| 'west Bohemia' | 'north Moravia' | 'south Moravia'"
            ),
            "urban_ratio_pct": "Share of urban inhabitants, %",
            "avg_salary": "Average monthly salary, CZK",
            "unemployment_rate_1995": "Unemployment rate in 1995, % (NULL if unknown)",
            "unemployment_rate_1996": "Unemployment rate in 1996, %",
            "entrepreneurs_per_1000": "Entrepreneurs per 1000 inhabitants",
            "crimes_1995": "Number of committed crimes in 1995 (NULL if unknown)",
            "crimes_1996": "Number of committed crimes in 1996",
        },
    ),
    "accounts": (
        "Bank accounts",
        {
            "district_id": "Branch district of the account",
            "statement_frequency": "'monthly' | 'weekly' | 'after_transaction'",
            "opened_date": "Account opening date",
        },
    ),
    "clients": (
        "Bank clients (individuals)",
        {
            "gender": "'M' | 'F'",
            "birth_date": "Date of birth; age = date_part('year', age(DATE '1999-01-01', birth_date))",
            "district_id": "District where the client lives",
        },
    ),
    "dispositions": (
        "Links clients to accounts (who may operate the account)",
        {"type": "'owner' | 'disponent' (authorized user). Use type = 'owner' to count account holders"},
    ),
    "cards": (
        "Payment cards issued to account dispositions",
        {"type": "'junior' | 'classic' | 'gold'", "issued_date": "Card issue date"},
    ),
    "loans": (
        "Loans granted to accounts",
        {
            "granted_date": "Loan grant date",
            "amount": "Loan amount, CZK",
            "duration_months": "12 | 24 | 36 | 48 | 60",
            "monthly_payment": "Monthly installment, CZK",
            "status": (
                "'finished_ok' (contract finished, no problems) | 'finished_default' (finished, "
                "loan not paid back) | 'running_ok' (running, OK so far) | 'running_debt' "
                "(running, client in debt). Bad loans: status IN ('finished_default','running_debt')"
            ),
        },
    ),
    "permanent_orders": (
        "Standing (permanent) payment orders from accounts",
        {
            "recipient_bank": "Two-letter code of the recipient bank",
            "amount": "Order amount, CZK",
            "purpose": "'household' | 'insurance' | 'loan_payment' | 'leasing' | NULL",
        },
    ),
    "transactions": (
        "Account transactions (~1M rows, 1993-1998)",
        {
            "trans_date": "Transaction date",
            "direction": "'credit' (money in) | 'debit' (money out)",
            "operation": (
                "'cash_deposit' | 'cash_withdrawal' | 'card_withdrawal' | 'incoming_transfer' "
                "| 'outgoing_transfer' | 'interest' -- HOW the money moved"
            ),
            "amount": "Transaction amount, CZK, always positive (see direction)",
            "balance_after": "Account balance after the transaction, CZK",
            "purpose": (
                "'household' | 'insurance' | 'pension' | 'loan_payment' | 'statement_fee' "
                "| 'interest' | 'penalty_interest' | NULL -- WHAT the payment is for"
            ),
            "partner_bank": "Two-letter code of the partner bank (transfers only)",
            "partner_account": "Partner account number (transfers only)",
        },
    ),
}

FREQUENCY = {
    "POPLATEK MESICNE": "monthly",
    "POPLATEK TYDNE": "weekly",
    "POPLATEK PO OBRATU": "after_transaction",
}
DIRECTION = {"PRIJEM": "credit", "VYDAJ": "debit", "VYBER": "debit"}
OPERATION = {
    "VKLAD": "cash_deposit",
    "VYBER": "cash_withdrawal",
    "VYBER KARTOU": "card_withdrawal",
    "PREVOD Z UCTU": "incoming_transfer",
    "PREVOD NA UCET": "outgoing_transfer",
}
PURPOSE = {
    "SIPO": "household",
    "POJISTNE": "insurance",
    "DUCHOD": "pension",
    "UVER": "loan_payment",
    "LEASING": "leasing",
    "SLUZBY": "statement_fee",
    "UROK": "interest",
    "SANKC. UROK": "penalty_interest",
}
LOAN_STATUS = {
    "A": "finished_ok",
    "B": "finished_default",
    "C": "running_ok",
    "D": "running_debt",
}


# ---------- преобразования ----------


def parse_date(value: str) -> date:
    """'930705' или '931107 00:00:00' → 1993-07-05 (все даты датасета — XX век)."""
    v = value.strip()[:6]
    return date(1900 + int(v[:2]), int(v[2:4]), int(v[4:6]))


def parse_birth_number(value: str) -> tuple[str, date]:
    """Номер рождения YYMMDD; у женщин месяц увеличен на 50 → (пол, дата рождения)."""
    v = value.strip()
    month = int(v[2:4])
    gender = "F" if month > 50 else "M"
    return gender, date(1900 + int(v[:2]), month - 50 if month > 50 else month, int(v[4:6]))


def _opt(value: str) -> str | None:
    v = value.strip()
    return v if v and v != "?" else None


def _rows(path: Path) -> Iterator[list[str]]:
    with path.open(encoding="latin-1", newline="") as f:
        reader = csv.reader(f, delimiter=";", quotechar='"')
        next(reader)
        yield from reader


def _district(r):
    return [r[0], r[1], r[2], *(_opt(x) for x in r[3:16])]


def _account(r):
    return [r[0], r[1], FREQUENCY[r[2]], parse_date(r[3])]


def _client(r):
    gender, birth = parse_birth_number(r[1])
    return [r[0], gender, birth, r[2]]


def _disposition(r):
    return [r[0], r[1], r[2], r[3].lower()]


def _card(r):
    return [r[0], r[1], r[2], parse_date(r[3])]


def _loan(r):
    return [r[0], r[1], parse_date(r[2]), r[3], r[4], r[5], LOAN_STATUS[r[6]]]


def _order(r):
    return [r[0], r[1], _opt(r[2]), _opt(r[3]), r[4], PURPOSE.get(r[5].strip())]


def _transaction(r):
    purpose = PURPOSE.get(r[7].strip())
    operation = OPERATION.get(r[4].strip()) or ("interest" if purpose == "interest" else None)
    return [
        r[0], r[1], parse_date(r[2]), DIRECTION[r[3]], operation,
        r[5], r[6], purpose, _opt(r[8]), _opt(r[9]),
    ]  # fmt: skip


# порядок важен: внешние ключи
TABLES = [
    ("districts", "district.asc", _district),
    ("accounts", "account.asc", _account),
    ("clients", "client.asc", _client),
    ("dispositions", "disp.asc", _disposition),
    ("cards", "card.asc", _card),
    ("loans", "loan.asc", _loan),
    ("permanent_orders", "order.asc", _order),
    ("transactions", "trans.asc", _transaction),
]


def _comment_sql(conn: psycopg.Connection) -> None:
    for table, (table_comment, columns) in COMMENTS.items():
        conn.execute(f"COMMENT ON TABLE bank.{table} IS {_quote(table_comment)}")
        for col, text in columns.items():
            conn.execute(f"COMMENT ON COLUMN bank.{table}.{col} IS {_quote(text)}")


def _quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def load(conn: psycopg.Connection, source_dir: Path, log=print) -> dict[str, int]:
    """Пересоздаёт схему bank и загружает в неё файлы *.asc. Возвращает число строк по таблицам."""
    missing = [f for _, f, _ in TABLES if not (source_dir / f).exists()]
    if missing:
        raise FileNotFoundError(
            f"В {source_dir} нет файлов {missing}. Скачайте данные: python3 scripts/download_data.py"
        )
    counts: dict[str, int] = {}
    with conn.transaction():
        conn.execute(DDL)
        for table, filename, convert in TABLES:
            n = 0
            with conn.cursor().copy(f"COPY bank.{table} FROM STDIN") as copy:
                for row in _rows(source_dir / filename):
                    copy.write_row(convert(row))
                    n += 1
            counts[table] = n
            log(f"  {table}: {n:,}".replace(",", " "))
        conn.execute(INDEXES)
        _comment_sql(conn)
    conn.execute("ANALYZE")
    return counts
