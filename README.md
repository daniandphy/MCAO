# Multi-Agent Coding & QA Orchestrator

A YAML-configured orchestrator that runs any pair of CLI coding agents (**Claude Code**, **Gemini CLI**, **Codex**, **Kiro**, or custom CLIs) in an iterative **Builder -> Deterministic Tests -> QA Evaluator** loop against a folder of requirement files, with **cross-agent handoff memory**, **worktree isolation**, **auto-resume**, and **full per-iteration audit trails**.

---

## Package Structure

```text
.
├── orchestrator.yaml                         # Generic project config
├── orchestrator.aom_v4.yaml                  # Pre-wired config for AOM V4
├── requirements.txt                          # Python dependency (PyYAML)
├── README.md                                 # This guide
├── scripts/
│   └── orchestrator.py                       # Main orchestrator script
├── prompts/
│   ├── AOM_V4_IMPLEMENTATION_PROMPT.md       # Orchestrator-ready AOM V4 Builder prompt
│   └── AOM_V4_TESTING_PROMPT.md              # Orchestrator-ready AOM V4 QA prompt
└── specs/
    └── 00_spec_index.md                      # Spec index pointing to references/*.pdf
```

---

## Quick Start

1. **Unzip** this package into your project root and install PyYAML:
   ```bash
   unzip multi-agent-orchestrator-v5.zip
   pip install -r requirements.txt
   ```
2. **Run a fresh build** (isolated in a git worktree):
   ```bash
   python3 scripts/orchestrator.py --config orchestrator.aom_v4.yaml --worktree
   ```
3. **Drop into the middle of ongoing development** using an external handoff file from another coding agent or manual session:
   ```bash
   python3 scripts/orchestrator.py \
     --config orchestrator.aom_v4.yaml \
     --handoff-file path/to/previous_agent_handoff.md \
     --worktree
   ```

---

## Cross-Agent Memory & External Handoff

Siloed CLI agents cannot read each other's native transcripts. This orchestrator bridges them via a provider-neutral `.orchestrator/handoff.md` file (git-ignored automatically):

```yaml
memory:
  enabled: true
  handoff_file: "handoff.md"
  external_handoff_file: null     # Optional: seed from an existing handoff/notes file
  max_chars: 12000
```

- **Starting mid-project:** Set `memory.external_handoff_file` in YAML or pass `--handoff-file PATH` on the CLI. On a fresh run, the orchestrator seeds `.orchestrator/handoff.md` from that file before entering the worktree.
- **Swapping agents mid-run:** Before finishing each turn, the Builder updates `.orchestrator/handoff.md` (`Completed`, `Decisions & Rationale`, `In-Progress / Next Step`, `Blockers`). When you resume with a different agent (`--resume --builder codex`), the new agent receives the handoff via `{handoff}` and verifies it against `git status` and `git diff`.
- **Auditability:** Every round snapshots both `00_handoff_in.md` and `02b_handoff_out.md` under `.orchestrator/audit/run_<timestamp>/round_XX/`.

---

## CLI Reference

| Flag | Description |
| :--- | :--- |
| `--config PATH` | Path to YAML config file (default: `orchestrator.yaml`) |
| `--resume` | Resume from `.orchestrator/state.json` |
| `--handoff-file PATH` | Seed `.orchestrator/handoff.md` from an external handoff/notes file |
| `--builder AGENT` | Override `roles.builder.agent` |
| `--builder-model MODEL` | Override `roles.builder.model` |
| `--qa AGENT` | Override `roles.qa.agent` |
| `--qa-model MODEL` | Override `roles.qa.model` |
| `--worktree` / `--no-worktree` | Enable or disable git worktree isolation |
| `--worktree-branch NAME` | Override worktree branch name |
| `--worktree-path PATH` | Override worktree directory path |

---

## Git Ignore & Audit Layout

All working files are anchored to your main repo root under `.orchestrator/` and automatically ignored via `.git/info/exclude` (default `ignore_mode: "git_exclude"`), so they survive worktree cleanup and never pollute `git diff` or tracked `.gitignore`.

```text
.orchestrator/
├── state.json                         # Active resume checkpoint (deleted on PASS)
├── handoff.md                         # Live cross-agent handoff memory
├── orchestrator.log                   # Combined chronological verdict log
├── qa_audit/                          # Detailed QA reports/tests (if written by QA agent)
└── audit/
    └── run_20261128_123000/
        ├── run_summary.json
        └── round_01/
            ├── 00_handoff_in.md
            ├── 01_builder_prompt.md
            ├── 02_builder_output.log
            ├── 02b_handoff_out.md
            ├── 03_test_output.log
            ├── 04_git_diff.patch
            ├── 05_qa_verdict.json
            └── 06_qa_feedback.md
```
