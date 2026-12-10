from src.app import calculate


def test_calculate_negative():
    try:
        calculate(-1)
    except ValueError:
        return
    raise AssertionError("expected fixture failure")
