# Test fixtures and what routine CI depends on

Routine CI (`.github/workflows/ci.yml`) uses only what is in this repository. It
checks out no other repository and needs no credential and no flight recording.

| Source | What it is |
|---|---|
| Recordings built in test code | Synthetic. `_flying_log_bytes` / `_flying_rows` (`tests/unit/test_server.py`, G3X and AXIS), `_session` / `_flight` / `_csv` (`tests/unit/test_dynon_loader.py`, SkyView), and frames built in the individual tests. Tail numbers and positions are placeholders. |
| `tests/fixtures/ecu/*.csv` | **Not synthetic.** Four short excerpts of real recordings, reduced to engine channels and phase labels with dates replaced by 2000-01-01 and no tail number, position or airport (Spec 01 Q6). Committed before this file was written; used by `tests/unit/test_cas_ecu.py`. |
| `web/src/fixtures/` | Synthetic or scrubbed; see `web/scripts/gen_cas_fixture.py`. |

Do not add fixtures derived from real recordings.

## What CI skips

Tests marked `requires_flight_logs` or `requires_golden_fixtures`
(`tests/conftest.py`) need recordings under `data/logs/` or frozen outputs under
`tests/characterization/golden/`. Both are gitignored, so those tests skip in CI.
Real-recording qualification is an Owner activity run on a machine that holds the
recordings:

```bash
python -m pytest -q -rs     # with data/logs/ populated
```

A CI pass therefore says nothing about results on real recordings.
