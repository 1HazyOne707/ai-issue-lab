from src.app import identity


def test_identity():
    assert identity(3) == 3
