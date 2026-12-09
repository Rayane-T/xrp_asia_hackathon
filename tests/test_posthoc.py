from decimal import Decimal

from app.fraud.posthoc import find_collectors


def pay(src, dst, t, amount="100"):
    return {"from": src, "to": dst, "time": t, "amount": Decimal(amount), "hash": f"{src}{dst}{t}"}


def test_two_beneficiaries_forwarding_to_one_wallet_within_the_window_are_flagged():
    flagged = find_collectors([pay("A", "X", 0), pay("B", "X", 120)], 2, 600)
    assert list(flagged) == ["X"] and flagged["X"]["sources"] == ["A", "B"]
    assert flagged["X"]["total"] == Decimal("200")


def test_one_sender_paying_twice_is_not_a_fan_in():
    assert find_collectors([pay("A", "X", 0), pay("A", "X", 10)], 2, 600) == {}


def test_payments_far_apart_in_time_are_not_flagged():
    assert find_collectors([pay("A", "X", 0), pay("B", "X", 5000)], 2, 600) == {}


def test_ordinary_spending_at_different_shops_is_not_flagged():
    assert find_collectors([pay("A", "shop1", 0), pay("B", "shop2", 5), pay("C", "shop3", 9)], 2, 600) == {}


def test_known_good_destinations_are_never_flagged():
    assert find_collectors([pay("A", "X", 0), pay("B", "X", 1)], 2, 600, frozenset({"X"})) == {}


def test_a_collector_used_again_later_exposes_the_new_mules_too():
    payments = [pay("A", "X", 0), pay("B", "X", 60), pay("C", "X", 5000), pay("D", "X", 5100)]
    flagged = find_collectors(payments, 2, 600)
    assert flagged["X"]["sources"] == ["A", "B", "C", "D"] and flagged["X"]["total"] == Decimal("400")


def test_small_payments_cannot_frame_a_wallet():
    from decimal import Decimal
    dust = [dict(pay("A", "victim", 0), amount=Decimal("0.01")), dict(pay("B", "victim", 5), amount=Decimal("0.01"))]
    assert find_collectors(dust, 2, 600, min_amount=Decimal(100)) == {}
