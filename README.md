# Multi-Agent Coding & QA Orchestrator (v9)

A YAML-configured orchestrator that runs any pair of CLI coding agents (**Claude Code**, **Antigravity (`agy`)**, **Gemini CLI**, **Codex**, **Kiro**, or custom CLIs) in a **phase-gated `Pre-Build Phase Extraction -> Builder -> Deterministic Tests -> QA Evaluator`** loop with **format-agnostic reference paths**, **per-role model & effort controls**, **cross-agent handoff memory**, **worktree isolation**, **auto-resume**, and **full per-iteration audit trails**.

---

## Package Structure

```text
.
├── orchestrator.yaml                         # Generic project config
├── orchestrator.aom_v4.yaml                  # Pre-wired AOM V4 config (Auto Phase Extraction + Opus 5.5 Ultracode + Antigravity Gemini 4 Neon High)
├── requirements.txt                          # Python dependency (PyYAML)
├── README.md                                 # This guide
├── scripts/
│   └── orchestrator.py                       # Main orchestrator script
└── prompts/
    ├── AOM_V4_IMPLEMENTATION_PROMPT.md       # Phase-aware AOM V4 Builder prompt
    └── AOM_V4_TESTING_PROMPT.md              # Phase-aware AOM V4 QA prompt
```

---

## Quick Start

1. **Unzip** this package into your project root and install PyYAML:
   ```bash
   unzip multi-agent-orchestrator-v9.zip
   pip install -r requirements.txt
   ```
2. **Point `project.reference_paths`** in `orchestrator.aom_v4.yaml` (or `orchestrator.yaml`) directly at your real `references/` or `specs/` folder(s) or files—no index file needed, and any file format works:
   ```yaml
   project:
     reference_paths:
       - "references"
       # - "/abs/path/to/another/spec.pdf"
   ```
   *(Legacy `specs_dir` is still supported as a fallback.)*
3. **Run the orchestrator:**
   ```bash
   python3 scripts/orchestrator.py --config orchestrator.aom_v4.yaml --worktree
   ```

---

## Format-Agnostic Reference Paths

The orchestrator resolves every path in `project.reference_paths` (or per-phase `reference_paths`) to **absolute paths** before switching into a git worktree and passes the file inventory to `{requirements}` without reading file bytes in Python. This means:
- Binary files (PDFs, images, spreadsheets, Word docs) and large folders never cause `UnicodeDecodeError` or OS `ARG_MAX` errors.
- Each coding agent inspects the files directly using its own native tools.

---

## CLI Reference

| Flag | Description |
| :--- | :--- |
| `--config PATH` | Path to YAML config file (default: `orchestrator.yaml`) |
| `--resume` | Resume from `.orchestrator/state.json` (preserves extracted phases, exact phase & round) |
| `--auto-phases` / `--no-auto-phases` | Enable or disable pre-build phase extraction by Builder |
| `--max-phases N` | Override maximum number of extracted phases |
| `--re-extract-phases` | Force pre-build phase extraction even if `phases:` is defined in YAML |
| `--from-phase ID` | Start a fresh run from a specific phase ID |
| `--handoff-file PATH` | Seed `.orchestrator/handoff.md` from an external handoff/notes file |
| `--builder AGENT` | Override `roles.builder.agent` |
| `--builder-model MODEL` | Override `roles.builder.model` |
| `--builder-effort LEVEL` | Override `roles.builder.effort` (e.g., `ultracode`, `high`) |
| `--qa AGENT` | Override `roles.qa.agent` |
| `--qa-model MODEL` | Override `roles.qa.model` |
| `--qa-effort LEVEL` | Override `roles.qa.effort` (e.g., `high`, `medium`) |
| `--worktree` / `--no-worktree` | Enable or disable git worktree isolation |
| `--worktree-branch NAME` | Override worktree branch name |
| `--worktree-path PATH` | Override worktree directory path |
