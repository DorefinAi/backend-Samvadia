"""The API manual is not served on the public address."""
from fastapi.testclient import TestClient

from app.main import app


def test_the_api_manual_and_the_list_of_calls_are_closed():
    client = TestClient(app)  # no "with": the workers are not started
    assert [client.get(p).status_code for p in ("/docs", "/redoc", "/openapi.json")] == [404, 404, 404]
