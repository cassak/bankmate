from bankmate.genbi.chart import suggest_chart
from bankmate.genbi.executor import to_json_value


def test_category_and_number_gives_bar():
    chart = suggest_chart(["region", "clients"], [["Prague", 663], ["south Moravia", 937]])
    assert chart == {"type": "bar", "x": "region", "y": ["clients"]}


def test_dates_give_line():
    rows = [["1998-01-01", 10.5], ["1998-02-01", 12.0], ["1998-03-01", 9.0]]
    assert suggest_chart(["month", "total_amount"], rows)["type"] == "line"


def test_numeric_year_is_x_axis():
    chart = suggest_chart(["year", "loans_count"], [[1993, 20], [1994, 101], [1995, 106]])
    assert chart == {"type": "line", "x": "year", "y": ["loans_count"]}


def test_single_value_or_wide_table_has_no_chart():
    assert suggest_chart(["bad_loans"], [[76]]) is None
    assert suggest_chart(["a", "b"], [["x", 1]]) is None
    rows = [["id", "name", "region", 1]] * 5
    assert suggest_chart(["id", "name", "region", "n"], rows) is None


def test_to_json_value():
    from datetime import date
    from decimal import Decimal

    assert to_json_value(Decimal("5.00")) == 5
    assert to_json_value(Decimal("5.25")) == 5.25
    assert to_json_value(date(1998, 12, 31)) == "1998-12-31"


def test_result_facts_are_computed_not_guessed():
    from bankmate.genbi.prompts import format_result

    rows = [["1996-01-01", 500.0], ["1997-01-01", 636.3], ["1998-01-01", 698.7]]
    text = format_result(["year", "total"], rows, 3, False)
    assert "максимум 698.70 (1998-01-01)" in text
    assert "минимум 500.00 (1996-01-01)" in text
    assert "сумма 1 835.00" in text


def test_no_sum_for_rates_and_averages():
    from bankmate.genbi.prompts import format_result

    text = format_result(["job", "deposit_rate"], [["student", 28.7], ["retired", 22.8]], 2, False)
    assert "максимум 28.70 (student)" in text
    assert "сумма" not in text


def test_bank_examples_only_with_bank_tables():
    from bankmate.genbi.prompts import sql_messages

    assert "Top 3 regions" in sql_messages("TABLE bank.loans (~1 rows)", "q")[0]["content"]
    assert "Top 3 regions" not in sql_messages("TABLE uploads.sales (~1 rows)", "q")[0]["content"]


def test_series_with_different_scales_keep_last_metric():
    rows = [["primary", 591, 6851, 8.6], ["secondary", 2450, 23202, 10.6], ["tertiary", 1996, 13301, 15.0]]
    chart = suggest_chart(["education", "subscriptions", "total", "rate"], rows)
    assert chart == {"type": "bar", "x": "education", "y": ["rate"]}


def test_series_with_similar_scales_stay_together():
    rows = [["1997", 100, 120], ["1998", 130, 90]]
    assert suggest_chart(["year", "credit", "debit"], rows)["y"] == ["credit", "debit"]
