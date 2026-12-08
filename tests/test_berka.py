from datetime import date

from bankmate.genbi.berka import _client, _loan, _transaction, parse_birth_number, parse_date


def test_parse_date_with_and_without_time():
    assert parse_date("930705") == date(1993, 7, 5)
    assert parse_date("931107 00:00:00") == date(1993, 11, 7)


def test_birth_number_encodes_gender():
    assert parse_birth_number("706213") == ("F", date(1970, 12, 13))
    assert parse_birth_number("450204") == ("M", date(1945, 2, 4))


def test_client_row():
    assert _client(["1", "706213", "18"]) == ["1", "F", date(1970, 12, 13), "18"]


def test_loan_status_is_translated():
    row = _loan(["5314", "1787", "930705", "96396", "12", "8033.00", "B"])
    assert row[-1] == "finished_default"


def test_transaction_codes_are_translated():
    row = _transaction(["695247", "2378", "930101", "PRIJEM", "VKLAD", "700.00", "700.00", "", "", ""])
    assert row[3:5] == ["credit", "cash_deposit"]
    assert row[7:] == [None, None, None]


def test_interest_transaction_without_operation_gets_interest_operation():
    row = _transaction(["1", "2", "931231", "PRIJEM", "", "10.5", "1000", "UROK", "", ""])
    assert (row[4], row[7]) == ("interest", "interest")


def test_cash_withdrawal_type_is_debit():
    row = _transaction(["1", "2", "931231", "VYBER", "VYBER", "100", "900", "", "", ""])
    assert row[3:5] == ["debit", "cash_withdrawal"]
