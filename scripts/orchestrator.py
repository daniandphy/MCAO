import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml


def load_config(config_path: str) -> dict:
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: '{config_path}'")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def build_agent_cmd(agent_cfg: dict, prompt: str, model: str | None) -> list[str]:
    """Expand {prompt} and {model_args} placeholders into a subprocess argument list."""
    cmd = []
    model_args = agent_cfg.get("model_args", [])
    for token in agent_cfg["cmd"]:
        if token == "{model_args}":
            if model:
                cmd.extend(arg.replace("{model}", model) for arg in model_args)
        else:
            cmd.append(token.replace("{prompt}", prompt))
    return cmd


def run_cmd(cmd, timeout: int | None = None, cwd: str | Path | None = None):
    """Run a command with optional timeout. Returns (returncode, stdout, stderr, timed_out)."""
    try:
        result = subprocess.run(
            cmd,
            cwd=cwd,
            shell=isinstance(cmd, str),
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        return result.returncode, result.stdout.strip(), result.stderr.strip(), False
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "").strip() if isinstance(e.stdout, str) else ""
        err = (e.stderr or "").strip() if isinstance(e.stderr, str) else ""
        return -1, out, err, True


def get_repo_root() -> Path | None:
    code, top, _, _ = run_cmd(["git", "rev-parse", "--show-toplevel"])
    return Path(top).resolve() if code == 0 and top else None


def append_ignore_entry(ignore_file: Path, entry: str):
    """Idempotently add an ignore rule to .gitignore or .git/info/exclude."""
    ignore_file.parent.mkdir(parents=True, exist_ok=True)
    existing = ignore_file.read_text(encoding="utf-8").splitlines() if ignore_file.exists() else []
    normalized = {line.strip() for line in existing}
    if entry in normalized or entry.rstrip("/") in normalized:
        return
    with open(ignore_file, "a", encoding="utf-8") as f:
        if existing and existing[-1].strip() != "":
            f.write("\n")
        f.write("# Multi-agent orchestrator working files (state, handoff, logs, audit)\n")
        f.write(f"{entry}\n")


def ensure_work_dir_ignored(repo_root: Path | None, work_dir: str, ignore_mode: str):
    """Ensure the orchestrator working directory is ignored by git and never committed."""
    if not repo_root:
        return

    work_path = (repo_root / work_dir).resolve()
    try:
        rel_work = work_path.relative_to(repo_root).as_posix().rstrip("/") + "/"
    except ValueError:
        return  # External directory outside repo; nothing to ignore

    if ignore_mode in ("git_exclude", "both"):
        code, common_dir, _, _ = run_cmd(["git", "rev-parse", "--git-common-dir"], cwd=repo_root)
        if code == 0 and common_dir:
            exclude_file = (repo_root / common_dir).resolve() / "info" / "exclude"
            append_ignore_entry(exclude_file, rel_work)

    if ignore_mode in ("gitignore", "both"):
        append_ignore_entry(repo_root / ".gitignore", rel_work)


def setup_worktree(repo_root: Path, wt_cfg: dict) -> Path:
    """Create or reuse a dedicated git worktree and return worktree_path."""
    branch = wt_cfg.get("branch") or "agent/orchestrator"
    base_branch = wt_cfg.get("base_branch")
    custom_path = wt_cfg.get("path")

    if custom_path:
        wt_path = Path(custom_path).expanduser().resolve()
    else:
        safe_branch = re.sub(r"[^a-zA-Z0-9._-]+", "-", branch).strip("-")
        wt_path = (repo_root.parent / f"{repo_root.name}-{safe_branch}").resolve()

    if wt_path.exists():
        print(f"♻️ Reusing existing git worktree at: {wt_path}")
        return wt_path

    ref_code, _, _, _ = run_cmd(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=repo_root,
    )
    if ref_code == 0:
        cmd = ["git", "worktree", "add", str(wt_path), branch]
    else:
        cmd = ["git", "worktree", "add", "-b", branch, str(wt_path)]
        if base_branch:
            cmd.append(base_branch)

    code, out, err, _ = run_cmd(cmd, cwd=repo_root)
    if code != 0:
        raise RuntimeError(f"Failed to create git worktree: {err or out}")

    print(f"🌿 Created git worktree at: {wt_path} (branch: {branch})")
    return wt_path


