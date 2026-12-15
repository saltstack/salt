---
title: "Using Claude with This Repository"
version: 1
generated: "2025-11-01T00:00:00Z"
repo: "pluggable-namespace"
monorepo: false
primary_languages: ["Python"]
ci_systems: ["GitLab CI"]
---

# Purpose

This document provides a comprehensive, read-only analysis of the `pluggable-namespace` repository structure, development workflows, CI/CD pipelines, and operational commands. It is intended to help Claude AI assistants and developers understand how this project is organized and operated **without executing any commands or modifying files**. All information is derived from configuration files, documentation, and code inspection.

**Scope:** Information gathering, command discovery, and workflow documentation.  
**Non-goals:** Code execution, file modification, or environment changes.

# Repository Overview

**pluggable-namespace** is a Python framework for building modular, plugin-oriented applications using dynamic namespaces. It enables developers to construct applications from interchangeable, pluggable components that can be dynamically loaded and extended at runtime.

## Languages & Frameworks

- **Primary Language:** Python 3.11+ (from `pyproject.toml` line 19: `requires-python = ">=3.11"`)
- **Build System:** setuptools with optional Cython compilation (from `pyproject.toml` lines 1-3)
- **Testing Framework:** pytest with pytest-asyncio (from `pyproject.toml` lines 38-42)
- **Package Manager:** pip/setuptools with extras (from `setup.py` and `requirement/*.txt`)

## Core Technologies

- **Cython:** Optional compilation of performance-critical modules (`_contract.py`, `_data.py`, `_hub.py`) (from `setup.py` lines 26-31)
- **Async/Await:** Heavy use of asyncio for asynchronous operations (from `src/pns/shim.py`, `src/hub/__main__.py`)
- **Dynamic Module Loading:** Runtime plugin discovery and loading (from `src/pns/mod.py`, `src/pns/hub.py`)
- **YAML Configuration:** Declarative configuration via `config.yaml` files (from `README.rst` lines 38-77)

## Repository Structure

| Path | Kind | Description |
|------|------|-------------|
| `src/pns/` | lib | Core pluggable-namespace library (Hub, Sub, contracts, data structures) |
| `src/hub/` | cli | Command-line interface application with interactive console |
| `src/_config/` | lib | Configuration loading and CLI argument parsing subsystem |
| `src/_log/` | lib | Logging subsystem with multiple backends (console, file, noop, test) |
| `src/_pop/` | lib | Plugin-oriented programming utilities (sub management, file operations) |
| `src/_rend/` | lib | Rendering subsystem (YAML, JSON, TOML, Jinja2, YTE templates) |
| `src/_seed/` | lib | Project scaffolding/templating subsystem using copier |
| `src/_patt/` | lib | Pattern matching utilities |
| `test/` | test | Comprehensive test suite (unit, integration, functional, regression) |
| `requirement/` | config | Optional dependency groups (console, rend, seed, test) |

## Package/Module Table

| name | kind | path | entrypoint | port | notes |
|------|------|------|------------|------|-------|
| pns | lib | src/pns/ | pns.shim.loaded_hub() | - | Core namespace/hub framework |
| hub | cli | src/hub/ | hub.__main__:main | - | CLI entry point (from pyproject.toml line 29) |
| _config | lib | src/_config/ | - | - | Configuration and CLI parsing |
| _log | lib | src/_log/ | - | - | Logging subsystem |
| _pop | lib | src/_pop/ | - | - | POP utilities (sub.add, file operations) |
| _rend | lib | src/_rend/ | - | - | Template rendering (YAML/JSON/Jinja2) |
| _seed | lib | src/_seed/ | - | - | Project scaffolding via copier |
| _patt | lib | src/_patt/ | - | - | Pattern matching utilities |

# How the Project Is Intended to Be Used

## Target Users

**Application Developers** building modular, extensible Python applications that need:
- Dynamic plugin loading without restart
- Namespace-based component organization
- Configuration-driven architecture
- Async-first design patterns

## Primary Workflows

### 1. Installing as a Library
From PyPI (from `README.rst` lines 15-19):
```bash
pip3 install pluggable-namespace
```

With optional features:
```bash
pip install pluggable-namespace[full]    # All extras
pip install pluggable-namespace[console] # Interactive console support
pip install pluggable-namespace[rend]    # Rendering subsystem
pip install pluggable-namespace[seed]    # Project scaffolding
pip install pluggable-namespace[test]    # Testing dependencies
```

### 2. Using in Code
Basic usage pattern (from `README.rst` lines 21-36):
```python
import pns.shim
import asyncio

async def main():
    hub = await pns.shim.loaded_hub()
    await hub.my_sub.init.cli()

if __name__ == "__main__":
    asyncio.run(main())
```

