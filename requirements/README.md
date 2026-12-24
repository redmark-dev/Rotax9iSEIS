# Locked Python environments

Exact versions with distribution hashes, for Python `3.12.16` (`.python-version`). The
locks are universal: one file serves macOS (arm64, x86_64), Linux and Windows, with
platform markers. `pyproject.toml` keeps the version ranges; these files say what is
actually installed and tested.

| Lock | Input | Contents |
| --- | --- | --- |
| `build.lock` | `build.in` | pip, setuptools, wheel. Install first |
| `runtime.lock` | `runtime.in` | the engine alone |
| `research.lock` | `research.in` | runtime plus the `investigations` extra |
| `dev.lock` | `dev.in` | research plus pytest and jsonschema |
| `browser.lock` | `browser.in` | Playwright, for the runs under `spike/` |
| `packaging.lock` | `packaging.in` | PyInstaller and hooks (desktop work, not used yet) |

## A clean development environment

From the repository root, with Python 3.12.16:

```bash
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install --require-hashes -r requirements/build.lock
python -m pip install --require-hashes -r requirements/dev.lock
python -m pip install --no-deps --no-build-isolation -e .
python -m pip check
```

The web UI needs Node.js 24.24.0 (`.nvmrc`) and the npm that ships with it:

```bash
cd web && npm ci
```

## Changing a version

Edit the `.in` file, then recompile with [uv](https://docs.astral.sh/uv/), in this order so
that the files stay consistent:

```bash
cd requirements
C="uv pip compile --universal --python-version 3.12 --generate-hashes --no-header"
$C build.in -o build.lock
$C dev.in -o dev.lock
$C research.in -c dev.lock -o research.lock
$C runtime.in -c dev.lock -o runtime.lock
$C browser.in -c dev.lock -o browser.lock
$C packaging.in -c dev.lock -c build.lock -o packaging.lock
```

A new pandas or NumPy can change analysis results: compare stored analyses before and
after, and against the browser engine (Pyodide has its own, older versions), before
accepting it.

## Qualifying macOS 14

pip picks the newest wheel the building machine can run. To check the locks against the
macOS 14 target from any machine:

```bash
python -m pip download --require-hashes --no-deps --only-binary=:all: \
  --platform macosx_14_0_arm64 --python-version 3.12.16 --implementation cp --abi cp312 \
  -d /tmp/wheels -r requirements/dev.lock
```
