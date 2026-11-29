import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

TEST_DSN = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql://hexin@/hexin_test?host=/tmp/pgwork&port=15432",
)

os.environ.setdefault("DATABASE_URL", TEST_DSN)
os.environ.setdefault("REDIS_URL", "redis://localhost:6399/0")
os.environ.setdefault("PROJECT_ID", "hexin-test")
os.environ.setdefault("JWT_SECRET", "test-secret-test-secret-test-secret-1234")

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402

MIGRATIONS = BACKEND / "migrations"


def reset_schema(conn):
    conn.execute("DROP SCHEMA public CASCADE")
    conn.execute("CREATE SCHEMA public")
    for path in sorted(MIGRATIONS.glob("*.sql")):
        conn.execute(path.read_text())


def connect():
    return psycopg.connect(TEST_DSN, row_factory=dict_row)


def seed_base(conn):
    conn.execute(
        "INSERT INTO lamp_pattern(name,expected_mask,current_target_ma) VALUES "
        "('blank',0,0),('left-bank',127,280),('all-on',16383,562)"
    )
    conn.execute(
        "INSERT INTO field_meter(code,station,verified) VALUES ('MTR-N7','bench',true)"
    )
    conn.execute(
        "INSERT INTO display_board(code,label,layout,harness_revision,release_state,settle_limit_ms) "
        "VALUES ('B-1','board one','2x7',1,'check_due',18),"
        "('B-2','board two','2x7',1,'check_due',18),"
        "('B-3','board three','2x7',1,'check_due',18),"
        "('B-4','board four','2x7',2,'check_due',18)"
    )
    conn.execute(
        "INSERT INTO spare_harness(serial,bank_layout,state) VALUES "
        "('S-A1','2x7','spare'),('S-A2','2x7','reserved'),('S-B1','1x7','spare')"
    )


def add_sweep_diagnosis(
    conn,
    board,
    *,
    revision,
    sample_revision,
    probability,
    sweep_revision=None,
    diag_sample=None,
    purpose="diagnosis",
):
    sweep_revision = revision if sweep_revision is None else sweep_revision
    diag_sample = sample_revision if diag_sample is None else diag_sample
    sweep = conn.execute(
        "INSERT INTO lamp_sweep(board_code,harness_revision,meter_code,operator_name,purpose,"
        "sample_revision) VALUES (%s,%s,'MTR-N7','op',%s,%s) RETURNING id",
        (board, sweep_revision, purpose, sample_revision),
    ).fetchone()
    metrics = {"probabilities": {"mapping_shift": probability}}
    diagnosis = conn.execute(
        "INSERT INTO wire_diagnosis(sweep_id,sample_revision,label,metrics,features) "
        "VALUES (%s,%s,'mapping_shift',%s,'{}'::jsonb) RETURNING id",
        (sweep["id"], diag_sample, Jsonb(metrics)),
    ).fetchone()
    return sweep["id"], diagnosis["id"]
