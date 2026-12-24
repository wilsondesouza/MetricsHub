# Política de Segurança — MetricsHub

O MetricsHub expõe dados de bancos SQLite e, por isso, trata-se de uma aplicação
de alto impacto se exposta indevidamente. Esta política resume o modelo de
ameaças considerado, os controles implementados e o que **você** precisa fazer ao
implantar.

## Modelo de ameaça (resumo)

| Ativo | Risco principal | Controle |
|---|---|---|
| Arquivos `.db` | leitura indevida, path traversal, escrita acidental | conexão `mode=ro`, `PRAGMA query_only`, autorizador SQLite, registry por ID (nunca por caminho), volume `:ro` no container |
| Metadados e dados | SQL injection via tabela/coluna/ordenação/filtros | identificadores validados contra o schema e sempre citados; valores 100% parametrizados |
| API | varredura/abuso automatizado | rate limit por IP, timeout por consulta, limites de página/exportação, envelope de erro sem stack trace |
| Interface | XSS, clickjacking, vazamento de token | React (escape por padrão, sem `dangerouslySetInnerHTML`), CSP sem `unsafe-inline` para scripts, `X-Frame-Options` configurável, token em header (nunca em URL) |
| Container | escalonamento de privilégios | usuário não-root, `cap_drop: ALL`, `no-new-privileges`, rootfs `read_only` |
| Dependências | bibliotecas vulneráveis | versões mínimas fixadas, CI com build limpo |

## Modos de autenticação

| `auth_mode` | Quem acessa | Uso recomendado |
|---|---|---|
| `loopback` | somente `127.0.0.1`/`::1` | máquina local, uso individual |
| `local` (padrão) | loopback + redes privadas (RFC1918/link-local) | LAN confiável, previews de sandbox |
| `token` | qualquer origem com `Authorization: Bearer` / `X-API-Token` | exposição via proxy reverso |
| `none` | todos, sem autenticação | **apenas** desenvolvimento isolado; emite aviso no log |

Gere o token com:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

e exporte em `METRICHUB_API_TOKEN`. Para rotacionar, basta reiniciar o processo:
o token é lido a cada requisição.

## Se você habilitar o editor SQL

`METRICHUB_ALLOW_RAW_SQL=1` libera `SELECT`/`WITH`/`EXPLAIN` arbitrários. Ainda
que existam três camadas de defesa (parsing, conexão read-only e autorizador),
trate como recurso administrativo:

- mantenha `auth_mode=token`;
- execute atrás de autenticação de rede (VPN, `auth_basic` no proxy);
- considere um usuário/banco dedicado, com views que exponham apenas o necessário.

## Recomendações de implantação

1. **TLS obrigatório** — termine HTTPS no proxy reverso (Caddy, Nginx, Traefik).
2. **Nunca sirva bancos graváveis** — monte `sample_data`/dados como `:ro`.
3. **Defina `allow_embedding = false`** se a aplicação for pública (ativa
   `frame-ancestors 'none'`).
4. **Restrinja CORS** — deixe `security.cors_origins` vazio quando usar o proxy
   do mesmo host.
5. **Colete logs** — o header `X-Request-ID` aparece nas respostas de erro e nos
   logs do servidor, facilitando correlação.
6. **Limite a exportação** — `security.max_export_rows` evita exfiltração em massa.

## Relato de vulnerabilidades

Abra uma issue privada ou envie e-mail ao mantenedor do repositório com:
descrição, passos de reprodução, versão e impacto estimado. Não abra issues
públicas para falhas exploráveis.
