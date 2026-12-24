"""Endpoints de tabelas, filtros, paginação e comportamento anti-injeção."""

import pytest


def test_schema_reports_type_indexes_and_foreign_keys(client):
    body = client.get("/api/databases/test/tables/orders").get_json()
    assert body["type"] == "table"
    assert [c["name"] for c in body["columns"]] == [
        "id",
        "customer_id",
        "status",
        "total",
        "created_at",
    ]
    assert body["columns"][0]["primary_key"] is True
    assert body["indexes"][0]["name"] == "idx_orders_status"
    assert body["foreign_keys"][0]["table"] == "customers"


def test_view_is_labelled(client):
    body = client.get("/api/databases/test/tables/v_totals").get_json()
    assert body["type"] == "view"


def test_pagination_bounds_and_metadata(client):
    body = client.get("/api/databases/test/tables/orders/rows?page=3&page_size=20").get_json()
    assert body["pagination"] == {
        "page": 3,
        "page_size": 20,
        "total": 120,
        "pages": 6,
        "has_next": True,
        "has_prev": True,
    }
    assert len(body["rows"]) == 20


def test_page_size_is_capped_by_config(client):
    body = client.get("/api/databases/test/tables/orders/rows?page_size=9999").get_json()
    assert body["pagination"]["page_size"] == 100


def test_sorting(client):
    body = client.get(
        "/api/databases/test/tables/orders/rows?sort=total&order=desc&page_size=3"
    ).get_json()
    totals = [row["total"] for row in body["rows"]]
    assert totals == sorted(totals, reverse=True)


def test_invalid_sort_column_is_rejected(client):
    response = client.get("/api/databases/test/tables/orders/rows?sort=id;DROP TABLE orders")
    assert response.status_code == 404
    assert response.get_json()["error"]["code"] == "column_not_found"
    # a tabela continua intacta
    assert client.get("/api/databases/test/tables/orders/rows").status_code == 200


def test_filter_and_search_are_parameterized(client):
    body = client.get(
        "/api/databases/test/tables/orders/rows?filter=status:eq:paid&page_size=100"
    ).get_json()
    assert {row["status"] for row in body["rows"]} == {"paid"}

    # Tentativa de injeção via valor do filtro não altera a consulta
    injected = client.get(
        "/api/databases/test/tables/orders/rows"
        "?filter=status:eq:paid' OR '1'='1&page_size=100"
    ).get_json()
    assert injected["pagination"]["total"] == 0


def test_like_wildcards_are_escaped(client):
    body = client.get("/api/databases/test/tables/orders/rows?search=%25").get_json()
    assert body["pagination"]["total"] == 0


def test_search_across_columns(client):
    body = client.get("/api/databases/test/tables/customers/rows?search=Cliente%201").get_json()
    assert body["pagination"]["total"] >= 1


def test_unknown_operator_and_column(client):
    assert (
        client.get("/api/databases/test/tables/orders/rows?filter=status:hack:1").status_code == 400
    )
    assert (
        client.get("/api/databases/test/tables/orders/rows?filter=id:eq:1&filter=nao:eq:1").status_code
        == 404
    )


def test_invalid_page_values(client):
    assert client.get("/api/databases/test/tables/orders/rows?page=abc").status_code == 400
    assert client.get("/api/databases/test/tables/orders/rows?page=0").status_code == 400


def test_blob_is_serialized_not_crashing(client):
    body = client.get("/api/databases/test/tables/blobs/rows").get_json()
    cell = body["rows"][0]["payload"]
    assert cell["__type"] == "blob"
    assert cell["size"] == 11
    assert cell["preview"].startswith("000102")


def test_profile_detects_numeric_and_datetime(client):
    body = client.get("/api/databases/test/tables/orders/profile").get_json()
    assert body["datetime_column"] == "created_at"
    total = next(c for c in body["columns"] if c["name"] == "total")
    assert total["kind"] == "number"
    assert total["min"] and total["max"] and total["max"] > total["min"]
    assert len(total["histogram"]) > 1
    created = next(c for c in body["columns"] if c["name"] == "created_at")
    assert created["is_datetime"] is True
    assert "top_values" not in created


def test_timeline_aggregates_by_day(client):
    body = client.get(
        "/api/databases/test/tables/orders/timeline?value_column=total&agg=sum&limit=10"
    ).get_json()
    assert body["time_column"] == "created_at"
    assert body["points"]
    assert all(point["value"] is not None for point in body["points"])


def test_timeline_requires_column(client):
    assert client.get("/api/databases/test/tables/orders/timeline").status_code == 400
    assert (
        client.get("/api/databases/test/tables/orders/timeline?value_column=nope").status_code == 400
    )


@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_export_streams_rows(client, fmt):
    response = client.get(f"/api/databases/test/tables/orders/export?format={fmt}")
    assert response.status_code == 200
    assert "attachment" in response.headers["Content-Disposition"]
    payload = response.get_data(as_text=True)
    assert "created_at" in payload


def test_export_respects_max_rows(client):
    """max_export_rows=1000 no config de teste; 120 linhas passam, mas
    reduzimos temporariamente o limite para validar a barreira."""
    app = client.application
    app.extensions["metricshub.export_service"]._settings.security.max_export_rows = 10
    response = client.get("/api/databases/test/tables/orders/export?format=csv")
    assert response.status_code == 413
    app.extensions["metricshub.export_service"]._settings.security.max_export_rows = 1000


def test_export_unsupported_format(client):
    assert client.get("/api/databases/test/tables/orders/export?format=xlsx").status_code == 400
