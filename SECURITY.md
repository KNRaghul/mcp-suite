# Security Policy

## Supported versions

| Version | Supported |
|---|---|
| 0.3.x | ✅ |
| < 0.3 | ❌ |

## Reporting a vulnerability

**Please do not open a public issue for security problems.**

Report privately through GitHub:
**[Report a vulnerability](https://github.com/KNRaghul/mcp-suite/security/advisories/new)**
(the *Security* tab, then *Report a vulnerability*).

Please include:

* the affected server (`auto_healer`, `privacy_handoff`, `local_batch`, `sql_guard`, or `shared`) and version,
* steps to reproduce, or a proof of concept,
* the impact you expect (for example, a cloud-mode redaction bypass, or auth bypass over HTTP).

You can expect an acknowledgement within **5 working days** and a fix or mitigation plan
within **30 days** for confirmed issues. We will credit you in the release notes unless you
ask us not to.

## What counts as a vulnerability here

High-priority classes for this project:

* **Redaction bypass in `privacy_handoff` cloud mode**: any way for a registered
  `local_only` value, or an auto-upgraded value, to reach a cloud-mode response.
* **Token resolution exposure**: `resolve_token` reachable in cloud mode, or local mode
  reachable over HTTP without auth when bound to a non-loopback host.
* **HTTP auth bypass** of `--auth-token` / `MCP_AUTH_TOKEN`.
* **Path traversal** in `local_batch` (`batch_id` and artifact paths).
* **stdout pollution** that corrupts the stdio JSON-RPC stream.
* **Encryption at rest weaknesses** (`HANDOFF_KEY`): plaintext reaching disk, or a key misuse,
  including during `mcp-handoff-keytool rotate|encrypt`.
* **Write or escape through `sql_guard`**: any statement that changes the database, reads
  files, loads code, or reaches another database despite the parser check and the read-only
  connection.
* **Audit leaks**: a data value reaching the `privacy_handoff` audit log or the
  `sql_guard` query audit (both are meant to hold metadata only).

## Hardening notes for operators

* Keep the default `127.0.0.1` bind, or set `MCP_AUTH_TOKEN` (and use TLS through a reverse
  proxy) before exposing any server on a network.
* Set `HANDOFF_KEY` to encrypt `handoff.db` at rest. Keep the key in a secret manager, not in
  shell history or argv.
* The secret scan in `privacy_handoff` is a safety net, not a guarantee. Register known
  sensitive values explicitly as `local_only`.
* Run `privacy_handoff --mode local` only on machines you trust with the plaintext.
* Point `sql_guard` at a database user that only has `SELECT` grants (PostgreSQL/MySQL), or a
  read-only copy of the file. Its redaction is best effort; use views or column grants to
  keep truly sensitive columns out of reach.
