import pytest

from bill_splitter import balances, format_rupees, settle_up, split_by_shares, split_equally, to_paise


def test_money():
    assert to_paise("19.99") == 1999
    assert format_rupees(-1999) == "-₹19.99"


def test_equal_split():
    assert split_equally(9000, ["asha", "ravi", "meera"]) == {"asha": 3000, "ravi": 3000, "meera": 3000}


def test_shares():
    assert split_by_shares(9000, {"asha": 2, "ravi": 1}) == {"asha": 6000, "ravi": 3000}


def test_zero_shares_pay_nothing():
    assert split_by_shares(5000, {"asha": 1, "ravi": 0}) == {"asha": 5000, "ravi": 0}


def test_equal_split_is_fair():
    parts = split_equally(1000, list("abcdefg")).values()
    assert max(parts) - min(parts) <= 1


def test_nobody_to_split_with():
    with pytest.raises(ValueError):
        split_equally(100, [])


def test_settle_up():
    trip = [("asha", 9000, ["asha", "ravi", "meera"])]
    assert balances(trip) == {"asha": 6000, "ravi": -3000, "meera": -3000}
    assert sorted(settle_up(trip)) == [("meera", "asha", 3000), ("ravi", "asha", 3000)]
