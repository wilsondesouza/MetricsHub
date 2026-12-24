"""Mascaramento de dados sensíveis (LGPD) — declarativo e aplicado no servidor.

Princípios:

1. **O mascaramento acontece no backend.** O dado sensível nunca sai do processo,
   então vale para a UI, para exportações e para qualquer cliente futuro.
2. **Falha segura.** Se uma regra cobre a coluna, o valor é mascarado por padrão;
   a exceção é explícita (`allow_filtering = true`).
3. **Sem oráculo.** Filtrar ou buscar por uma coluna mascarada permitiria
   reconstruir o valor por tentativa e erro (ex.: "CPF começa com 1"?). Por isso,
   por padrão, essas colunas ficam fora de filtros e da busca global.

Exemplo em ``config/config.toml``::

    [redaction]
    enabled = true

    [[redaction.rules]]
    name = "emails"
    kind = "email"
    columns = ["*email*", "*e_mail*"]

    [[redaction.rules]]
    name = "cpf"
    kind = "cpf"
    columns = ["cpf", "*cpf_*", "documento"]

    [[redaction.rules]]
    name = "segredos-em-texto"
    kind = "token"
    columns = ["notes", "observacoes"]
    value_pattern = "(?i)(token|senha)\\s*[:=]\\s*[^\\s,;]+"
"""

from __future__ import annotations

import fnmatch
import re
import unicodedata
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

MaskKind = Literal["email", "phone", "cpf", "cnpj", "name", "token", "partial", "full"]

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_MAX_PATTERN = 300

_EMAIL_RE = re.compile(r"^([^@\s]{1,64})@([^@\s]+\.[^@\s]+)$")
_DIGITS_RE = re.compile(r"\D")


