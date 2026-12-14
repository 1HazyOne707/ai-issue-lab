import pytest

@pytest.fixture(autouse=True)
def workspace(settings):
    return prepare_workspace(settings)

@pytest.fixture
def settings():
    return {"mode": "isolated"}

def prepare_workspace(settings):
    return {"settings": settings, "ready": True}
