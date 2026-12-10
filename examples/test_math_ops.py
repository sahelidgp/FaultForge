from math_ops import add, is_positive, is_greater_than_ten


def test_add():
    assert add(2, 3) == 5


def test_is_positive():
    assert is_positive(5) is True
    assert is_positive(0) is False


def test_is_greater_than_ten():
    # Intentionally weak test: passes even if '>' mutates to '>=' (missing num == 10 boundary)
    assert is_greater_than_ten(15) is True
