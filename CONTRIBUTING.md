# Contributing

## Local Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/ruff check .
.venv/bin/pytest -v
```

## Design Rules

- Keep `agent/steamos_agentd.py` strictly single-file Python standard library (`tests/test_protocol.py::test_agentd_uses_strictly_stdlib_imports` enforces zero third-party imports).
- All unit and integration tests must run offline without a physical handheld (`pytest` runs with `filterwarnings = ["error"]`).
- Hardware end-to-end tests belong behind `@pytest.mark.e2e` (`STEAMOS_MCP_HOST=steamos .venv/bin/pytest --e2e -v`).
- Never commit personal hostnames, IP addresses, Steam account IDs, API keys or game dumps/saves.
