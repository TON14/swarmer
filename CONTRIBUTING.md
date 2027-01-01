# Contributing to Swarmer

Thank you for contributing! Keep pull requests small, verifiable, and aligned with the invariants below.

---

## Architectural Invariants

1. **Zero external Python dependencies**
   - Every module in `scripts/` must use **Python 3.10+ standard library modules** and local sibling modules (`swarmer_*`, `stop_guard`) only.
   - CI enforces this with an AST import audit.
2. **Sanctioned Antigravity APIs only**
   - Use only documented Antigravity plugin manifests, hooks (`Stop`, `PreInvocation`), CLI flags (`agy plugin validate`, `agy -p --server`), MCP stdio JSON-RPC 2.0, and `ConversationService` RPC endpoints.
   - Never bypass permission checks, sandboxes, or access controls.
3. **Safe archive invariant**
   - Never call `DeleteConversation`. Use `UpdateConversation(archived=True)` only after verifying idle state (or explicit cancellation), keeping `conversation://` links accessible.
   - Never force-remove dirty or unmerged git worktrees without explicit `--force`.
4. **Public repository privacy rule**
   - Never commit personal filesystem paths (use `~/` or `<repo>` instead), local usernames, emails, private project names, private SSH host aliases, or private/Tailscale IP addresses in code, tests, fixtures, or docs.
5. **Cross-platform safety**
   - Code and tests should stay portable across Linux and macOS (Python 3.10–3.13) with no GNU-only shell assumptions.

---

## Local Setup

```bash
git clone https://github.com/TON14/swarmer.git
cd swarmer
python3 --version  # 3.10+ required
```

Optionally symlink the repo for live testing inside Google Antigravity:

```bash
ln -s "$(pwd)" ~/.gemini/config/plugins/swarmer
```

---

## Running the Validation Suite

Run these checks from `<repo>` before opening a pull request:

```bash
# 1. Byte-compile all scripts and tests
python3 -m py_compile scripts/*.py tests/*.py

# 2. Unit tests
python3 -m unittest discover -s tests -v

# 3. Plugin manifest strict validation (requires Antigravity CLI)
agy plugin validate --strict .

# 4. Environment doctor
python3 scripts/swarmer.py doctor --cwd .

# 5. Template, chain dry-run, init dry-run, and MCP self-test smoke checks
python3 scripts/swarmer.py template list --cwd .
python3 scripts/swarmer.py chain run --template fanout-integrate --var goal="Smoke check" --var tracks="api,ui" --max-runtime 600 --dry-run --cwd .
python3 scripts/swarmer.py init --dry-run --cwd .
python3 scripts/swarmer_mcp.py --self-test
```

To run the exact AST stdlib-only import audit (and any additional static bundle / privacy checks), check [`.github/workflows/ci.yml`](.github/workflows/ci.yml).

```bash
python3 - <<'EOF'
import ast, pathlib, sys
scripts = sorted(pathlib.Path("scripts").glob("*.py"))
allowed = {p.stem for p in scripts if p.stem.startswith("swarmer_") or p.stem == "stop_guard"}
stdlib = set(sys.stdlib_module_names)
errors = []
for path in scripts:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                if top not in stdlib and top not in allowed:
                    errors.append(f"{path}:{node.lineno}: {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".", 1)[0]
            if node.level == 0 and top not in stdlib and top not in allowed:
                errors.append(f"{path}:{node.lineno}: {node.module}")
            elif node.level > 0 and top not in allowed:
                errors.append(f"{path}:{node.lineno}: .{node.module}")
if errors:
    print("\n".join(errors), file=sys.stderr)
    sys.exit(1)
print(f"Stdlib-only audit passed for {len(scripts)} script(s).")
EOF
```

---

## Developing & Rebuilding the MCP App Dashboard

The **Swarmer Mission Control** UI lives under `ui/` and compiles into a single self-contained HTML file at `assets/dashboard.html`.

Dependencies (`ui/package.json`):
- `@modelcontextprotocol/ext-apps` (`^2.2.0`)
- `esbuild` (`^0.28.2`, devDependency)

Rebuild steps (requires Node.js + npm):

```bash
cd ui
npm install
npm run build
```

What `ui/build.mjs` enforces:
- Bundles `ui/src/main.js`, `ui/src/styles.css`, and `ui/src/template.html` into `assets/dashboard.html`.
- Keeps total output strictly under **500 KB** (`512,000` bytes).
- Rejects external `<script src=...>`, `<link href="http...">`, `@import url(...)`, and external media/iframe URLs to preserve strict CSP self-containment.

**Commit policy:**
- Always commit the rebuilt `assets/dashboard.html` alongside changes under `ui/src/`.
- Never commit `ui/node_modules/` (already listed in `.gitignore`).

---

## Pull Request Checklist

- [ ] Changes are minimal, focused, and include unit tests in `tests/test_swarmer.py`.
- [ ] Zero external Python dependencies (AST stdlib-only audit passes).
- [ ] `python3 -m py_compile scripts/*.py tests/*.py` and `python3 -m unittest discover -s tests -v` pass.
- [ ] `agy plugin validate --strict .` reports zero findings (if `agy` is available).
- [ ] If `ui/` changed, `assets/dashboard.html` was rebuilt via `cd ui && npm run build` and committed (`ui/node_modules/` not committed).
- [ ] Zero personal paths, usernames, private project names, SSH aliases, or private/Tailscale IPs anywhere in the diff.
- [ ] Documentation (`README.md`, `README.ru.md`, `CHANGELOG.md`) stays in sync for user-facing changes.
