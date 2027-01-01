import pytest
from fastapi.testclient import TestClient

from docs_src.concepts.cadwyn_10_behavior.block001 import app


@pytest.mark.parametrize(
    ("version", "name"), [("2025-01-01", "units"), ("2024-01-01", "count")]
)
def test__create_item__in_each_version__should_take_the_name_of_the_version(
    version: str, name: str
):
    client = TestClient(app, headers={"x-api-version": version})

    response = client.post("/items", json={name: 3})

    assert response.status_code == 200, response.json()
    assert response.json() == 3
