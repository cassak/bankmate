import pytest

from bankmate.genbi.sql_guard import UnsafeSQLError, extract_sql, validate


def test_extract_sql_from_markdown_block():
    assert extract_sql("Вот запрос:\n```sql\nSELECT 1;\n```") == "SELECT 1"
    assert extract_sql("SELECT 2;") == "SELECT 2"


def test_select_gets_default_limit():
    assert validate("SELECT count(*) FROM bank.loans").endswith("LIMIT 200")


def test_existing_limit_is_kept():
    assert validate("SELECT * FROM bank.loans LIMIT 5").count("LIMIT") == 1


def test_cte_and_joins_are_allowed():
    sql = """
    WITH bad AS (SELECT account_id FROM bank.loans WHERE status = 'running_debt')
    SELECT d.region, count(*) FROM bad JOIN bank.accounts a USING (account_id)
    JOIN bank.districts d ON d.district_id = a.district_id GROUP BY 1
    """
    assert "WITH bad AS" in validate(sql)


def test_union_is_allowed():
    validate("SELECT 1 AS x FROM bank.loans UNION ALL SELECT 2 FROM uploads.sales")


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM bank.loans",
        "UPDATE bank.loans SET amount = 0",
        "DROP TABLE bank.loans",
        "INSERT INTO bank.loans VALUES (1)",
        "CREATE TABLE bank.x (i int)",
        "SELECT * INTO bank.copy FROM bank.loans",
        "SELECT pg_sleep(10)",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT set_config('statement_timeout', '0', false)",
    ],
)
def test_dangerous_queries_are_rejected_without_retry(sql):
    with pytest.raises(UnsafeSQLError) as e:
        validate(sql)
    assert e.value.retryable is False


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; SELECT 2",
        "SELEC count(*) FROM bank.loans",
        "SELECT FROM WHERE (((",
        "SELECT * FROM public.documents",
        "SELECT * FROM bank.loans.bank_marketing",
        "SELECT * FROM pg_catalog.pg_roles",
        "SELECT * FROM pg_user",
        "SELECT * FROM information_schema.tables",
    ],
)
def test_fixable_errors_are_retryable(sql):
    with pytest.raises(UnsafeSQLError) as e:
        validate(sql)
    assert e.value.retryable is True


def test_multiple_statements_hiding_delete_are_rejected():
    with pytest.raises(UnsafeSQLError):
        validate("SELECT 1; DELETE FROM bank.loans")


ENUMS = {
    ("transactions", "operation"): {"cash_withdrawal", "card_withdrawal", "interest"},
    ("transactions", "purpose"): {"pension", "household"},
    ("cards", "type"): {"junior", "classic", "gold"},
    ("dispositions", "type"): {"owner", "disponent"},
}


def test_value_from_wrong_column_is_retryable_with_hint():
    with pytest.raises(UnsafeSQLError) as e:
        validate("SELECT sum(amount) FROM bank.transactions WHERE operation = 'pension'", enums=ENUMS)
    assert e.value.retryable
    assert "'cash_withdrawal'" in str(e.value)
    assert "use purpose = 'pension' instead" in str(e.value)


def test_valid_enum_values_pass():
    validate("SELECT sum(amount) FROM bank.transactions t WHERE t.purpose IN ('pension', 'household')", enums=ENUMS)


def test_enum_check_resolves_aliases_for_same_column_name():
    sql = (
        "SELECT count(*) FROM bank.cards c JOIN bank.dispositions d ON d.disp_id = c.disp_id "
        "WHERE c.type = 'gold' AND d.type = 'owner'"
    )
    validate(sql, enums=ENUMS)
    with pytest.raises(UnsafeSQLError):
        validate(sql.replace("d.type = 'owner'", "d.type = 'gold'"), enums=ENUMS)


def test_enum_values_are_parsed_from_comments():
    from bankmate.genbi.catalog import Column, Table, enum_values

    t = Table("bank", "cards", columns=[
        Column("type", "text", "'junior' | 'classic' | 'gold'"),
        Column("issued_date", "date", "Card issue date"),
    ])
    assert enum_values([t]) == {("cards", "type"): {"junior", "classic", "gold"}}


def test_referenced_tables():
    from bankmate.genbi.sql_guard import referenced_tables

    sql = "WITH t AS (SELECT * FROM bank.loans) SELECT * FROM t JOIN uploads.sales s ON true"
    assert referenced_tables(sql) == {"bank.loans", "uploads.sales"}
