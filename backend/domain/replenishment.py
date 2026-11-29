from psycopg.types.json import Jsonb

from core.errors import DomainError

CONFIDENCE = 0.9
LAYOUTS = ("2x7", "1x7")


def minimum_cover(probabilities, confidence=CONFIDENCE):
    """Smallest quantity k with P(X <= k) >= confidence under independent faults."""
    if not probabilities:
        return 0
    distribution = [1.0]
    for probability in probabilities:
        shifted = [0.0] + [value * probability for value in distribution]
        distribution = [value * (1 - probability) for value in distribution]
        distribution += [0.0] * (len(shifted) - len(distribution))
        distribution = [
            distribution[index] + shifted[index] for index in range(len(shifted))
        ]
    cumulative = 0.0
    for quantity, chance in enumerate(distribution):
        cumulative += chance
        if cumulative >= confidence - 1e-12:
            return quantity
    return len(probabilities)


def latest_valid_diagnoses(conn):
    """Latest still-valid diagnosis of every board without an active restoration card."""
    return conn.execute(
        """
        SELECT DISTINCT ON (b.code)
               b.code AS board_code, b.layout AS bank_layout,
               d.id AS diagnosis_id,
               (d.metrics->'probabilities'->>'mapping_shift')::double precision AS mapping_shift_probability
        FROM display_board AS b
        JOIN lamp_sweep AS s ON s.board_code = b.code
        JOIN wire_diagnosis AS d ON d.sweep_id = s.id
        WHERE NOT EXISTS (
                  SELECT 1 FROM restoration_card AS c
                  WHERE c.board_code = b.code AND c.status IN ('allocated','fitted')
              )
          AND s.harness_revision = b.harness_revision
          AND d.sample_revision = s.sample_revision
          AND (d.metrics->'probabilities'->>'mapping_shift') IS NOT NULL
        ORDER BY b.code, d.id DESC
        """
    ).fetchall()


def stock_levels(conn):
    rows = conn.execute(
        """
        SELECT bank_layout,
               count(*) FILTER (WHERE state = 'spare') AS available_qty
        FROM spare_harness GROUP BY bank_layout
        """
    ).fetchall()
    levels = {layout: 0 for layout in LAYOUTS}
    for row in rows:
        levels[row["bank_layout"]] = row["available_qty"]
    return levels


def in_transit_levels(conn):
    rows = conn.execute(
        """
        SELECT bank_layout, coalesce(sum(outstanding_qty), 0) AS in_transit_qty
        FROM replenishment_order WHERE status = 'open' GROUP BY bank_layout
        """
    ).fetchall()
    levels = {layout: 0 for layout in LAYOUTS}
    for row in rows:
        levels[row["bank_layout"]] = int(row["in_transit_qty"])
    return levels


def build_snapshot(conn):
    diagnoses = latest_valid_diagnoses(conn)
    available = stock_levels(conn)
    in_transit = in_transit_levels(conn)
    grouped = {layout: [] for layout in LAYOUTS}
    for row in diagnoses:
        grouped[row["bank_layout"]].append(row)
    plans = []
    for layout in LAYOUTS:
        entries = sorted(grouped[layout], key=lambda row: row["board_code"])
        probabilities = [row["mapping_shift_probability"] for row in entries]
        needed = minimum_cover(probabilities)
        plans.append(
            {
                "bank_layout": layout,
                "needed_qty": needed,
                "available_qty": available[layout],
                "in_transit_qty": in_transit[layout],
                "order_qty": max(0, needed - available[layout] - in_transit[layout]),
                "boards": [
                    {
                        "board_code": row["board_code"],
                        "diagnosis_id": row["diagnosis_id"],
                        "mapping_shift_probability": row["mapping_shift_probability"],
                    }
                    for row in entries
                ],
            }
        )
    return {
        "confidence": CONFIDENCE,
        "independence": "board faults are treated as independent Bernoulli trials",
        "plans": plans,
    }


