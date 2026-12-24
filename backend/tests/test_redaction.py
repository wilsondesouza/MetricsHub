"""Mascaramento de dados sensíveis (LGPD) — máscaras, barreiras e vazamentos."""

from __future__ import annotations

import pytest

from metricshub.errors import BadRequest
from metricshub.redaction import RedactionPolicy, RedactionRule, RedactionSettings


# --------------------------------------------------------------------------- #
# Máscaras por tipo
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("kind", "raw", "expected"),
    [
        ("email", "joao.silva@empresa.com", "j***@empresa.com"),
        ("phone", "(21) 98765-4321", "***4321"),
        ("cpf", "123.456.789-01", "***01"),
        ("cnpj", "12.345.678/0001-99", "***99"),
        ("name", "Ana Beatriz Souza", "A. B. S."),
        ("token", "sk_live_9f8a7b6c5d4e", "sk_***5d4e"),
        ("partial", "valor-secreto", "v***to"),
        ("full", "qualquer coisa", "[redacted]"),
    ],
)
def test_mask_kinds(kind, raw, expected):
    rule = RedactionRule(name="r", kind=kind, columns=["c"])
    assert rule.mask(raw) == expected


def test_mask_preserves_none_and_empty():
    rule = RedactionRule(name="r", kind="email", columns=["c"])
    assert rule.mask(None) is None
    assert rule.mask("") == ""


def test_mask_handles_numeric_values():
    rule = RedactionRule(name="r", kind="cpf", columns=["c"])
    assert rule.mask(12345678901) == "***01"


def test_value_pattern_masks_only_the_sensitive_fragment():
    rule = RedactionRule(
        name="segredo",
        kind="token",
        value_pattern=r"(?i)(senha|token)\s*[:=]\s*\S+",
    )
    texto = "cliente relatou: senha: hunter2 e token=abc123xyz; sem mais"
    masked = rule.mask_matches(texto)
    assert "hunter2" not in masked
    assert "abc123xyz" not in masked
    assert masked.startswith("cliente relatou:")


def test_invalid_regex_is_rejected_at_config_time():
    with pytest.raises(ValueError, match="value_pattern"):
        RedactionRule(name="r", kind="token", value_pattern="(")


def test_rule_requires_target():
    with pytest.raises(ValueError, match="columns"):
        RedactionRule(name="r", kind="email")


def test_regex_rule_can_work_without_columns():
    rule = RedactionRule(name="r", kind="token", value_pattern=r"tk_[a-z0-9]+")
    assert "tk_abc123" not in rule.mask_matches("chave tk_abc123 aqui")


# --------------------------------------------------------------------------- #
# Resolução de política
# --------------------------------------------------------------------------- #
def _policy(enabled: bool = True) -> RedactionPolicy:
    rules = [
        RedactionRule(name="emails", kind="email", columns=["*email*", "*e_mail*"]),
        RedactionRule(name="cpf", kind="cpf", columns=["cpf", "documento"]),
        RedactionRule(name="nome", kind="name", columns=["full_name"]),
        RedactionRule(
            name="filtravel",
            kind="partial",
            columns=["matricula"],
            allow_filtering=True,
        ),
        RedactionRule(name="outro-db", kind="email", columns=["contato"], databases=["outro"]),
    ]
    return RedactionPolicy(RedactionSettings(enabled=enabled, rules=rules), ["test", "outro"])


def test_column_matching_is_case_insensitive_and_glob_based():
    policy = _policy()
    assert policy.rule_for_column("test", "customer_email") is not None
    assert policy.rule_for_column("test", "CUSTOMER_EMAIL") is not None
    assert policy.rule_for_column("test", "Customer_Email") is not None
    assert policy.rule_for_column("test", "total") is None


def test_rules_scoped_to_database():
    policy = _policy()
    assert policy.rule_for_column("outro", "contato") is not None
    assert policy.rule_for_column("test", "contato") is None


def test_disabled_policy_is_transparent():
    policy = _policy(enabled=False)
    assert policy.rule_for_column("test", "customer_email") is None
    rows, affected = policy.redact_rows("test", ["customer_email"], [{"customer_email": "a@b.com"}])
    assert rows == [{"customer_email": "a@b.com"}]
    assert affected == []


def test_allow_filtering_exception():
    policy = _policy()
    assert policy.filterable("test", "cpf") is False
    assert policy.filterable("test", "matricula") is True
    assert policy.filterable("test", "total") is True


def test_searchable_columns_excludes_redacted():
    policy = _policy()
    assert policy.searchable_columns("test", ["customer_email", "cpf", "total", "matricula"]) == [
        "total",
        "matricula",
    ]


