import pandas as pd

from bankmate.genbi.uploads import _comment, _pg_type, _read, to_identifier


def test_identifiers_are_transliterated_snake_case():
    assert to_identifier("Сумма кредита, ₸", "c1") == "summa_kredita"
    assert to_identifier("Қала атауы", "c1") == "qala_atauy"
    assert to_identifier("Net Income (2024)", "c1") == "net_income_2024"
    assert to_identifier("2024 год", "c1") == "c1_2024_god"
    assert to_identifier("!!!", "c7") == "c7"


def test_csv_with_semicolon_and_cp1251():
    data = "Филиал;Выдано\nАлматы;100\nАстана;200\n".encode("cp1251")
    df = _read("branches.csv", data)
    assert list(df.columns) == ["Филиал", "Выдано"]
    assert df["Выдано"].sum() == 300


def test_pg_types():
    assert _pg_type(pd.Series([1, 2, 3])) == "bigint"
    assert _pg_type(pd.Series([1.0, None, 3.0])) == "bigint"
    assert _pg_type(pd.Series([1.5, 2.0])) == "double precision"
    assert _pg_type(pd.Series(pd.to_datetime(["2024-01-01", "2024-02-01"]))) == "date"
    assert _pg_type(pd.Series(["a", "b"])) == "text"


def test_categorical_text_column_gets_enum_comment():
    s = pd.Series(["ok", "debt", "ok", "ok"])
    assert _comment("Статус", s, "text") == "'debt' | 'ok' -- column 'Статус'"
    assert _comment("Имя", pd.Series(["a", "b"]), "text") == "Column 'Имя'"


def test_question_naming_uploaded_table_selects_only_it():
    from bankmate.genbi.catalog import Table, data_context, mentioned_uploads

    tables = [Table("bank", "loans"), Table("uploads", "bank_marketing", "Uploaded from bm.csv")]
    assert mentioned_uploads(tables, "Средний баланс в таблице bank_marketing") == [tables[1]]
    assert mentioned_uploads(tables, "Сколько кредитов?") == []
    assert "1993" in data_context(tables, {"bank.loans"})
    ctx = data_context(tables, {"uploads.bank_marketing"})
    assert "1993" not in ctx and "bm.csv" in ctx
