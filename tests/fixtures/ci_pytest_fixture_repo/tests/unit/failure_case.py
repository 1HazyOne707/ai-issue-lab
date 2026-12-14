def test_service_uses_unit_database_override(service):
    assert service["database"]["origin"] == "expected-origin"
