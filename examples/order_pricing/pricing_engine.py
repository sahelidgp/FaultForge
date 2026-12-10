"""Realistic e-commerce pricing & risk engine used as a FaultForge benchmark."""


def calculate_bulk_discount(unit_price: float, quantity: int, is_vip: bool = False) -> float:
    """Apply tiered bulk and VIP discounts without exceeding 40% total discount."""
    if quantity <= 0 or unit_price < 0:
        return 0.0

    discount_rate = 0.0
    if quantity >= 20:
        discount_rate = 0.20
    elif quantity >= 10:
        discount_rate = 0.10

    if is_vip and quantity >= 5:
        discount_rate += 0.15

    if discount_rate > 0.40:
        discount_rate = 0.40

    gross = unit_price * quantity
    return round(gross * (1.0 - discount_rate), 2)


def compute_shipping_fee(order_total: float, express: bool = False, items_count: int = 1) -> float:
    """Compute shipping fee with free-shipping threshold and express surcharge."""
    if items_count <= 0:
        return 0.0
    if order_total >= 100.0 and not express:
        return 0.0
    base_fee = 15.0 if express else 7.0
    if items_count > 5:
        base_fee += (items_count - 5) * 1.5
    return round(base_fee, 2)


def evaluate_fraud_risk(amount: float, failed_attempts: int, country_mismatch: bool) -> str:
    """Classify transaction risk level for checkout approval."""
    if amount > 5000.0 and country_mismatch:
        return "BLOCK"
    if failed_attempts >= 3 or (amount > 2000.0 and country_mismatch):
        return "REVIEW"
    return "ALLOW"


def apply_loyalty_points(balance: int, earned: int, bonus_active: bool = False) -> int:
    """Credit loyalty points with optional 2x campaign bonus."""
    if earned <= 0:
        return balance
    total_earned = earned * 2 if bonus_active else earned
    return balance + total_earned


def average_cart_value(totals: list[float], history: list[float] = []) -> float:
    """Compute average cart value (contains an intentional mutable-default pitfall)."""
    if not totals:
        return 0.0
    history.extend(totals)
    return round(sum(totals) / len(totals), 2)
