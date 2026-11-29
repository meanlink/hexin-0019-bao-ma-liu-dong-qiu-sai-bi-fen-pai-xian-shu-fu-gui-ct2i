import math
from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import connect, reset_schema, seed_base, add_sweep_diagnosis
from core.errors import DomainError
from domain.replenishment import (
    build_snapshot,
    latest_valid_diagnoses,
    minimum_cover,
    plan_from_snapshot,
    receive_stock,
    sign_batch,
)
from domain.replenishment_input import ReceiptInput, ReplenishmentSignInput
from domain.spare_handling import return_to_stock


@pytest.fixture()
def conn():
    connection = connect()
    reset_schema(connection)
    seed_base(connection)
    yield connection
    connection.rollback()
    connection.close()


# --- Poisson-binomial coverage -------------------------------------------------


def binomial_cdf(trials, probability, quantity):
    cumulative = 0.0
    for successes in range(quantity + 1):
        cumulative += (
            math.comb(trials, successes)
            * probability**successes
            * (1 - probability) ** (trials - successes)
        )
    return cumulative


@pytest.mark.parametrize(
    "probabilities,expected",
    [
        ([], 0),
        ([0.5], 1),  # P(X<=0)=0.5 < 0.9
        ([0.5, 0.5], 2),  # P(X<=1)=0.75 < 0.9
        ([0.5, 0.5, 0.5], 3),  # P(X<=2)=0.875 < 0.9
        ([0.1, 0.1, 0.1], 1),  # P(X<=1)=0.972 >= 0.9
        ([0.05, 0.05, 0.05, 0.05], 1),  # P(X=0)=0.95^4=0.8145 < 0.9
        ([0.9, 0.9, 0.9], 3),
    ],
)
def test_minimum_cover_independent_faults(probabilities, expected):
    assert minimum_cover(probabilities) == expected


def test_minimum_cover_matches_binomial_cdf():
    for trials in (1, 4, 8):
        probability = 0.3
        quantities = [
            quantity
            for quantity in range(trials + 1)
            if binomial_cdf(trials, probability, quantity) >= 0.9
        ]
        assert minimum_cover([probability] * trials) == quantities[0]


def test_minimum_cover_heterogeneous_probabilities():
    # Independent but non-identical boards: full Poisson-binomial enumeration.
    probabilities = [0.8, 0.1, 0.1]
    # P(X=0)=0.2*0.9*0.9=0.162; P(X<=1)=0.162 + 0.8*0.9*0.9 + 2*0.2*0.1*0.9
    assert minimum_cover(probabilities) == 2
    assert pytest.approx(0.162, abs=1e-12) == (1 - 0.8) * 0.9 * 0.9


# --- Latest valid diagnosis selection ------------------------------------------


def test_latest_valid_diagnosis_skips_active_cards(conn):
    _, d1 = add_sweep_diagnosis(
        conn, "B-1", revision=1, sample_revision=1, probability=0.7
    )
    add_sweep_diagnosis(conn, "B-2", revision=1, sample_revision=1, probability=0.6)
    conn.execute(
        "INSERT INTO restoration_card(board_code,diagnosis_id,diagnosed_revision,mode,"
        "source_meter,source_operator,status) VALUES ('B-1',%s,1,'reseat','MTR-N7','op','allocated')",
        (d1,),
    )
    rows = latest_valid_diagnoses(conn)
    codes = {row["board_code"] for row in rows}
    assert codes == {"B-2"}


def test_released_and_cancelled_boards_remain_candidates(conn):
    _, d1 = add_sweep_diagnosis(
        conn, "B-1", revision=1, sample_revision=1, probability=0.7
    )
    conn.execute(
        "INSERT INTO restoration_card(board_code,diagnosis_id,diagnosed_revision,mode,"
        "source_meter,source_operator,status) VALUES ('B-1',%s,1,'reseat','MTR-N7','op','released')",
        (d1,),
    )
    rows = latest_valid_diagnoses(conn)
    assert {row["board_code"] for row in rows} == {"B-1"}


def test_stale_diagnoses_are_ignored(conn):
    # Diagnosis lags the sweep sample revision -> the edited sweep invalidates it.
    add_sweep_diagnosis(
        conn, "B-1", revision=1, sample_revision=2, probability=0.7, diag_sample=1
    )
    assert latest_valid_diagnoses(conn) == []
    # A fresh diagnosis on the current sample becomes the valid one.
    _, d2 = add_sweep_diagnosis(
        conn, "B-1", revision=1, sample_revision=2, probability=0.4
    )
    rows = latest_valid_diagnoses(conn)
    assert len(rows) == 1 and rows[0]["diagnosis_id"] == d2


def test_sweep_on_prior_harness_revision_is_ignored(conn):
    # B-4 currently runs revision 2; a revision-1 sweep cannot feed replenishment.
    add_sweep_diagnosis(
        conn, "B-4", revision=1, sample_revision=1, probability=0.9, sweep_revision=1
    )
    assert latest_valid_diagnoses(conn) == []
    _, d2 = add_sweep_diagnosis(
        conn, "B-4", revision=2, sample_revision=1, probability=0.9
    )
    rows = latest_valid_diagnoses(conn)
    assert rows[0]["diagnosis_id"] == d2