### 3. CLI Usage
The `hub` command provides direct access to any namespace (from `src/hub/README.rst`):
```bash
hub my_sub.init.cli                    # Call a specific function
hub --cli=my_app my_sub.init.cli       # Use specific CLI namespace
hub pop.test.func arg1 --kwarg1=value  # Pass arguments
hub -i                                 # Interactive async console
hub _nest                              # Inspect loaded subsystems
hub OPT                                # View configuration
```

### 4. Extending with Plugins
**Locally** (from `README.rst` lines 86-106):
- Add directory to PYTHONPATH
- Create `config.yaml` defining dynamic namespaces (`dyne`)
- Python files in specified directories are auto-loaded onto the hub

**Via PyPI** (from `README.rst` lines 109-119):
```bash
hub seed.init.cli /path/to/project_root name=my_project
```

## Configuration System

Configuration is declarative via `config.yaml` files (from `README.rst` lines 38-81):
- **config:** Default values for options
- **cli_config:** CLI argument definitions (help, subcommands, groups)
- **subcommands:** Exposed CLI subcommands
- **dyne:** Dynamic namespace mappings (namespace → directories)
- **import:** Python imports added to `hub.lib`

Configuration files are discovered via `sys.path` and merged in order.

## Deployment Posture

- **Library Distribution:** Published to PyPI as `pluggable-namespace`
- **Wheel Building:** Uses `cibuildwheel` for cross-platform binary wheels (from `.gitlab-ci.yml` lines 21-39)
- **Optional Compilation:** Cython extensions are optional; falls back to pure Python (from `setup.py` lines 7-10)

# Local Development Runbook (Proposed; **Do Not Execute Here**)

## Toolchains & Runtimes

### Required Versions
- **Python:** 3.11 or 3.12 (from `pyproject.toml` lines 13-14, classifiers)
- **Cython:** Required for building extensions (from `pyproject.toml` line 2)
- **setuptools, wheel:** Build dependencies (from `pyproject.toml` line 2)

### CI Environment
- **GitLab CI Image:** `python:3.11` (from `.gitlab-ci.yml` line 7)
- **Docker for Wheel Building:** `docker:latest` with `docker:dind` service (from `.gitlab-ci.yml` lines 23-27)

**Note:** No `.python-version`, `.tool-versions`, or similar version-pinning files found in repository.

## Setup / Bootstrap (discovered commands)

### Development Installation
From CI test stage (`.gitlab-ci.yml` line 18):
```bash
pip install pytest .[full]
```

This installs:
- The package in editable mode (implied by `.` reference)
- All optional dependencies via `[full]` extra (from `setup.py` lines 14-22)
- pytest for testing

### Pre-commit Hooks Installation
From CI lint stage (`.gitlab-ci.yml` line 12):
```bash
pip install pre-commit
```

**Verification hint:** Check if `pre-commit install` is needed for local git hooks.

## Build (discovered commands)

### Source Distribution Build
Standard setuptools build (inferred from `pyproject.toml` build-backend):
```bash
python -m build
```

### Wheel Building with Cython
From CI build stage (`.gitlab-ci.yml` lines 29-33):
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install cibuildwheel
cibuildwheel --output-dir dist
```

**Note:** `cibuildwheel` builds wheels for multiple platforms/Python versions. Configuration for `cibuildwheel` not found in repository; likely uses defaults.

### Manual Cython Compilation
From `setup.py` lines 26-31, Cython extensions are built automatically if Cython is available:
- `pns._ccontract` (from `src/pns/_contract.py`)
- `pns._cdata` (from `src/pns/_data.py`)
- `pns._chub` (from `src/pns/_hub.py`)

**Verification hint:** Run `python setup.py build_ext --inplace` to build Cython extensions in-place.

## Test (discovered commands)

### Running Tests
From CI test stage (`.gitlab-ci.yml` line 19):
```bash
pytest
```

### Pytest Configuration
From `pyproject.toml` lines 38-42:
```toml
[tool.pytest.ini_options]
testpaths = "test"
addopts = "--tb native --full-trace --color=yes -vv"
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "function"
```

**Test execution details:**
- **Test directory:** `test/` (from `testpaths`)
- **Verbosity:** Very verbose (`-vv`)
- **Traceback style:** Native Python tracebacks (`--tb native`)
- **Async support:** Automatic async test detection (`asyncio_mode = "auto"`)
- **Full trace:** Complete traceback on failures (`--full-trace`)

### Test Structure
From filesystem inspection:
```
test/
├── cli/          # CLI interface tests
├── patt/         # Pattern matching tests
├── pns/          # Core PNS tests
│   ├── unit/           # Unit tests (contract, sigs)
│   ├── integration/    # Integration tests (hub, contracted access)
│   ├── func/           # Functional tests (basic, config, log, ref, coro)
│   └── regression/     # Regression tests (contract masking)
├── rend/         # Rendering subsystem tests
│   ├── unit/           # Unit tests
│   └── integration/    # Integration tests (jinja, yaml, json, toml, yte, sls)
└── seed/         # Seed/scaffolding tests
```

### Test Fixtures
Common fixtures from `test/pns/conftest.py` and `test/cli/conftest.py`:
- **hub:** Minimal or fully-loaded hub instance
- **tpath:** Temporary test paths added to `sys.path`
- **temp_mod_dir:** Temporary module directory for dynamic loading tests

**Verification hint:** Run `pytest test/pns/func/test_basic.py -v` to verify basic functionality tests.

## Lint & Format (discovered commands)

### Pre-commit Hooks
From CI lint stage (`.gitlab-ci.yml` line 13):
```bash
pre-commit run -av
```

Flags:
- `-a` / `--all-files`: Run on all files, not just staged
- `-v` / `--verbose`: Verbose output

### Pre-commit Configuration
From `.pre-commit-config.yaml`, hooks include:

#### Code Quality Checks (lines 4-31)
- **check-merge-conflict:** Detect merge conflict markers
- **trailing-whitespace:** Trim trailing whitespace (preserves markdown line breaks)
- **mixed-line-ending:** Enforce LF line endings (`--fix=lf`)
- **fix-byte-order-marker:** Remove UTF-8 BOM
- **end-of-file-fixer:** Ensure single newline at EOF
- **check-ast:** Validate Python syntax
- **check-yaml:** Validate YAML syntax
- **check-json:** Validate JSON syntax

#### Formatting (lines 33-60)
- **pyupgrade** (v3.19.1): Modernize Python syntax to 3.11+ (`--py311-plus`)
- **prettier** (v4.0.0-alpha.8): Format YAML and TOML files
- **rstcheck** (v6.2.4): Validate reStructuredText files (`--report-level=warning`)
- **black** (24.10.0): Python code formatting (Python 3.11)

#### Security (lines 63-75)
- **bandit** (1.8.2): Security linter (`--silent -lll`, excludes `tests/`)

#### Release (lines 78-82)
- **validate-pyproject** (v0.23): Validate `pyproject.toml` structure

### Manual Formatting Commands
**Inferred from pre-commit hooks:**
```bash
# Format Python code
black src/ test/

