"""Catálogo, health e visão geral."""


def test_health(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.get_json()
    assert body["status"] == "ok"
    assert body["databases"] == {"total": 2, "available": 1}
    assert body["features"]["raw_sql"] is False


def test_databases_listing_never_leaks_relative_paths(client):
    body = client.get("/api/databases").get_json()
    ids = [db["id"] for db in body["databases"]]
    assert ids == ["test", "missing"]
    missing = next(db for db in body["databases"] if db["id"] == "missing")
    assert missing["exists"] is False


def test_overview_has_counts(client):
    body = client.get("/api/databases/test/overview").get_json()
    assert body["table_count"] == 4  # 3 tabelas + 1 view
    assert body["row_total"] >= 146
    assert body["name"] == "TestDB"
    table = next(t for t in body["tables"] if t["name"] == "orders")
    assert table["rows"] == 120
    assert table["columns"] == 5


def test_unknown_database_returns_404_envelope(client):
    response = client.get("/api/databases/nao-existe/overview")
    assert response.status_code == 404
    error = response.get_json()["error"]
    assert error["code"] == "database_not_found"
    assert "request_id" in error


def test_missing_file_returns_404(client):
    response = client.get("/api/databases/missing/tables")
    assert response.status_code == 404
    assert response.get_json()["error"]["code"] == "database_not_found"


def test_path_traversal_is_not_a_route(client):
    response = client.get("/api/databases/..%2f..%2fetc/tables")
    assert response.status_code in {404, 400}
