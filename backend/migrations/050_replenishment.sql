CREATE TABLE replenishment_batch (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    request_key text NOT NULL UNIQUE,
    confidence numeric NOT NULL CHECK (confidence > 0 AND confidence < 1),
    snapshot jsonb NOT NULL,
    signed_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE replenishment_order (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    batch_id bigint NOT NULL REFERENCES replenishment_batch(id),
    bank_layout text NOT NULL CHECK (bank_layout IN ('2x7','1x7')),
    needed_qty integer NOT NULL CHECK (needed_qty >= 0),
    available_qty integer NOT NULL CHECK (available_qty >= 0),
    in_transit_qty integer NOT NULL CHECK (in_transit_qty >= 0),
    order_qty integer NOT NULL CHECK (order_qty >= 0),
    outstanding_qty integer NOT NULL CHECK (outstanding_qty >= 0),
    received_qty integer NOT NULL DEFAULT 0 CHECK (received_qty >= 0),
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed')),
    CHECK (outstanding_qty + received_qty = order_qty),
    UNIQUE (batch_id, bank_layout)
);

CREATE INDEX open_replenishment_orders ON replenishment_order(bank_layout)
WHERE status = 'open';

ALTER TABLE spare_harness
    ADD COLUMN replenishment_order_id bigint REFERENCES replenishment_order(id);
