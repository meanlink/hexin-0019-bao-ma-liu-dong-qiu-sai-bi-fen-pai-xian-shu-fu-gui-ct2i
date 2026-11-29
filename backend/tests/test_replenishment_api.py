import pytest
from fastapi.testclient import TestClient

from conftest import MIGRATIONS, connect, reset_schema, seed_base, add_sweep_diagnosis
from core.passwords import encode_password
from main import app


@pytest.fixture()
def client():
    connection = connect()
    try:
        reset_schema(connection)
        seed_base(connection)
        connection.execute(
            """
            CREATE TABLE schema_migrations
            (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())
            """
        )
        with connection.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO schema_migrations(name) VALUES (%s)",
                [(path.name,) for path in sorted(MIGRATIONS.glob("*.sql"))],
            )
        connection.execute(
            "INSERT INTO users(username,password,role) VALUES "
            "('operator',%s,'operator'),('viewer',%s,'viewer'),('admin',%s,'admin')",
            (
                encode_password("op-pass"),
                encode_password("view-pass"),
                encode_password("admin-pass"),
            ),
        )
        connection.commit()
    finally:
        connection.close()
    with TestClient(app) as test_client:
        yield test_client


def token(client, username, password):
    response = client.post(
        "/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200
    return f"Bearer {response.json()['access_token']}"


def test_full_replenishment_flow_over_http(client):
    connection = connect()
    add_sweep_diagnosis(
        connection, "B-1", revision=1, sample_revision=1, probability=0.5
    )
    add_sweep_diagnosis(
        connection, "B-2", revision=1, sample_revision=1, probability=0.5
    )
    add_sweep_diagnosis(
        connection, "B-4", revision=2, sample_revision=1, probability=0.5
    )
    connection.commit()
    connection.close()

    auth = token(client, "operator", "op-pass")
    headers = {"Authorization": auth}

    response = client.post(
        "/supply/replenishment/sign",
        json={"request_key": "http-sheet-001"},
        headers=headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["retry"] is False
    plan = next(item for item in body["plans"] if item["bank_layout"] == "2x7")
    assert plan["order_qty"] == 2
    order = body["orders"][0]
    order_id = order["id"]

    # Retrying the same sheet never creates a second batch or order.
    retry = client.post(
        "/supply/replenishment/sign",
        json={"request_key": "http-sheet-001"},
        headers=headers,
    )
    assert retry.status_code == 200
    assert retry.json()["retry"] is True
    assert retry.json()["batch_id"] == body["batch_id"]

    # A second, later sheet counts the first open order as in-transit stock.
    second = client.post(
        "/supply/replenishment/sign",
        json={"request_key": "http-sheet-002"},
        headers=headers,
    )
    assert second.status_code == 200
    second_plan = next(
        item for item in second.json()["plans"] if item["bank_layout"] == "2x7"
    )
    assert second_plan["in_transit_qty"] == 2
    assert second_plan["order_qty"] == 0

    # Partial receipt reduces the outstanding quantity and puts a spare on the shelf.
    receipt = client.post(
        f"/supply/replenishment/orders/{order_id}/receipt",
        json={"serials": ["WEB-NEW-1"]},
        headers=headers,
    )
    assert receipt.status_code == 200
    assert receipt.json()["outstanding_qty"] == 1

    orders = client.get("/supply/replenishment/orders", headers=headers)
    assert orders.status_code == 200
    assert len(orders.json()) == 1

    over = client.post(
        f"/supply/replenishment/orders/{order_id}/receipt",
        json={"serials": ["WEB-NEW-2", "WEB-NEW-3"]},
        headers=headers,
    )
    assert over.status_code == 409


def test_viewer_cannot_sign_and_anonymous_is_rejected(client):
    auth = token(client, "viewer", "view-pass")
    denied = client.post(
        "/supply/replenishment/sign",
        json={"request_key": "viewers-sheet-1"},
        headers={"Authorization": auth},
    )
    assert denied.status_code == 403
    anonymous = client.post(
        "/supply/replenishment/sign", json={"request_key": "anonymous-sheet"}
    )
    assert anonymous.status_code == 401
    bad_key = client.post(
        "/supply/replenishment/sign",
        json={"request_key": "bad key"},
        headers={"Authorization": token(client, "operator", "op-pass")},
    )
    assert bad_key.status_code == 422