class RedactionRule(BaseModel):
    """Uma regra de mascaramento."""

    name: str = Field(..., description="identificador legível, usado em logs e na UI")
    kind: MaskKind = "partial"
    # Padrões glob (case-insensitive) sobre o nome da coluna. Vazio = todas as
    # colunas (exige value_pattern, para não mascarar a tabela inteira por engano).
    columns: list[str] = Field(default_factory=list)
    # IDs de bancos onde a regra vale. Vazio = todos.
    databases: list[str] = Field(default_factory=list)
    # Regex: mascara apenas o trecho que casa (útil em colunas de texto livre).
    value_pattern: str | None = None
    # Quantidade de caracteres preservados nas pontas.
    keep_first: int | None = Field(default=None, ge=0, le=64)
    keep_last: int | None = Field(default=None, ge=0, le=64)
    replacement: str = "***"
    # Permite filtrar/ordenar/buscar pela coluna mesmo mascarada (desligado por padrão).
    allow_filtering: bool = False

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        if not _ID_RE.match(value):
            raise ValueError(f"nome de regra inválido: {value!r} (use [a-z0-9_-])")
        return value

    @field_validator("value_pattern")
    @classmethod
    def _valid_pattern(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if len(value) > _MAX_PATTERN:
            raise ValueError("value_pattern muito longo")
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"value_pattern inválido: {exc}") from exc
        return value

    @model_validator(mode="after")
    def _needs_target(self) -> RedactionRule:
        if not self.columns and not self.value_pattern:
            raise ValueError(
                f"regra {self.name!r}: defina 'columns' (globs) e/ou 'value_pattern'"
            )
        return self

    def applies_to_database(self, db_id: str) -> bool:
        return not self.databases or db_id in self.databases

    def matches_column(self, column: str) -> bool:
        if not self.columns:
            return False
        normalized = column.lower()
        return any(fnmatch.fnmatchcase(normalized, pattern.lower()) for pattern in self.columns)

    # -- máscaras ----------------------------------------------------------- #
    def mask(self, value: Any) -> Any:
        """Aplica a máscara a um valor bruto (str, int, float, None)."""
        if value is None:
            return None
        text = value if isinstance(value, str) else str(value)
        if text == "":
            return text

        kind = self.kind
        if kind == "email":
            return self._mask_email(text)
        if kind in {"phone", "cpf", "cnpj"}:
            return self._mask_digits(text, default_keep=4 if kind == "phone" else 2)
        if kind == "name":
            return self._mask_name(text)
        if kind == "token":
            return self._mask_token(text)
        if kind == "full":
            return "[redacted]"
        return self._mask_partial(text)

    def _mask_email(self, text: str) -> str:
        match = _EMAIL_RE.match(text)
        if not match:
            return self._mask_partial(text)
        local, domain = match.groups()
        keep = 1 if self.keep_first is None else self.keep_first
        visible = local[:keep]
        return f"{visible}{self.replacement}@{domain}"

    def _mask_digits(self, text: str, *, default_keep: int) -> str:
        digits = _DIGITS_RE.sub("", text)
        if not digits:
            return self.replacement
        keep = default_keep if self.keep_last is None else self.keep_last
        keep = min(keep, len(digits))
        return f"{self.replacement}{digits[-keep:]}" if keep else str(self.replacement)

    def _mask_name(self, text: str) -> str:
        words = [w for w in re.split(r"\s+", text.strip()) if w]
        if not words:
            return self.replacement
        if len(words) == 1:
            keep = 1 if self.keep_first is None else self.keep_first
            return f"{words[0][:keep]}{self.replacement}"
        initials = [f"{w[0]}." for w in words]
        return " ".join(initials)

    def _mask_token(self, text: str) -> str:
        first = 3 if self.keep_first is None else self.keep_first
        last = 4 if self.keep_last is None else self.keep_last
        if len(text) <= first + last:
            return str(self.replacement)
        return f"{text[:first]}{self.replacement}{text[-last:]}"

    def _mask_partial(self, text: str) -> str:
        first = 1 if self.keep_first is None else self.keep_first
        last = 2 if self.keep_last is None else self.keep_last
        if len(text) <= first + last:
            return str(self.replacement)
        return f"{text[:first]}{self.replacement}{text[-last:] if last else ''}"

    def mask_matches(self, text: str) -> str:
        """Aplica a máscara apenas nos trechos que casam com value_pattern."""
        if not self.value_pattern:
            return self.mask(text)  # type: ignore[return-value]
        pattern = re.compile(self.value_pattern)

        def _replace(match: re.Match[str]) -> str:
            masked = self.mask(match.group(0))
            return masked if isinstance(masked, str) else str(masked)

        return pattern.sub(_replace, text)


class RedactionSettings(BaseModel):
    enabled: bool = False
    rules: list[RedactionRule] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_names(self) -> RedactionSettings:
        names = [rule.name for rule in self.rules]
        duplicates = {name for name in names if names.count(name) > 1}
        if duplicates:
            raise ValueError(f"regras de mascaramento com nome duplicado: {sorted(duplicates)}")
        return self


class ColumnRedaction:
    """Resultado da resolução de uma coluna para uma tabela/consulta."""

    __slots__ = ("rule",)

    def __init__(self, rule: RedactionRule) -> None:
        self.rule = rule


