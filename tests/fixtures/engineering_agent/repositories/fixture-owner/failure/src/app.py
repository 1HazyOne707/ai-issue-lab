def calculate(value: int) -> int:
    if value < 0:
        raise ValueError("fixture failure")
    return value * 2
