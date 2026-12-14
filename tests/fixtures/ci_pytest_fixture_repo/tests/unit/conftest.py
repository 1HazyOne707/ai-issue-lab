import pytest

@pytest.fixture
def database(engine):
    return {"origin": "unit-override", "engine": engine}

@pytest.fixture
def engine():
    return "unit-engine"