def finalize_worktree(repo_root: Path, wt_path: Path, wt_cfg: dict):
    """Optionally commit changes on the worktree branch and remove the worktree directory."""
    branch = wt_cfg.get("branch") or "agent/orchestrator"
    auto_commit = bool(wt_cfg.get("auto_commit_on_pass"))
    cleanup = bool(wt_cfg.get("cleanup_on_pass"))

    if auto_commit or cleanup:
        _, status_out, _, _ = run_cmd(["git", "status", "--porcelain"], cwd=wt_path)
        if status_out:
            run_cmd(["git", "add", "-A"], cwd=wt_path)
            c_code, _, c_err, _ = run_cmd(
                ["git", "commit", "-m", "chore(orchestrator): QA passed"],
                cwd=wt_path,
            )
            if c_code == 0:
                print(f"📦 Committed passing changes to branch '{branch}'.")
            else:
                print(f"⚠️ Could not auto-commit worktree changes: {c_err}", file=sys.stderr)
                return

    if cleanup:
        os.chdir(repo_root)
        r_code, _, r_err, _ = run_cmd(["git", "worktree", "remove", str(wt_path)], cwd=repo_root)
        if r_code == 0:
            print(f"🧹 Removed worktree directory '{wt_path}'. Changes remain on branch '{branch}'.")
        else:
            print(f"⚠️ Could not remove worktree: {r_err}", file=sys.stderr)
    else:
        print(f"🌿 Worktree kept at '{wt_path}' (branch: '{branch}'). Inspect with: code {wt_path}")


def initialize_handoff(
    handoff_file: Path,
    external_handoff_path: str | None,
    resuming: bool,
) -> None:
    """
    Seed the shared handoff file from an external handoff document if provided.
    - On a fresh run: seeds `.orchestrator/handoff.md` from `external_handoff_path`.
    - On `--resume`: preserves existing `.orchestrator/handoff.md` unless it is missing.
    """
    handoff_file.parent.mkdir(parents=True, exist_ok=True)

    if external_handoff_path:
        ext_path = Path(external_handoff_path).expanduser().resolve()
        if not ext_path.exists():
            raise FileNotFoundError(f"External handoff file not found: '{external_handoff_path}'")
        if (not resuming) or (not handoff_file.exists()):
            ext_text = ext_path.read_text(encoding="utf-8").strip()
            seeded = (
                f"<!-- Seeded from external handoff: {ext_path} -->\n\n"
                f"{ext_text}\n"
            )
            handoff_file.write_text(seeded, encoding="utf-8")
            print(f"🧠 Seeded shared handoff memory from external file: {ext_path}")
            return

    if not handoff_file.exists():
        handoff_file.write_text(
            "# Shared Agent Handoff Memory\n\n"
            "## Completed\n- None yet\n\n"
            "## Decisions & Rationale\n- None yet\n\n"
            "## In-Progress / Next Step\n- Initial implementation\n\n"
            "## Blockers / Open Questions\n- None\n",
            encoding="utf-8",
        )


def read_handoff(handoff_file: Path, max_chars: int = 12000) -> str:
    if not handoff_file.exists():
        return "None"
    text = handoff_file.read_text(encoding="utf-8").strip()
    if not text:
        return "None"
    if len(text) > max_chars:
        return text[:max_chars] + "\n\n[... handoff truncated to max_chars ...]"
    return text