def test_redact_rows_and_tabular_agree():
    policy = _policy()
    rows = [{"customer_email": "ana@example.com", "cpf": "111.222.333-44", "total": 10.5}]
    redacted, affected = policy.redact_rows("test", ["customer_email", "cpf", "total"], rows)
    assert affected == ["customer_email", "cpf"]
    assert redacted[0]["customer_email"] == "a***@example.com"
    assert redacted[0]["cpf"] == "***44"
    assert redacted[0]["total"] == 10.5

    tabular, affected_t = policy.redact_tabular(
        "test", ["customer_email", "cpf", "total"], [["ana@example.com", "111.222.333-44", 10.5]]
    )
    assert affected_t == affected
    assert tabular == [["a***@example.com", "***44", 10.5]]


def test_describe_does_not_leak_patterns():
    desc = _policy().describe("test")
    assert {item["name"] for item in desc} >= {"emails", "cpf", "nome"}
    assert all("value_pattern" not in item for item in desc)


# --------------------------------------------------------------------------- #
# Integração HTTP: o dado sensível não pode vazar por nenhuma rota
# --------------------------------------------------------------------------- #
@pytest.fixture()
def redacted_client(redaction_config_file):
    """App com mascaramento ativo em email/nome do banco de teste."""
    from metricshub import create_app

    application = create_app(redaction_config_file)
    application.config.update(TESTING=True)
    return application.test_client()


def test_rows_are_masked_and_flagged(redacted_client):
    body = redacted_client.get("/api/databases/test/tables/customers/rows?page_size=5").get_json()
    assert body["redacted"]["enabled"] is True
    assert set(body["redacted"]["columns"]) == {"email", "name"}
    column_flags = {c["name"]: c["redacted"] for c in body["columns"]}
    assert column_flags["email"] is True
    assert column_flags["name"] is True
    assert column_flags["id"] is False

    for row in body["rows"]:
        if row["email"]:
            assert row["email"].endswith("@example.com")
            assert row["email"].startswith("c")
            assert "***" in row["email"]
        assert "***" in row["name"] or row["name"].endswith(".")


def test_search_does_not_use_masked_columns(redacted_client):
    """A busca global não pode virar oráculo para descobrir o e-mail real."""
    # 'c1@example.com' existe; se a coluna fosse pesquisável, o total seria 1.
    body = redacted_client.get(
        "/api/databases/test/tables/customers/rows?search=c1@example.com"
    ).get_json()
    assert body["pagination"]["total"] == 0


def test_filter_on_masked_column_is_blocked(redacted_client):
    response = redacted_client.get(
        "/api/databases/test/tables/customers/rows?filter=email:eq:c1@example.com"
    )
    assert response.status_code == 400
    assert "mascarada" in response.get_json()["error"]["message"]


def test_sort_on_masked_column_is_blocked(redacted_client):
    response = redacted_client.get("/api/databases/test/tables/customers/rows?sort=email")
    assert response.status_code == 400
    assert "mascarada" in response.get_json()["error"]["message"]


def test_profile_shows_masked_top_values(redacted_client):
    body = redacted_client.get("/api/databases/test/tables/customers/profile").get_json()
    email_profile = next(c for c in body["columns"] if c["name"] == "email")
    assert "email" in body["redacted_columns"]
    for top in email_profile.get("top_values", []):
        assert "@example.com" in top["value"]
        assert "***" in top["value"]


def test_export_contains_no_raw_values(redacted_client):
    csv_text = redacted_client.get(
        "/api/databases/test/tables/customers/export?format=csv"
    ).get_data(as_text=True)
    assert "@example.com" in csv_text
    assert "***" in csv_text
    # Nenhum e-mail completo do dataset original
    assert "c1@example.com" not in csv_text

    json_text = redacted_client.get(
        "/api/databases/test/tables/customers/export?format=json"
    ).get_data(as_text=True)
    assert "c1@example.com" not in json_text


def test_raw_sql_results_are_masked(redacted_client):
    redacted_client.application.config["RAW_SQL_ENABLED"] = True
    response = redacted_client.post(
        "/api/sql/test/query",
        json={"sql": "SELECT email, name FROM customers LIMIT 3"},
    )
    assert response.status_code == 200
    body = response.get_json()
    assert "email" in body["redacted_columns"]
    for row in body["rows"]:
        assert "c1@example.com" not in str(row)


def test_timeline_blocks_masked_value_column(redacted_client):
    response = redacted_client.get(
        "/api/databases/test/tables/customers/timeline?value_column=email"
    )
    assert response.status_code == 400


def test_health_reports_redaction(redacted_client):
    body = redacted_client.get("/api/health").get_json()
    assert body["features"]["redaction"] is True


def test_redaction_off_returns_raw_values(client):
    """Sem regras configuradas, o comportamento anterior é preservado."""
    body = client.get("/api/databases/test/tables/customers/rows?page_size=5").get_json()
    assert body["redacted"]["enabled"] is False
    assert any(row["email"] == "c1@example.com" for row in body["rows"])


def test_bad_request_type_is_still_bad_request():
    with pytest.raises(BadRequest):
        raise BadRequest("filtro mascarado")
