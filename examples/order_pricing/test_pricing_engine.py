"""Happy-path test suite achieving high line coverage while missing boundary assertions."""

from pricing_engine import (
    apply_loyalty_points,
    average_cart_value,
    calculate_bulk_discount,
    compute_shipping_fee,
    evaluate_fraud_risk,
)


def test_bulk_discount_paths():
    assert calculate_bulk_discount(10.0, 0) == 0.0
    assert calculate_bulk_discount(10.0, 25, is_vip=True) == 162.5
    assert calculate_bulk_discount(10.0, 12, is_vip=False) == 108.0


def test_shipping_fee_paths():
    assert compute_shipping_fee(120.0, express=False, items_count=2) == 0.0
    assert compute_shipping_fee(50.0, express=True, items_count=8) == 19.5
    assert compute_shipping_fee(50.0, express=False, items_count=0) == 0.0


def test_fraud_risk_paths():
    assert evaluate_fraud_risk(6000.0, 0, True) == "BLOCK"
    assert evaluate_fraud_risk(100.0, 4, False) == "REVIEW"
    assert evaluate_fraud_risk(50.0, 0, False) == "ALLOW"


def test_loyalty_points_paths():
    assert apply_loyalty_points(100, 0) == 100
    assert apply_loyalty_points(100, 25, bonus_active=True) == 150
    assert apply_loyalty_points(100, 25, bonus_active=False) == 125


def test_average_cart_value_paths():
    assert average_cart_value([]) == 0.0
    assert average_cart_value([10.0, 20.0, 30.0]) == 20.0