def write_audit_file(path: Path, content: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def update_run_summary(audit_run_dir: Path, summary: dict):
    summary["updated_at"] = datetime.now(timezone.utc).isoformat()
    write_audit_file(audit_run_dir / "run_summary.json", json.dumps(summary, indent=2))


def hit_token_or_rate_limit(stdout: str, stderr: str, patterns: list[str]) -> bool:
    combined = f"{stdout}\n{stderr}".lower()
    return any(re.search(p, combined) for p in patterns)


def parse_retry_after(stdout: str, stderr: str) -> int | None:
    combined = f"{stdout}\n{stderr}".lower()
    sec_match = re.search(r"(?:retry|try again)[^\d]{0,20}(\d+)\s*(?:s|sec|second)", combined)
    if sec_match:
        return int(sec_match.group(1))
    min_match = re.search(r"(?:retry|try again)[^\d]{0,20}(\d+)\s*(?:m|min|minute)", combined)
    if min_match:
        return int(min_match.group(1)) * 60
    return None


def load_requirements(specs_dir: str) -> str:
    files = sorted(glob.glob(os.path.join(specs_dir, "**/*.*"), recursive=True))
    if not files:
        raise FileNotFoundError(f"No requirement files found in '{specs_dir}/'")
    return "\n\n".join(
        f"=== FILE: {f} ===\n{Path(f).read_text(encoding='utf-8')}" for f in files
    )


def resolve_custom_prompt(inline: str | None, file_path: str | None) -> str | None:
    parts = []
    if file_path:
        parts.append(Path(file_path).read_text(encoding="utf-8").strip())
    if inline:
        parts.append(inline.strip())
    return "\n\n".join(parts) if parts else None


def render_template_if_applicable(custom_prompt: str | None, variables: dict[str, str]) -> str | None:
    if not custom_prompt:
        return None
    if any(f"{{{key}}}" in custom_prompt for key in variables):
        rendered = custom_prompt
        for key, value in variables.items():
            rendered = rendered.replace(f"{{{key}}}", value)
        return rendered
    return None


def extract_json(text: str) -> dict:
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return {"status": "FAIL", "issues": [f"Evaluator returned invalid JSON: {text[:300]}"]}
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError as e:
        return {"status": "FAIL", "issues": [f"JSON parse error: {e}"]}


def save_state(state_file: Path, state: dict):
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")


def load_state(state_file: Path) -> dict:
    if not state_file.exists():
        raise FileNotFoundError(f"No state file found at '{state_file}' to resume from.")
    return json.loads(state_file.read_text(encoding="utf-8"))


def invoke_agent_with_auto_resume(
    role: str,
    prompt_fn,
    state: dict,
    cfg: dict,
    config_path: str,
    state_file: Path,
):
    role_cfg = cfg["roles"][role]
    agent_name = role_cfg["agent"]
    model = role_cfg.get("model")
    res_cfg = cfg["resilience"]
    wt_flag = " --worktree" if cfg.get("worktree", {}).get("enabled") else ""

    if agent_name not in cfg["agents"]:
        raise ValueError(f"Unknown agent '{agent_name}'. Defined in YAML: {list(cfg['agents'])}")
    agent_role_cfg = cfg["agents"][agent_name][role]

    attempt = 0
    while True:
        prompt = prompt_fn(state)
        cmd = build_agent_cmd(agent_role_cfg, prompt, model)
        code, out, err, timed_out = run_cmd(cmd, timeout=res_cfg["agent_timeout"])
        rate_limited = (not timed_out) and hit_token_or_rate_limit(
            out, err, res_cfg.get("limit_patterns", [])
        )

        if not timed_out and not rate_limited:
            return code, out, err, prompt

        reason = "time limit" if timed_out else "rate/token limit"
        if role == "builder":
            state["resumed_builder"] = True
        save_state(state_file, state)

        if not res_cfg["auto_resume"] or attempt >= res_cfg["max_retries"]:
            print(
                f"\n⏸️ {role.upper()} ({agent_name}) stopped due to {reason} "
                f"(retries exhausted: {attempt}/{res_cfg['max_retries']}).\n"
                f"State saved to {state_file}. Resume manually with:\n"
                f"  python3 scripts/orchestrator.py --config {config_path}{wt_flag} --resume",
                file=sys.stderr,
            )
            sys.exit(3)

        attempt += 1
        if timed_out:
            wait_sec = 5
        else:
            hinted = parse_retry_after(out, err)
            backoff = min(res_cfg["retry_wait"] * (2 ** (attempt - 1)), res_cfg["max_wait"])
            wait_sec = hinted if hinted is not None else backoff

        print(
            f"⚠️ {role.upper()} ({agent_name}) hit {reason}. "
            f"Auto-resuming in {wait_sec}s (attempt {attempt}/{res_cfg['max_retries']})...",
            file=sys.stderr,
        )
        time.sleep(wait_sec)


def build_builder_prompt(
    requirements: str,
    feedback: str | None,
    resumed: bool,
    custom_prompt: str | None,
    handoff: str = "None",
    handoff_path: str = "",
) -> str:
    variables = {
        "requirements": requirements,
        "feedback": feedback or "None",
        "handoff": handoff,
        "handoff_path": handoff_path,
    }
    templated = render_template_if_applicable(custom_prompt, variables)
    if templated is not None:
        if resumed:
            return (
                "NOTE: Your previous session was interrupted. Inspect `git status`, `git diff`, "
                "and the Shared Handoff Memory below first, then continue from the existing workspace state.\n\n"
                + templated
            )
        return templated

    custom_block = f"\n\n=== CUSTOM INSTRUCTIONS ===\n{custom_prompt}" if custom_prompt else ""
    handoff_block = (
        f"\n\n=== SHARED HANDOFF MEMORY ===\n"
        f"Treat this as historical context from prior rounds or another coding agent; verify against current `git status` and `git diff`.\n"
        f"{handoff}\n\n"
        f"Before finishing your turn, update `{handoff_path}` (keep under 100 lines) with: "
        f"Completed, Decisions & Rationale, In-Progress / Next Step, and Blockers."
        if handoff_path
        else ""
    )

    if resumed:
        return (
            "Your previous session was interrupted (rate limit or timeout). "
            "Inspect the current workspace (`git status` and `git diff`) to see what is already implemented, "
            "and complete the remaining work without redoing finished parts."
            f"{custom_block}{handoff_block}\n\n"
            f"=== PREVIOUS QA FEEDBACK (if any) ===\n{feedback or 'None'}\n\n"
            f"=== REQUIREMENTS ===\n{requirements}"
        )
    if feedback is None:
        return (
            "Implement the project according to the following requirement files. "
            "Write clean, modular code and ensure all tests pass."
            f"{custom_block}{handoff_block}\n\n{requirements}"
        )
    return (
        "The QA Evaluator rejected your previous changes. "
        "Fix every issue listed below while staying strictly aligned with the requirements."
        f"{custom_block}{handoff_block}\n\n"
        f"=== QA FEEDBACK ===\n{feedback}\n\n"
        f"=== REQUIREMENTS ===\n{requirements}"
    )


def build_qa_prompt(
    requirements: str,
    full_diff: str,
    test_code: int,
    test_output: str,
    custom_prompt: str | None,
    handoff: str = "None",
) -> str:
    variables = {
        "requirements": requirements,
        "git_diff": full_diff[:15000],
        "test_code": str(test_code),
        "test_output": test_output[-4000:],
        "handoff": handoff,
    }
    templated = render_template_if_applicable(custom_prompt, variables)
    if templated is not None:
        return templated

    custom_block = f"\n\n=== CUSTOM QA CRITERIA ===\n{custom_prompt}\n" if custom_prompt else ""
    return f"""You are a strict QA Evaluator. Review the git diff and test results against the project requirements.

Return ONLY a valid JSON object matching this exact schema (no markdown fences, no extra text):
{{
  "status": "PASS" or "FAIL",
  "summary": "Brief 1-sentence verdict",
  "issues": ["Exact file, line/function, and fix required for each bug or missing requirement"]
}}

Rules:
- If tests failed (exit code != 0), status MUST be "FAIL".
- If any requirement in the specs is missing or partially implemented, status MUST be "FAIL".
- Only return "PASS" if all tests pass and all requirements are satisfied.{custom_block}

=== REQUIREMENTS ===
{variables['requirements']}

=== SHARED HANDOFF MEMORY (for context only; verify against code & tests) ===
{variables['handoff']}

=== TEST COMMAND EXIT CODE: {variables['test_code']} ===
{variables['test_output']}

=== GIT DIFF ===
{variables['git_diff']}
"""


def main():
    parser = argparse.ArgumentParser(description="YAML-Configured Multi-Agent Orchestrator")
    parser.add_argument("--config", default="orchestrator.yaml", help="Path to YAML config file")
    parser.add_argument("--resume", action="store_true", help="Resume from saved state")

    # Optional quick CLI overrides
    parser.add_argument("--builder", default=None, help="Override builder agent")
    parser.add_argument("--builder-model", default=None, help="Override builder model")
    parser.add_argument("--qa", default=None, help="Override QA agent")
    parser.add_argument("--qa-model", default=None, help="Override QA model")
    parser.add_argument("--handoff-file", default=None, help="Path to an external handoff/memory file to seed this run")

    # Worktree overrides
    parser.add_argument("--worktree", dest="worktree", action="store_true", default=None, help="Run inside an isolated git worktree")
    parser.add_argument("--no-worktree", dest="worktree", action="store_false", help="Disable git worktree isolation")
    parser.add_argument("--worktree-branch", default=None, help="Override worktree branch name")
    parser.add_argument("--worktree-path", default=None, help="Override worktree directory path")
    args = parser.parse_args()

    cfg = load_config(args.config)
    cfg.setdefault("worktree", {})
    cfg.setdefault("memory", {"enabled": True, "handoff_file": "handoff.md", "max_chars": 12000})

    if args.builder:
        cfg["roles"]["builder"]["agent"] = args.builder
    if args.builder_model:
        cfg["roles"]["builder"]["model"] = args.builder_model
    if args.qa:
        cfg["roles"]["qa"]["agent"] = args.qa
    if args.qa_model:
        cfg["roles"]["qa"]["model"] = args.qa_model
    if args.handoff_file:
        cfg["memory"]["external_handoff_file"] = args.handoff_file
    if args.worktree is not None:
        cfg["worktree"]["enabled"] = args.worktree
    if args.worktree_branch:
        cfg["worktree"]["branch"] = args.worktree_branch
    if args.worktree_path:
        cfg["worktree"]["path"] = args.worktree_path

    proj = cfg["project"]
    mem_cfg = cfg["memory"]
    repo_root = get_repo_root()
    base_dir = repo_root if repo_root else Path.cwd()

    # Anchor all working files (state, handoff, logs, audit) to the main repo root
    work_dir_rel = proj.get("work_dir", ".orchestrator")
    ignore_mode = proj.get("ignore_mode", "git_exclude")
    ensure_work_dir_ignored(repo_root, work_dir_rel, ignore_mode)

    work_dir = (base_dir / work_dir_rel).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    state_file = work_dir / "state.json"
    log_file = work_dir / "orchestrator.log"

    memory_enabled = bool(mem_cfg.get("enabled", True))
    handoff_file = work_dir / (mem_cfg.get("handoff_file") or "handoff.md")
    handoff_max_chars = int(mem_cfg.get("max_chars", 12000))

    # Load specs, custom prompts, and external handoff BEFORE switching into the worktree
    requirements = load_requirements(proj["specs_dir"])
    builder_custom = resolve_custom_prompt(
        cfg["roles"]["builder"].get("prompt"), cfg["roles"]["builder"].get("prompt_file")
    )
    qa_custom = resolve_custom_prompt(
        cfg["roles"]["qa"].get("prompt"), cfg["roles"]["qa"].get("prompt_file")
    )

    if memory_enabled:
        initialize_handoff(
            handoff_file=handoff_file,
            external_handoff_path=mem_cfg.get("external_handoff_file"),
            resuming=args.resume,
        )

    wt_path = None
    if cfg["worktree"].get("enabled"):
        if not repo_root:
            raise RuntimeError("Worktree mode requires running inside a git repository.")
        wt_path = setup_worktree(repo_root, cfg["worktree"])
        os.chdir(wt_path)

    if args.resume:
        state = load_state(state_file)
        print(f"🔄 Resuming Run {state['run_id']} from Round {state['iteration']}, Phase: {state['phase']}")
    else:
        run_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        state = {
            "run_id": run_id,
            "iteration": 1,
            "phase": "builder",
            "feedback": None,
            "resumed_builder": False,
        }
        save_state(state_file, state)

    audit_run_dir = work_dir / "audit" / f"run_{state['run_id']}"
    audit_run_dir.mkdir(parents=True, exist_ok=True)
    print(f"📁 Audit trail directory: {audit_run_dir}")

    summary_file = audit_run_dir / "run_summary.json"
    if summary_file.exists():
        run_summary = json.loads(summary_file.read_text(encoding="utf-8"))
    else:
        run_summary = {
            "run_id": state["run_id"],
            "started_at": datetime.now(timezone.utc).isoformat(),
            "status": "IN_PROGRESS",
            "builder": cfg["roles"]["builder"]["agent"],
            "builder_model": cfg["roles"]["builder"].get("model"),
            "qa": cfg["roles"]["qa"]["agent"],
            "qa_model": cfg["roles"]["qa"].get("model"),
            "external_handoff_file": mem_cfg.get("external_handoff_file"),
            "worktree_branch": cfg["worktree"].get("branch") if wt_path else None,
            "rounds": [],
        }
        update_run_summary(audit_run_dir, run_summary)

    while state["iteration"] <= proj["max_iters"]:
        i = state["iteration"]
        b_role, q_role = cfg["roles"]["builder"], cfg["roles"]["qa"]
        round_dir = audit_run_dir / f"round_{i:02d}"
        round_dir.mkdir(parents=True, exist_ok=True)

        # --- PHASE 1: BUILDER ---
        if state["phase"] == "builder":
            current_handoff = read_handoff(handoff_file, handoff_max_chars) if memory_enabled else "None"
            if memory_enabled:
                write_audit_file(round_dir / "00_handoff_in.md", current_handoff + "\n")

            print(f"\n[Round {i}] Builder: {b_role['agent']} ({b_role.get('model') or 'default'})...")
            code, out, err, used_prompt = invoke_agent_with_auto_resume(
                role="builder",
                prompt_fn=lambda st: build_builder_prompt(
                    requirements,
                    st["feedback"],
                    st["resumed_builder"],
                    builder_custom,
                    handoff=read_handoff(handoff_file, handoff_max_chars) if memory_enabled else "None",
                    handoff_path=str(handoff_file) if memory_enabled else "",
                ),
                state=state,
                cfg=cfg,
                config_path=args.config,
                state_file=state_file,
            )
            write_audit_file(round_dir / "01_builder_prompt.md", used_prompt)
            write_audit_file(
                round_dir / "02_builder_output.log",
                f"EXIT CODE: {code}\n\n=== STDOUT ===\n{out}\n\n=== STDERR ===\n{err}\n",
            )
            if memory_enabled and handoff_file.exists():
                write_audit_file(
                    round_dir / "02b_handoff_out.md",
                    handoff_file.read_text(encoding="utf-8"),
                )
            if code != 0:
                print(f"Builder exited with error ({code}):\n{err}", file=sys.stderr)

            state["resumed_builder"] = False
            state["phase"] = "qa"
            save_state(state_file, state)

        # --- PHASE 2: DETERMINISTIC TESTS + QA EVALUATOR ---
        if state["phase"] == "qa":
            print(f"[Round {i}] Running tests: `{proj['test_cmd']}`...")
            test_code, test_out, test_err, _ = run_cmd(proj["test_cmd"], timeout=proj["test_timeout"])
            combined_test_output = f"{test_out}\n{test_err}".strip()
            write_audit_file(
                round_dir / "03_test_output.log",
                f"COMMAND: {proj['test_cmd']}\nEXIT CODE: {test_code}\n\n{combined_test_output}\n",
            )

            run_cmd("git add -N .")
            _, diff_out, _, _ = run_cmd("git diff")
            _, status_out, _, _ = run_cmd("git status --short")
            full_diff = f"GIT STATUS:\n{status_out}\n\nGIT DIFF:\n{diff_out}"
            write_audit_file(round_dir / "04_git_diff.patch", full_diff + "\n")

            current_handoff = read_handoff(handoff_file, handoff_max_chars) if memory_enabled else "None"
            print(f"[Round {i}] QA: {q_role['agent']} ({q_role.get('model') or 'default'})...")
            qa_prompt = build_qa_prompt(
                requirements, full_diff, test_code, combined_test_output, qa_custom, handoff=current_handoff
            )
            code, out, err, _ = invoke_agent_with_auto_resume(
                role="qa",
                prompt_fn=lambda _st: qa_prompt,
                state=state,
                cfg=cfg,
                config_path=args.config,
                state_file=state_file,
            )

            verdict = (
                {"status": "FAIL", "issues": [f"QA CLI error: {err}"]}
                if code != 0
                else extract_json(out)
            )
            print(f"[Round {i}] Verdict: {verdict.get('status')} — {verdict.get('summary', '')}")

            write_audit_file(round_dir / "05_qa_verdict.json", json.dumps(verdict, indent=2) + "\n")
            issues_md = "\n".join(f"- {issue}" for issue in verdict.get("issues", [])) or "- None"
            feedback_doc = (
                f"# Round {i} QA Findings\n\n"
                f"- **Status:** {verdict.get('status')}\n"
                f"- **Summary:** {verdict.get('summary', '')}\n"
                f"- **Test Exit Code:** {test_code}\n"
                f"- **Builder:** {b_role['agent']} ({b_role.get('model') or 'default'})\n"
                f"- **QA:** {q_role['agent']} ({q_role.get('model') or 'default'})\n\n"
                f"## Issues\n{issues_md}\n"
            )
            write_audit_file(round_dir / "06_qa_feedback.md", feedback_doc)

            with open(log_file, "a", encoding="utf-8") as log:
                log.write(f"\n--- RUN {state['run_id']} | ROUND {i} ({b_role['agent']} -> {q_role['agent']}) ---\n")
                log.write(f"VERDICT: {json.dumps(verdict, indent=2)}\n")

            run_summary["rounds"].append({
                "round": i,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "test_exit_code": test_code,
                "verdict": verdict.get("status"),
                "summary": verdict.get("summary", ""),
                "issue_count": len(verdict.get("issues", [])),
            })

            if verdict.get("status") == "PASS" and test_code == 0:
                run_summary["status"] = "PASS"
                update_run_summary(audit_run_dir, run_summary)
                state_file.unlink(missing_ok=True)
                print(f"\n✅ QA PASSED! Full audit trail saved at: {audit_run_dir}")
                if repo_root and wt_path:
                    finalize_worktree(repo_root, wt_path, cfg["worktree"])
                sys.exit(0)

            update_run_summary(audit_run_dir, run_summary)
            state["feedback"] = f"Test Exit Code: {test_code}\nIssues to fix:\n{issues_md}"
            state["iteration"] += 1
            state["phase"] = "builder"
            save_state(state_file, state)

    run_summary["status"] = "MAX_ITERS_REACHED"
    update_run_summary(audit_run_dir, run_summary)
    print(f"\n⚠️ Reached max iterations ({proj['max_iters']}) without PASS. Audit saved at: {audit_run_dir}")
    sys.exit(1)


if __name__ == "__main__":
    main()