# Upgrade Python syntax
pyupgrade --py311-plus src/**/*.py test/**/*.py

# Format YAML/TOML
prettier --write "**/*.{yaml,yml,toml}"

# Check reStructuredText
rstcheck --report-level=warning README.rst src/**/*.rst

# Security scan
bandit -r src/ --silent -lll
```

### Cython Linting
From `pyproject.toml` lines 44-45:
```toml
[tool.cython-lint]
max-line-length = 120
```

**Verification hint:** Run `cython-lint src/pns/_*.py` if cython-lint is installed.

## Run / Debug (discovered commands)

### Running the Hub CLI
From `pyproject.toml` line 29 and `src/hub/README.rst`:
```bash
# Via installed script
hub [options] <ref> [args...]

# Via module
python -m hub [options] <ref> [args...]

# Via Python
python src/hub/__main__.py [options] <ref> [args...]
```

### CLI Options
From `src/hub/config.yaml` lines 3-37:
- `--cli=<namespace>`: Specify authoritative CLI namespace
- `--history-file=<path>`: History file location (default: `~/.pns/.history`)
- `-i` / `--interactive`: Start interactive async console
- `--output=<format>`: Output format (from rend subsystem, default: yaml)
- `--monitor`: Enable aiomonitor for async task tracking (requires `aiomonitor`)
- `--init=<ref>`: Hub refs to call before starting main CLI (can be repeated)

### Environment Variables
From `src/_config/config.yaml` and `src/_log/config.yaml`:
- `PNS_CONFIG`: Path to config file (default: `~/.pns/config.yaml`)
- `PNS_LOG_LEVEL`: Log level (quiet/info/warning/debug/error, default: warning)
- `PNS_LOG_FILE`: Log file location (default: `~/.pns/pns.log`)
- `PNS_LOG_FMT`: Log format string
- `PNS_LOG_DATEFMT`: Date format for logs (default: `%H:%M:%S`)
- `PNS_DEBUG`: Enable debug mode (affects Cython vs pure Python imports)

### Debug Mode
From `src/pns/_debug.py` lines 20-24:
```python
DEBUG_PNS_GETATTR = os.environ.get("PNS_DEBUG", __debug__)
```

When `PNS_DEBUG` is set or running with `python -O` disabled:
- Uses pure Python implementations instead of Cython-compiled versions
- Allows stepping through namespace operations in debugger

**Verification hint:** Run with `PNS_DEBUG=1 python -m hub -i` to enable debug mode.

### Interactive Console
From `src/hub/README.rst` lines 50-55:
```bash
hub -i
# >>> await hub.lib.asyncio.sleep(0)
# >>> await hub.my_sub.my_func()
```

Provides async-aware Python REPL with pre-loaded hub instance.

### Monitoring Async Tasks
From `src/hub/__main__.py` lines 6-10, 27-29:
```bash
pip install aiomonitor
hub --monitor <ref>
```

Enables `aiomonitor` for tracking async tasks during execution.

## Package / Release (discovered commands)

### Building Wheels
From CI build stage (`.gitlab-ci.yml` lines 21-39):
```bash
# In Docker environment
apk add --no-cache python3 py3-virtualenv
python3 -m venv .venv
source .venv/bin/activate
pip install cibuildwheel
cibuildwheel --output-dir dist
```

**Artifacts:** Wheels stored in `dist/` directory (`.gitlab-ci.yml` lines 37-39)

### Publishing to PyPI
From CI release stage (`.gitlab-ci.yml` lines 41-53):
```bash
pip install twine
twine upload dist/* --non-interactive --verbose
```

**Release Triggers:**
- Commits to default branch (`$CI_COMMIT_REF_NAME == $CI_DEFAULT_BRANCH`)
- Presence of `$TWINE_PASSWORD` and `$TWINE_USERNAME` environment variables
- Git tags (`$CI_COMMIT_TAG`)

**Note:** Requires `TWINE_USERNAME` and `TWINE_PASSWORD` secrets configured in GitLab CI.

### Versioning
From `pyproject.toml` line 26:
```toml
dynamic = ["optional-dependencies", "version"]
```

Version is dynamically determined (likely from git tags via `dynamic_versioning` build requirement, line 2).

**Verification hint:** Check for setuptools-scm or similar in build dependencies.

## Docker / Compose (discovered commands)

**No Docker or docker-compose configurations found** in repository root. Docker is only used in CI for wheel building (`.gitlab-ci.yml` lines 23-27).

**Template files exist** at `src/_seed/template/plugin/.gitlab-ci.yml` and similar, suggesting generated projects may include Docker configurations.

# Continuous Integration Truth

## CI Provider: GitLab CI

Configuration file: `.gitlab-ci.yml`

## Pipeline Stages

From `.gitlab-ci.yml` lines 1-5:
```yaml
stages:
  - lint
  - test
  - build
  - release
```

## Default Image

`python:3.11` (line 7)

## Jobs

### 1. pre-commit (Lint Stage)

**Trigger:** All commits/MRs (default)

**Image:** `python:3.11`

**Commands** (lines 10-13):
```bash
pip install pre-commit
pre-commit run -av
```

**Purpose:** Run all pre-commit hooks (formatting, linting, security checks) on all files.

**Dependencies:** None

### 2. test (Test Stage)

**Trigger:** All commits/MRs (default)

**Image:** `python:3.11`

**Commands** (lines 16-19):
```bash
pip install pytest .[full]
pytest
```

**Purpose:** Run full test suite with all optional dependencies.

**Dependencies:** None (runs in parallel with lint)

**Note:** Test job is commented out as a dependency for build (line 36), suggesting tests may be skipped for builds.

### 3. build (Build Stage)

**Trigger:** All commits/MRs (default)

**Image:** `docker:latest`

**Services:** `docker:dind` (Docker-in-Docker, line 25)

**Environment Variables** (lines 26-27):
```yaml
DOCKER_DRIVER: overlay2
```

**Commands** (lines 28-33):
```bash
apk add --no-cache python3 py3-virtualenv
python3 -m venv .venv
source .venv/bin/activate
pip install cibuildwheel
cibuildwheel --output-dir dist
```

**Dependencies** (lines 34-36):
- Requires `pre-commit` job to pass
- Test job dependency is commented out

**Artifacts** (lines 37-39):
```yaml
artifacts:
  paths:
    - dist/*
```

**Purpose:** Build cross-platform binary wheels using `cibuildwheel`.

### 4. release (Release Stage)

**Trigger** (lines 48-53):
- Default branch commits (`$CI_COMMIT_REF_NAME == $CI_DEFAULT_BRANCH`)
- OR presence of `$TWINE_PASSWORD`
- OR presence of `$TWINE_USERNAME`
- OR git tags (`$CI_COMMIT_TAG`)

**Image:** `python:3.11`

**Commands** (lines 43-45):
```bash
pip install twine
twine upload dist/* --non-interactive --verbose
```

**Dependencies** (lines 46-47):
- Requires `build` job artifacts

**Purpose:** Publish built wheels to PyPI.

**Required Secrets:**
- `TWINE_USERNAME`: PyPI username
- `TWINE_PASSWORD`: PyPI password/token

## CI Workflow Summary

1. **Lint:** Pre-commit hooks validate code quality, formatting, and security
2. **Test:** Pytest runs full test suite (currently not blocking builds)
3. **Build:** cibuildwheel creates platform-specific wheels in Docker
4. **Release:** Twine uploads wheels to PyPI (only on default branch or tags)

## Caches

**None explicitly configured.** GitLab CI may use default pip caching.

**Verification hint:** Check GitLab CI settings for cache configuration.

## Coverage/SBOM/Security

- **Security scanning:** Bandit runs in pre-commit (`.pre-commit-config.yaml` lines 63-75)
- **Coverage:** Not explicitly configured in CI
- **SBOM:** Not explicitly configured

**Verification hint:** Check if coverage reports are generated locally with `pytest --cov`.

# Linting & Code Style Conventions

## Tools & Configurations

### Black (Python Formatter)
- **Version:** 24.10.0 (from `.pre-commit-config.yaml` line 55)
- **Python Version:** 3.11 (line 58)
- **Config:** Uses defaults (no `pyproject.toml` `[tool.black]` section found)
- **Line Length:** Likely 88 (Black default)

### pyupgrade (Syntax Modernizer)
- **Version:** v3.19.1 (from `.pre-commit-config.yaml` line 34)
- **Target:** Python 3.11+ (`--py311-plus`, line 38)
- **Purpose:** Automatically upgrade syntax to modern Python idioms

### Bandit (Security Linter)
- **Version:** 1.8.2 (from `.pre-commit-config.yaml` line 64)
- **Severity:** Low, low, low (`-lll`, line 68) - only high-severity issues
- **Exclusions:** `tests/` directory (lines 70-73)
- **Mode:** Silent (`--silent`, line 68)

### Prettier (YAML/TOML Formatter)
- **Version:** v4.0.0-alpha.8 (from `.pre-commit-config.yaml` line 41)
- **File Types:** YAML and TOML only (line 44)

### rstcheck (reStructuredText Validator)
- **Version:** v6.2.4 (from `.pre-commit-config.yaml` line 47)
- **Report Level:** Warning and above (`--report-level=warning`, line 51)
- **Dependencies:** Sphinx (line 52)

### Cython Lint
- **Config:** `pyproject.toml` lines 44-45
- **Max Line Length:** 120 characters

## Pre-commit Hooks

Minimum version: 2.10.1 (from `.pre-commit-config.yaml` line 2)

**Automatic Fixes:**
- Trailing whitespace removal
- Line ending normalization (LF)
- UTF-8 BOM removal
- End-of-file newline enforcement
- Python syntax upgrades (3.11+)
- Code formatting (Black)
- YAML/TOML formatting (Prettier)

**Checks (non-fixing):**
- Merge conflict markers
- Python AST validity
- YAML/JSON syntax
- reStructuredText validity
- Security issues (Bandit)
- pyproject.toml structure

## Commit Hooks Setup

From CI (`.gitlab-ci.yml` line 13):
```bash
pre-commit run -av  # Run all hooks on all files
```

**Local setup (not executed):**
```bash
pip install pre-commit
pre-commit install  # Install git hooks
pre-commit run --all-files  # Manual run
```

## Code Style Conventions (Inferred)

### Python Style
- **Formatting:** Black (88-char lines, double quotes, trailing commas)
- **Imports:** Standard library → third-party → local (inferred from Black defaults)
- **Async:** Heavy use of `async`/`await` throughout codebase
- **Type Hints:** Present but not enforced (no mypy in pre-commit)
- **Docstrings:** Google/NumPy style with detailed parameter descriptions (from source inspection)

### Naming Conventions (from source inspection)
- **Modules:** lowercase with underscores (`_config`, `_log`, `_pop`)
- **Classes:** PascalCase (`Hub`, `Sub`, `LoadedMod`, `Namespace`)
- **Functions:** lowercase with underscores (`loaded_hub`, `add_sub`, `load_all`)
- **Private modules:** Leading underscore (`_hub.py`, `_data.py`, `_contract.py`)
- **Cython compiled:** `_c` prefix (`_chub`, `_cdata`, `_ccontract`)

### File Organization
- **Subsystems:** Prefix with underscore (`_config/`, `_log/`, `_rend/`)
- **Plugins:** Under `plugin/` subdirectory within subsystems
- **Contracts:** Under `contract/` subdirectory (from `src/pns/hub.py` line 29)
- **Tests:** Mirror source structure under `test/`
- **Config:** `config.yaml` at subsystem root

# Unwritten Architecture & Dependency Guidelines (Inferred)

## Module Boundaries

### Core Library (`src/pns/`)
**Purpose:** Foundation for pluggable namespace system.

**Key modules:**
- `hub.py`: Central Hub and Sub classes for namespace management
- `shim.py`: High-level hub initialization functions (`loaded_hub`, `pop_hub`)
- `contract.py`: Contract enforcement and verification
- `data.py`: Namespace data structures (NamespaceDict, Namespace)
- `mod.py`: Dynamic module loading and population
- `ref.py`: Reference resolution within namespaces
- `shell.py`: Shell command execution via `hub.sh`
- `loop.py`, `dir.py`, `verify.py`: Utilities

**Cython optimization:** Performance-critical modules have pure Python (`_*.py`) and Cython-compiled (`_c*.py`) versions, selected via `DEBUG_PNS_GETATTR` flag.

### Subsystems (Pluggable Components)

Each subsystem follows a consistent structure:
```
src/_<subsystem>/
├── config.yaml       # Subsystem configuration
├── plugin/           # Loadable modules
│   ├── init.py       # Initialization/setup
│   └── *.py          # Feature modules
└── README.rst        # Subsystem documentation (optional)
```

**Subsystem catalog:**

1. **_config** (`src/_config/`): Configuration loading, CLI parsing, argument handling
2. **_log** (`src/_log/`): Logging backends (console, file, noop, test)
3. **_pop** (`src/_pop/`): POP utilities (sub.add, file.py, test.py)
4. **_rend** (`src/_rend/`): Template rendering (YAML, JSON, TOML, Jinja2, YTE)
5. **_seed** (`src/_seed/`): Project scaffolding via copier
6. **_patt** (`src/_patt/`): Pattern matching utilities

**Dependency flow:** Core (`pns`) ← Subsystems ← Application (`hub`)

## Allowed Dependencies

### Core `pns` Dependencies
- **Standard library only:** asyncio, pathlib, sys, inspect, importlib, contextvars
- **No external dependencies** in core (from `pyproject.toml` dependencies)

### Subsystem Dependencies
From `pyproject.toml` lines 20-25 and `requirement/*.txt`:
- **All subsystems:** aioconsole, aiofiles, argparse, PyYAML
- **_rend:** aio-yte, jinja2, toml (from `requirement/rend.txt`)
- **_seed:** copier (from `requirement/seed.txt`)
- **hub (console):** aiomonitor, prompt-toolkit (from `requirement/console.txt`)

### Test Dependencies
From `requirement/test.txt`:
- pexpect, pytest, pytest-asyncio, setuptools

## Notable Patterns

### Dynamic Loading
- **Discovery:** Scan `sys.path` for `config.yaml` files
- **Merging:** Configurations merged in `sys.path` order
- **Lazy loading:** Modules loaded on first access via `__getattr__`
- **Contracts:** Applied during module population for interface enforcement

### Async-First Design
- **All plugin functions:** Can be sync or async; async is preferred
- **Hub initialization:** Always async (`await pns.shim.loaded_hub()`)
- **Shell commands:** Async subprocess execution (`await hub.sh.ls()`)

### Namespace Hierarchy
```
Hub (root)
├── _nest: dict of Sub instances
├── _dynamic: discovered config/dyne/imports
├── OPT: parsed CLI options
├── lib: imported Python modules
└── <subsystem>: Sub
    ├── <module>: LoadedMod
    │   └── <function>: Contracted function
    └── <subdir>: Sub (recursive)
```

### Contract System
From `src/pns/contract.py` and `src/pns/hub.py`:
- **Location:** `contract/` subdirectories within subsystems
- **Types:** `pre`, `post`, `call` (wrapping function execution)
- **Application:** Automatic during module loading
- **Signature verification:** Ensures implementations match contracts

## Cross-Cutting Concerns

### Logging
- **Access:** `hub.log.*` (after initialization)
- **Levels:** quiet, info, warning, debug, error
- **Backends:** Pluggable via `log_plugin` option
- **Configuration:** Via `hub.OPT.log` or environment variables

### Configuration
- **Access:** `hub.OPT.<namespace>.<option>`
- **Sources:** CLI args > env vars > config file > defaults
- **File location:** `~/.pns/config.yaml` or `PNS_CONFIG` env var
- **Schema:** Defined in `config.yaml` files across subsystems

### Error Handling
- **Exceptions:** Custom exception hierarchy (e.g., `hub.exc.rend.RenderError`)
- **Contracts:** Can enforce error handling via `post` contracts
- **Async:** Proper exception propagation in async contexts

## Layering Rules (Inferred)

1. **Core layer:** `pns` has no subsystem dependencies
2. **Subsystem layer:** Can depend on `pns` and standard library
3. **Application layer:** `hub` CLI depends on core + subsystems
4. **No circular dependencies:** Enforced by import structure

## Naming Patterns

- **Private subsystems:** Leading underscore (`_config`, `_log`)
- **Public API:** `pns.*` for core, `hub` for CLI
- **Virtual modules:** `__virtual__` function returns True/False, `__virtualname__` sets module name
- **Aliases:** `__func_alias__` dict maps alternative names to functions

# Verified Commands vs. TBD (No Execution Performed)

## Verified by Evidence in Repo/CI

### Installation
✅ `pip install pytest .[full]` (from `.gitlab-ci.yml` line 18)  
✅ `pip install pre-commit` (from `.gitlab-ci.yml` line 12)  
✅ `pip3 install pluggable-namespace` (from `README.rst` line 19)

### Testing
✅ `pytest` (from `.gitlab-ci.yml` line 19, `pyproject.toml` lines 38-42)

### Linting
✅ `pre-commit run -av` (from `.gitlab-ci.yml` line 13)

### Building
✅ `cibuildwheel --output-dir dist` (from `.gitlab-ci.yml` line 33)  
✅ `pip install cibuildwheel` (from `.gitlab-ci.yml` line 32)

### Publishing
✅ `twine upload dist/* --non-interactive --verbose` (from `.gitlab-ci.yml` line 45)  
✅ `pip install twine` (from `.gitlab-ci.yml` line 44)

### Running
✅ `hub <ref> [args...]` (from `pyproject.toml` line 29, `src/hub/README.rst`)  
✅ `python -m hub <ref> [args...]` (from `src/hub/README.rst` line 14)  
✅ `hub -i` (from `src/hub/README.rst` line 52)

### Scaffolding
✅ `hub seed.init.cli /path/to/project name=my_project` (from `README.rst` line 116)

## TBD (Needs Local Check by a Developer)

### Build Commands
❓ `python -m build` - Standard setuptools build  
**Verification hint:** Run in repo root with build installed (`pip install build`)

❓ `python setup.py build_ext --inplace` - Build Cython extensions in-place  
**Verification hint:** Requires Cython installed; check for `.so` files in `src/pns/`

### Coverage
❓ `pytest --cov=src --cov-report=html` - Generate coverage report  
**Verification hint:** Install pytest-cov first (`pip install pytest-cov`)

### Type Checking
❓ `mypy src/` - Type checking (no mypy config found)  
**Verification hint:** Check if type hints are complete enough for mypy

### Documentation Building
❓ Sphinx documentation build commands  
**Verification hint:** Check `docs/` directory if it exists (not found in scan)

### Cython Linting
❓ `cython-lint src/pns/_*.py` - Lint Cython-compiled modules  
**Verification hint:** Install cython-lint and run on `_contract.py`, `_data.py`, `_hub.py`

### Local Pre-commit Setup
❓ `pre-commit install` - Install git hooks locally  
**Verification hint:** Run after `pip install pre-commit` to enable automatic checks

### Environment Setup
❓ `python -m venv .venv && source .venv/bin/activate` - Virtual environment  
**Verification hint:** Standard practice but not explicitly documented

### Editable Installation
❓ `pip install -e .[full]` - Editable install with all extras  
**Verification hint:** For development; allows code changes without reinstall

# Safe Collaboration with Claude

## Do-Not-Share Paths

### Generated/Build Artifacts
- `dist/` - Built wheels and source distributions
- `build/` - Build intermediates
- `*.egg-info/` - Package metadata
- `__pycache__/`, `*.pyc`, `*.pyo` - Python bytecode
- `*.so`, `*.c` (from Cython) - Compiled extensions
- `.pytest_cache/` - Pytest cache
- `artifacts/` - Test artifacts

### Secrets/Credentials
- **Environment variables:** `TWINE_USERNAME`, `TWINE_PASSWORD`, `TWINE_TOKEN`
- **Config files:** `~/.pns/config.yaml` (may contain user-specific settings)
- **History files:** `~/.pns/.history` (interactive console history)

### IDE/Editor Files
- `.vscode/`, `.idea/`, `.vim/` - Editor configurations
- `*.swp`, `*.un~` - Vim swap/undo files
- `.DS_Store` - macOS metadata

**Note:** All above are in `.gitignore` (from `.gitignore` lines 1-392)

## Snippet/Redaction Guidance

### Safe to Share
✅ Source code from `src/pns/`, `src/hub/`, `src/_*/`  
✅ Test code from `test/`  
✅ Configuration files: `pyproject.toml`, `setup.py`, `config.yaml` files  
✅ CI configuration: `.gitlab-ci.yml`, `.pre-commit-config.yaml`  
✅ Documentation: `README.rst`, `*.rst` files

### Redact Before Sharing
🔒 Any file containing tokens, passwords, or API keys  
🔒 User-specific configuration from `~/.pns/`  
🔒 GitLab CI secret variables (`$TWINE_*`, `$CI_*` with sensitive data)  
🔒 Personal paths or usernames in logs/output

### Handling Secrets in Code
- **Environment variables:** Document required vars but never show values
- **Config files:** Show structure/schema, use placeholders for sensitive values
- **CI secrets:** Reference by name (`$TWINE_PASSWORD`) but never expose values

## Requesting Diffs/Patches Safely

### Recommended Workflow
1. **Specify target files explicitly:** "Show diff for `src/pns/hub.py`"
2. **Request context:** "Show 10 lines before/after the change"
3. **Avoid full file dumps:** Use line ranges for large files
4. **Test in isolation:** Request minimal reproducible examples

### Impact Analysis Requests
- **Dependency impact:** "What modules import `pns.hub.Hub`?"
- **Test coverage:** "Which tests cover `src/pns/contract.py`?"
- **Configuration impact:** "What config options affect logging?"

### Safe Commands for Claude
✅ `grep -r "pattern" src/` - Search source code  
✅ `find src/ -name "*.py"` - List files  
✅ `wc -l src/**/*.py` - Count lines  
✅ Reading files with `read_file` tool  
✅ Searching with `codebase_search` tool

### Unsafe Commands (Never Execute)
❌ `rm -rf` - Destructive operations  
❌ `git push --force` - Force push  
❌ `twine upload` - Publishing  
❌ `docker run` - Container execution  
❌ `pip install` without review - Dependency changes

# Appendix

## Key File Index

| Path | Description |
|------|-------------|
| `pyproject.toml` | PEP 517 build config, dependencies, pytest config, metadata |
| `setup.py` | Setuptools build script with Cython extension definitions |
| `MANIFEST.in` | Source distribution file inclusion rules |
| `.gitlab-ci.yml` | GitLab CI pipeline (lint, test, build, release) |
| `.pre-commit-config.yaml` | Pre-commit hooks (formatting, linting, security) |
| `.gitignore` | Git ignore patterns (build artifacts, IDE files, secrets) |
| `README.rst` | Main project documentation and usage guide |
| `src/pns/__init__.py` | Core library public API exports |
| `src/pns/shim.py` | High-level hub initialization functions |
| `src/pns/hub.py` | Hub and Sub classes (central namespace management) |
| `src/pns/contract.py` | Contract enforcement system |
| `src/pns/data.py` | Namespace data structures |
| `src/pns/mod.py` | Dynamic module loading |
| `src/pns/ref.py` | Reference resolution utilities |
| `src/pns/shell.py` | Shell command execution (hub.sh) |
| `src/pns/_debug.py` | Debug mode configuration (Cython vs pure Python) |
| `src/hub/__main__.py` | CLI entry point (hub command) |
| `src/hub/config.yaml` | CLI configuration and options |
| `src/_config/config.yaml` | Configuration subsystem settings |
| `src/_log/config.yaml` | Logging subsystem settings |
| `src/_rend/config.yaml` | Rendering subsystem settings |
| `src/_seed/config.yaml` | Scaffolding subsystem settings |
| `test/pns/conftest.py` | Pytest fixtures for PNS tests |
| `test/cli/conftest.py` | Pytest fixtures for CLI tests |
| `requirement/test.txt` | Test dependencies |
| `requirement/console.txt` | Interactive console dependencies |
| `requirement/rend.txt` | Rendering subsystem dependencies |
| `requirement/seed.txt` | Scaffolding subsystem dependencies |

## Glossary of Repo-Specific Terms

**Hub:** The central namespace object that acts as the root of the pluggable system. Provides access to all loaded subsystems, configuration, and utilities. Created via `pns.shim.loaded_hub()`.

**Sub:** A sub-namespace within the Hub. Represents a subsystem or module collection. Can contain other Subs (recursive) and LoadedMods.

**LoadedMod:** A dynamically loaded Python module that has been integrated into the Hub namespace. Contains functions, classes, and variables from the source module.

**Dyne (Dynamic Namespace):** A namespace that can be extended by adding directories to `sys.path` and defining them in `config.yaml`. Enables plugin-style architecture.

**Contract:** An interface definition that enforces function signatures and behavior. Contracts can be `pre` (preconditions), `post` (postconditions), or `call` (wrapping).

**Contracted:** A function or class that has contracts applied to it. Contracts are automatically discovered and applied during module loading.

**Virtual Module:** A module with a `__virtual__` function that determines if it should be loaded. Can provide an alternative name via `__virtualname__`.

**OPT:** The options namespace on the Hub (`hub.OPT`) containing parsed CLI arguments and configuration values.

**POP (Plugin Oriented Programming):** The architectural pattern used by this framework. Emphasizes modular, pluggable components that can be dynamically loaded and composed.

**Shim:** High-level initialization functions (`pns.shim.loaded_hub`, `pns.shim.pop_hub`) that set up a Hub with common subsystems.

**Ref (Reference):** A dot-separated string path to an object within the Hub namespace (e.g., `"cli.init.run"`). Resolved via `pns.ref.find()`.

**cibuildwheel:** Tool used in CI to build Python wheels for multiple platforms and Python versions. Runs in Docker.

**pre-commit:** Framework for managing git pre-commit hooks. Used for automated formatting, linting, and validation.

**Bandit:** Python security linter that scans for common security issues.

**Black:** Opinionated Python code formatter with minimal configuration.

**pyupgrade:** Tool that automatically upgrades Python syntax to newer versions.

**rstcheck:** reStructuredText linter/validator.

**pytest-asyncio:** Pytest plugin for testing async code. Enables `async def test_*` functions.

**aiomonitor:** Async task monitoring tool. Provides runtime inspection of asyncio tasks.

**copier:** Template-based project scaffolding tool used by the `seed` subsystem.

**YTE (YAML Template Engine):** YAML-based templating system supported by the `rend` subsystem.

---

**Document End**

This document was generated by analyzing repository files without executing any commands or modifying any files. All information is derived from configuration files, source code inspection, and documentation review.

For questions or updates, regenerate this document by re-running the intake process.