def test_latest_diagnosis_wins_per_board(conn):
    _, d1 = add_sweep_diagnosis(
        conn, "B-1", revision=1, sample_revision=1, probability=0.2
    )
    _, d2 = add_sweep_diagnosis(
        conn, "B-1", revision=1, sample_revision=2, probability=0.8
    )
    rows = latest_valid_diagnoses(conn)
    assert len(rows) == 1
    assert rows[0]["diagnosis_id"] == d2
    assert rows[0]["mapping_shift_probability"] == pytest.approx(0.8)


# --- Signing --------------------------------------------------------------------


def three_shift_boards(conn):
    # Three independent 2x7 boards at p=0.5 -> cover of 3 (P(X<=2)=0.875 < 0.9).
    add_sweep_diagnosis(conn, "B-1", revision=1, sample_revision=1, probability=0.5)
    add_sweep_diagnosis(conn, "B-2", revision=1, sample_revision=1, probability=0.5)
    add_sweep_diagnosis(conn, "B-4", revision=2, sample_revision=1, probability=0.5)


def test_sign_deducts_available_and_in_transit(conn):
    three_shift_boards(conn)
    result = sign_batch(conn, "sheet-0001", "operator")
    plans = {plan["bank_layout"]: plan for plan in result["plans"]}
    # 2x7: need 3, one spare on shelf (the other is reserved), nothing in transit -> order 2.
    assert plans["2x7"]["needed_qty"] == 3
    assert plans["2x7"]["available_qty"] == 1
    assert plans["2x7"]["in_transit_qty"] == 0
    assert plans["2x7"]["order_qty"] == 2
    # No 1x7 board can exist (boards are dual-bank only): shelf stock never creates an order.
    assert plans["1x7"]["needed_qty"] == 0
    assert plans["1x7"]["available_qty"] == 1
    assert plans["1x7"]["order_qty"] == 0
    assert len(result["orders"]) == 1
    order = result["orders"][0]
    assert order["bank_layout"] == "2x7"
    assert order["order_qty"] == order["outstanding_qty"] == 2
    assert order["status"] == "open"


def test_later_sheet_counts_earlier_open_orders(conn):
    three_shift_boards(conn)
    first = sign_batch(conn, "sheet-0001", "operator")
    assert first["orders"][0]["order_qty"] == 2
    second = sign_batch(conn, "sheet-0002", "operator")
    plan = next(plan for plan in second["plans"] if plan["bank_layout"] == "2x7")
    assert plan["in_transit_qty"] == 2
    assert plan["order_qty"] == 0
    assert second["orders"] == []
    # The first order stays open and untouched.
    orders = conn.execute("SELECT count(*) AS n FROM replenishment_order").fetchone()
    assert orders["n"] == 1


def test_retry_same_key_is_idempotent_and_uses_snapshot(conn):
    three_shift_boards(conn)
    first = sign_batch(conn, "sheet-0001", "operator")
    # Stock and diagnoses change before the retry; the original sheet must not move.
    conn.execute(
        "INSERT INTO spare_harness(serial,bank_layout,state) VALUES ('S-A3','2x7','spare')"
    )
    add_sweep_diagnosis(conn, "B-1", revision=1, sample_revision=3, probability=0.05)
    retry = sign_batch(conn, "sheet-0001", "operator")
    assert retry["retry"] is True
    assert retry["batch_id"] == first["batch_id"]
    plan = next(plan for plan in retry["plans"] if plan["bank_layout"] == "2x7")
    assert plan["available_qty"] == 1
    assert plan["order_qty"] == 2
    boards = {row["board_code"] for row in plan["boards"]}
    assert boards == {"B-1", "B-2", "B-4"}
    assert (
        conn.execute("SELECT count(*) AS n FROM replenishment_batch").fetchone()["n"]
        == 1
    )
    assert (
        conn.execute("SELECT count(*) AS n FROM replenishment_order").fetchone()["n"]
        == 1
    )


def test_retry_after_partial_receipt_keeps_original_order(conn):
    three_shift_boards(conn)
    signed = sign_batch(conn, "sheet-0001", "operator")
    order_id = signed["orders"][0]["id"]
    receive_stock(conn, order_id, ["NEW-1"])
    retry = sign_batch(conn, "sheet-0001", "operator")
    assert retry["retry"] is True
    plan = next(plan for plan in retry["plans"] if plan["bank_layout"] == "2x7")
    assert plan["order_qty"] == 2
    assert (
        conn.execute("SELECT count(*) AS n FROM replenishment_order").fetchone()["n"]
        == 1
    )


def test_snapshot_recompute_matches_live_calculation(conn):
    three_shift_boards(conn)
    snapshot = build_snapshot(conn)
    rebuilt = plan_from_snapshot(snapshot)
    assert [plan["order_qty"] for plan in rebuilt] == [
        plan["order_qty"] for plan in snapshot["plans"]
    ]


