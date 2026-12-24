"""Fixtures de teste: app isolado com bancos temporários."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from metricshub import create_app  # noqa: E402


def _seed(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE customers (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT
        );
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY,
            customer_id INTEGER REFERENCES customers(id),
            status TEXT NOT NULL,
            total REAL,
            created_at TEXT
        );
        CREATE TABLE blobs (id INTEGER PRIMARY KEY, payload BLOB);
        CREATE INDEX idx_orders_status ON orders(status);
        CREATE VIEW v_totals AS SELECT status, SUM(total) AS total FROM orders GROUP BY status;
        """
    )
    conn.executemany(
        "INSERT INTO customers VALUES (?,?,?)",
        [(i, f"Cliente {i}", f"c{i}@example.com" if i % 5 else None) for i in range(1, 26)],
    )
    rows = []
    for i in range(1, 121):
        status = ["paid", "pending", "delivered", "cancelled"][i % 4]
        rows.append((i, (i % 25) + 1, status, round(10.5 * i, 2), f"2026-{1 + i % 9:02d}-{1 + i % 27:02d}T10:00:00Z"))
    conn.executemany("INSERT INTO orders VALUES (?,?,?,?,?)", rows)
    conn.execute("INSERT INTO blobs VALUES (1, ?)", (b"\x00\x01\x02snapshot",))
    conn.commit()
    conn.close()


@pytest.fixture()
def config_file(tmp_path: Path) -> Path:
    db_path = tmp_path / "test.db"
    _seed(db_path)
    config = tmp_path / "config.toml"
    config.write_text(
        f"""
[server]
debug = false

[security]
auth_mode = "loopback"
allow_downloads = true
max_export_rows = 1000

[database]
read_only = true
query_timeout_ms = 2000
confidence = 0.5

[pagination]
default_page_size = 20
max_page_size = 100

[[databases]]
id = "test"
name = "TestDB"
description = "banco de teste"
path = "{db_path.as_posix()}"

[[databases]]
id = "missing"
name = "MissingDB"
path = "{tmp_path.as_posix()}/nao_existe.db"

[[metrics.sources]]
id = "orders"
database = "test"
table = "orders"
timestamp_column = "created_at"
title = "Pedidos"

[[metrics.sources.series]]
key = "total"
column = "total"
label = "Total"
unit = "R$"
max = 2000
warn_at = 1200
crit_at = 1800
""",
        encoding="utf-8",
    )
    return config


@pytest.fixture()
def redaction_config_file(config_file: Path) -> Path:
    """Mesmo banco do config_file (já semeado), com mascaramento ativo."""
    db_path = config_file.parent / "test.db"
    config = config_file.parent / "config_redaction.toml"
    config.write_text(
        f"""
[security]
auth_mode = "loopback"

[database]
read_only = true
query_timeout_ms = 2000

[pagination]
default_page_size = 20
max_page_size = 100

[[databases]]
id = "test"
name = "TestDB"
path = "{db_path.as_posix()}"

[redaction]
enabled = true

[[redaction.rules]]
name = "emails"
kind = "email"
columns = ["email"]

[[redaction.rules]]
name = "nomes"
kind = "name"
columns = ["name"]
""",
        encoding="utf-8",
    )
    return config


@pytest.fixture()
def app(config_file: Path):
    application = create_app(config_file)
    application.config.update(TESTING=True, CONFIG_PATH=str(config_file))
    return application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def db_path(config_file: Path) -> Path:
    return config_file.parent / "test.db"