class RedactionPolicy:
    """Resolve regras por banco/coluna e aplica máscaras em lote."""

    def __init__(self, settings: RedactionSettings, databases: list[str]) -> None:
        self._settings = settings
        self._databases = databases
        self._rules: dict[str, list[RedactionRule]] = {
            db_id: [r for r in settings.rules if r.applies_to_database(db_id)]
            for db_id in databases
        }
        # Regras que atuam no conteúdo (value_pattern) valem para colunas de texto.
        self._value_rules: dict[str, list[RedactionRule]] = {
            db_id: [r for r in rules if r.value_pattern]
            for db_id, rules in self._rules.items()
        }

    # -- introspecção ------------------------------------------------------- #
    @property
    def enabled(self) -> bool:
        return self._settings.enabled and bool(self._settings.rules)

    def configured_rules(self) -> int:
        return len(self._settings.rules)

    def rules_for(self, db_id: str) -> list[RedactionRule]:
        return self._rules.get(db_id, []) if self.enabled else []

    def rule_for_column(self, db_id: str, column: str) -> RedactionRule | None:
        """Primeira regra que cobre a coluna (ordem do config define precedência)."""
        for rule in self.rules_for(db_id):
            if rule.matches_column(column):
                return rule
        return None

    def redacted_columns(self, db_id: str, columns: list[str]) -> list[str]:
        return [column for column in columns if self.rule_for_column(db_id, column) is not None]

    def describe(self, db_id: str) -> list[dict[str, Any]]:
        """Metadados seguros para a UI (sem padrões regex nem valores)."""
        return [
            {
                "name": rule.name,
                "kind": rule.kind,
                "columns": rule.columns,
                "filterable": rule.allow_filtering,
            }
            for rule in self.rules_for(db_id)
        ]

    # -- aplicação ---------------------------------------------------------- #
    def redact_value(self, db_id: str, column: str, value: Any) -> Any:
        rule = self.rule_for_column(db_id, column)
        if rule is not None:
            return rule.mask(value)
        if isinstance(value, str):
            return self._apply_value_rules(db_id, value)
        return value

    def _apply_value_rules(self, db_id: str, text: str) -> str:
        result = text
        for rule in self._value_rules.get(db_id, []):
            result = rule.mask_matches(result)
        return result

    def redact_rows(
        self,
        db_id: str,
        columns: list[str],
        rows: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Mascara linhas (lista de dicts) e devolve as colunas afetadas."""
        if not self.enabled:
            return rows, []
        affected = self.redacted_columns(db_id, columns)
        has_value_rules = bool(self._value_rules.get(db_id))
        if not affected and not has_value_rules:
            return rows, []

        column_rules = {name: self.rule_for_column(db_id, name) for name in affected}
        value_columns = [
            name
            for name in columns
            if name not in column_rules and self._column_has_value_rule(db_id, name, rows)
        ]

        redacted: list[dict[str, Any]] = []
        for row in rows:
            patched = dict(row)
            for column, rule in column_rules.items():
                if rule is not None and column in patched:
                    patched[column] = rule.mask(patched[column])
            for column in value_columns:
                if isinstance(patched.get(column), str):
                    patched[column] = self._apply_value_rules(db_id, patched[column])
            redacted.append(patched)
        return redacted, affected

    def redact_tabular(
        self,
        db_id: str,
        columns: list[str],
        rows: list[list[Any]],
    ) -> tuple[list[list[Any]], list[str]]:
        """Mascara linhas posicionais (exportação, SQL livre)."""
        if not self.enabled:
            return rows, []
        affected = self.redacted_columns(db_id, columns)
        has_value_rules = bool(self._value_rules.get(db_id))
        if not affected and not has_value_rules:
            return rows, []

        indexes = [(i, self.rule_for_column(db_id, name)) for i, name in enumerate(columns)]
        out: list[list[Any]] = []
        for row in rows:
            patched = list(row)
            for index, rule in indexes:
                if rule is not None and index < len(patched):
                    patched[index] = rule.mask(patched[index])
                elif has_value_rules and isinstance(patched[index], str):
                    patched[index] = self._apply_value_rules(db_id, patched[index])
            out.append(patched)
        return out, affected

    def _column_has_value_rule(
        self, db_id: str, column: str, rows: list[dict[str, Any]]
    ) -> bool:
        if not self._value_rules.get(db_id):
            return False
        # Aplica regras de conteúdo apenas em colunas de texto observadas na amostra.
        for row in rows[:50]:
            if isinstance(row.get(column), str):
                return True
        return False

    # -- utilidades --------------------------------------------------------- #
    def filterable(self, db_id: str, column: str) -> bool:
        rule = self.rule_for_column(db_id, column)
        return rule is None or rule.allow_filtering

    def searchable_columns(self, db_id: str, columns: list[str]) -> list[str]:
        """Colunas que podem participar da busca global (sem oráculo)."""
        return [column for column in columns if self.filterable(db_id, column)]


def normalize(text: str) -> str:
    """Remove acentos/caixa — usado para casar nomes de coluna em fallback."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()