def plan_from_snapshot(snapshot):
    """Recompute each specification order from a stored snapshot (retry path)."""
    plans = []
    for plan in snapshot["plans"]:
        probabilities = [row["mapping_shift_probability"] for row in plan["boards"]]
        needed = minimum_cover(probabilities, float(snapshot["confidence"]))
        order_qty = max(0, needed - plan["available_qty"] - plan["in_transit_qty"])
        plans.append(
            {
                "bank_layout": plan["bank_layout"],
                "needed_qty": needed,
                "available_qty": plan["available_qty"],
                "in_transit_qty": plan["in_transit_qty"],
                "order_qty": order_qty,
                "boards": plan["boards"],
            }
        )
    return plans


def _serialise(snapshot, plans):
    result = {
        "confidence": snapshot["confidence"],
        "independence": snapshot["independence"],
        "plans": plans,
    }
    return result


def sign_batch(conn, request_key, actor):
    # Signing is serialised so a later sheet always counts earlier open orders.
    conn.execute("SELECT pg_advisory_xact_lock(9127001)")
    previous = conn.execute(
        "SELECT id, snapshot FROM replenishment_batch WHERE request_key=%s FOR UPDATE",
        (request_key,),
    ).fetchone()
    if previous is not None:
        plans = plan_from_snapshot(previous["snapshot"])
        orders = conn.execute(
            "SELECT * FROM replenishment_order WHERE batch_id=%s ORDER BY bank_layout",
            (previous["id"],),
        ).fetchall()
        return {
            "batch_id": previous["id"],
            "request_key": request_key,
            "retry": True,
            **_serialise(previous["snapshot"], plans),
            "orders": orders,
        }

    snapshot = build_snapshot(conn)
    batch = conn.execute(
        """
        INSERT INTO replenishment_batch(request_key,confidence,snapshot,signed_by)
        VALUES (%s,%s,%s,%s) RETURNING id
        """,
        (request_key, CONFIDENCE, Jsonb(snapshot), actor),
    ).fetchone()
    orders = []
    for plan in snapshot["plans"]:
        if plan["order_qty"] <= 0:
            continue
        order = conn.execute(
            """
            INSERT INTO replenishment_order(batch_id,bank_layout,needed_qty,available_qty,
                                            in_transit_qty,order_qty,outstanding_qty)
            VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING *
            """,
            (
                batch["id"],
                plan["bank_layout"],
                plan["needed_qty"],
                plan["available_qty"],
                plan["in_transit_qty"],
                plan["order_qty"],
                plan["order_qty"],
            ),
        ).fetchone()
        orders.append(order)
    return {
        "batch_id": batch["id"],
        "request_key": request_key,
        "retry": False,
        **_serialise(snapshot, snapshot["plans"]),
        "orders": orders,
    }


def list_orders(conn):
    return conn.execute(
        """
        SELECT o.*, b.request_key, b.signed_by, b.created_at
        FROM replenishment_order AS o
        JOIN replenishment_batch AS b ON b.id = o.batch_id
        ORDER BY o.id
        """
    ).fetchall()


def receive_stock(conn, order_id, serials):
    order = conn.execute(
        "SELECT * FROM replenishment_order WHERE id=%s FOR UPDATE", (order_id,)
    ).fetchone()
    if order is None:
        raise DomainError(404, "unknown replenishment order")
    quantity = len(serials)
    if quantity == 0:
        raise DomainError(422, "at least one harness serial must be received")
    if quantity > order["outstanding_qty"]:
        raise DomainError(
            409,
            f"only {order['outstanding_qty']} harness(es) remain outstanding on this order",
        )
    existing = conn.execute(
        "SELECT serial FROM spare_harness WHERE serial = ANY(%s)", (serials,)
    ).fetchall()
    if existing:
        duplicates = ", ".join(row["serial"] for row in existing)
        raise DomainError(409, f"serial already exists in stock: {duplicates}")
    for serial in serials:
        conn.execute(
            """
            INSERT INTO spare_harness(serial,bank_layout,state,replenishment_order_id)
            VALUES (%s,%s,'spare',%s)
            """,
            (serial, order["bank_layout"], order_id),
        )
    updated = conn.execute(
        """
        UPDATE replenishment_order
        SET outstanding_qty = outstanding_qty - %s,
            received_qty = received_qty + %s,
            status = CASE WHEN outstanding_qty - %s = 0 THEN 'closed' ELSE status END
        WHERE id=%s RETURNING *
        """,
        (quantity, quantity, quantity, order_id),
    ).fetchone()
    return updated
