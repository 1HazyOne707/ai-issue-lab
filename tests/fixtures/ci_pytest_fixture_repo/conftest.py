import pytest

@pytest.fixture
def database():
    return {"origin": "repository-root"}

@pytest.fixture
def service(database):
    return {"database": database}