def test_concurrent_signing_never_double_counts_stock(conn):
    three_shift_boards(conn)
    conn.commit()

    def sign(key):
        with connect() as local:
            return sign_batch(local, key, "operator")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(sign, ["sheet-conc-1", "sheet-conc-2"]))
    ordered = sorted(results, key=lambda item: item["batch_id"])
    assert ordered[0]["orders"][0]["order_qty"] == 2
    assert ordered[1]["orders"] == []
    total = conn.execute(
        "SELECT coalesce(sum(order_qty),0) AS total FROM replenishment_order"
    ).fetchone()
    assert total["total"] == 2


# --- Receipts -------------------------------------------------------------------


def test_partial_receipt_then_close_reduces_outstanding(conn):
    three_shift_boards(conn)
    order_id = sign_batch(conn, "sheet-0001", "operator")["orders"][0]["id"]
    first = receive_stock(conn, order_id, ["NEW-1"])
    assert first["outstanding_qty"] == 1
    assert first["received_qty"] == 1
    assert first["status"] == "open"
    new_spare = conn.execute(
        "SELECT * FROM spare_harness WHERE serial='NEW-1'"
    ).fetchone()
    assert new_spare["state"] == "spare"
    assert new_spare["replenishment_order_id"] == order_id
    second = receive_stock(conn, order_id, ["NEW-2"])
    assert second["outstanding_qty"] == 0
    assert second["received_qty"] == 2
    assert second["status"] == "closed"


def test_receipt_rejects_over_delivery_and_duplicates(conn):
    three_shift_boards(conn)
    order_id = sign_batch(conn, "sheet-0001", "operator")["orders"][0]["id"]
    with pytest.raises(DomainError) as exc:
        receive_stock(conn, order_id, ["N1", "N2", "N3"])
    assert exc.value.status == 409
    with pytest.raises(DomainError) as exc:
        receive_stock(conn, order_id, ["S-A1"])
    assert exc.value.status == 409
    with pytest.raises(DomainError) as exc:
        receive_stock(conn, 99999, ["N1"])
    assert exc.value.status == 404


def test_closed_order_leaves_in_transit_and_feeds_stock(conn):
    three_shift_boards(conn)
    order_id = sign_batch(conn, "sheet-0001", "operator")["orders"][0]["id"]
    receive_stock(conn, order_id, ["NEW-1", "NEW-2"])
    next_sheet = sign_batch(conn, "sheet-0002", "operator")
    plan = next(plan for plan in next_sheet["plans"] if plan["bank_layout"] == "2x7")
    # Closed order no longer counts as in transit; both received units are now on shelf.
    assert plan["in_transit_qty"] == 0
    assert plan["available_qty"] == 3
    assert plan["order_qty"] == 0


def test_returns_to_stock_shrink_the_next_order(conn):
    three_shift_boards(conn)
    # The reserved 2x7 harness comes back to the shelf before signing.
    return_to_stock(conn, "S-A2")
    signed = sign_batch(conn, "sheet-0001", "operator")
    plan = next(plan for plan in signed["plans"] if plan["bank_layout"] == "2x7")
    assert plan["available_qty"] == 2
    assert plan["order_qty"] == 1


def test_board_under_repair_is_excluded_from_signed_sheet(conn):
    three_shift_boards(conn)
    _, diagnosis_id = add_sweep_diagnosis(
        conn, "B-3", revision=1, sample_revision=1, probability=0.9
    )
    conn.execute(
        "INSERT INTO restoration_card(board_code,diagnosis_id,diagnosed_revision,mode,"
        "source_meter,source_operator,status) VALUES ('B-3',%s,1,'reseat','MTR-N7','op','fitted')",
        (diagnosis_id,),
    )
    signed = sign_batch(conn, "sheet-0001", "operator")
    plan = next(plan for plan in signed["plans"] if plan["bank_layout"] == "2x7")
    assert {row["board_code"] for row in plan["boards"]} == {"B-1", "B-2", "B-4"}
    assert plan["needed_qty"] == 3


# --- Input models and router registration ---------------------------------------


def test_request_key_validation():
    assert ReplenishmentSignInput(request_key="pre_match_2026-11").request_key
    with pytest.raises(ValueError):
        ReplenishmentSignInput(request_key="bad key!")


def test_receipt_input_validation():
    assert ReceiptInput(serials=["HAR-1", "HAR-2"]).serials == ["HAR-1", "HAR-2"]
    with pytest.raises(ValueError):
        ReceiptInput(serials=["HAR-1", "HAR-1"])
    with pytest.raises(ValueError):
        ReceiptInput(serials=["x"])


def test_routes_are_registered():
    from main import app

    paths = {route.path for route in app.routes}
    assert "/supply/replenishment/sign" in paths
    assert "/supply/replenishment/orders" in paths
    assert "/supply/replenishment/orders/{order_id}/receipt" in paths
