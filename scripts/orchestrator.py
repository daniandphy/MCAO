import argparse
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


def build_agent_cmd(
    agent_cfg: dict,
    prompt: str,
    model: str | None,
    effort: str | None = None,
) -> list[str]:
    """Expand {prompt}, {model_args}, and {effort_args} placeholders into a subprocess argument list."""
    cmd = []
    model_args = agent_cfg.get("model_args", [])
    effort_args = agent_cfg.get("effort_args", [])
    for token in agent_cfg["cmd"]:
        if token == "{model_args}":
            if model:
                cmd.extend(arg.replace("{model}", str(model)) for arg in model_args)
        elif token == "{effort_args}":
            if effort and effort_args:
                cmd.extend(arg.replace("{effort}", str(effort)) for arg in effort_args)
        else:
            cmd.append(token.replace("{prompt}", prompt))
    return cmd


def format_role_label(role_cfg: dict) -> str:
    agent = role_cfg["agent"]
    parts = [role_cfg.get("model") or "default"]
    if role_cfg.get("effort"):
        parts.append(f"effort={role_cfg['effort']}")
    return f"{agent} ({', '.join(parts)})"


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


def get_git_head(cwd: str | Path | None = None) -> str | None:
    code, sha, _, _ = run_cmd(["git", "rev-parse", "HEAD"], cwd=cwd)
    return sha if code == 0 and sha else None


def commit_phase_checkpoint(phase_id: str, phase_name: str, cwd: str | Path | None = None) -> str | None:
    """Commit passing changes for a completed phase and return the new HEAD SHA."""
    _, status_out, _, _ = run_cmd(["git", "status", "--porcelain"], cwd=cwd)
    if not status_out:
        print(f"ℹ️ No uncommitted changes to commit for phase '{phase_id}'.")
        return get_git_head(cwd=cwd)

    run_cmd(["git", "add", "-A"], cwd=cwd)
    msg = f"chore(orchestrator): {phase_id} ({phase_name}) passed"
    c_code, _, c_err, _ = run_cmd(["git", "commit", "-m", msg], cwd=cwd)
    if c_code == 0:
        sha = get_git_head(cwd=cwd)
        print(f"📦 Committed phase checkpoint [{phase_id}] -> {sha[:8] if sha else 'HEAD'}")
        return sha
    print(f"⚠️ Could not commit phase checkpoint '{phase_id}': {c_err}", file=sys.stderr)
    return get_git_head(cwd=cwd)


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
        return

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


def sanitize_phase_id(raw_id: str | None, idx: int) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", (raw_id or "").strip().lower()).strip("_")
    return cleaned or f"phase_{idx:02d}"


def normalize_phases(cfg: dict, raw_phases_override: list[dict] | None = None) -> list[dict]:
    """Return a normalized list of phases (or a single default phase when empty)."""
    proj = cfg["project"]
    pe_cfg = cfg.get("phase_extraction") or {}
    default_auto_commit = bool(pe_cfg.get("auto_commit", True))
    raw_phases = raw_phases_override if raw_phases_override is not None else (cfg.get("phases") or [])

    if not raw_phases:
        return [{
            "id": "default",
            "name": "Full Project",
            "scope": "Implement and verify all project requirements.",
            "reference_paths": proj.get("reference_paths") or ([proj["specs_dir"]] if proj.get("specs_dir") else []),
            "test_cmd": proj["test_cmd"],
            "max_iters": int(proj["max_iters"]),
            "auto_commit": False,
            "diff_against_base": True,
            "is_multi_phase": False,
        }]

    normalized = []
    seen_ids = set()
    for idx, p in enumerate(raw_phases, start=1):
        pid = sanitize_phase_id(p.get("id"), idx)
        if pid in seen_ids:
            pid = f"{pid}_{idx:02d}"
        seen_ids.add(pid)
        normalized.append({
            "id": pid,
            "name": (p.get("name") or pid).strip(),
            "scope": (p.get("scope") or f"Implement and verify {p.get('name') or pid}.").strip(),
            "reference_paths": p.get("reference_paths") or ([p["specs_dir"]] if p.get("specs_dir") else (proj.get("reference_paths") or ([proj["specs_dir"]] if proj.get("specs_dir") else []))),
            "test_cmd": p.get("test_cmd") or proj["test_cmd"],
            "max_iters": int(p.get("max_iters") or proj["max_iters"]),
            "auto_commit": bool(p.get("auto_commit", default_auto_commit)),
            "diff_against_base": bool(p.get("diff_against_base", True)),
            "is_multi_phase": True,
        })
    return normalized


def build_phase_extraction_prompt(
    requirements: str,
    builder_custom: str | None,
    handoff: str,
    max_phases: int,
    custom_extraction_prompt: str | None = None,
) -> str:
    variables = {
        "requirements": requirements,
        "builder_instructions": builder_custom or "None",
        "handoff": handoff,
        "max_phases": str(max_phases),
    }
    templated = render_template_if_applicable(custom_extraction_prompt, variables)
    if templated is not None:
        return templated

    extra_block = (
        f"\n\n=== ADDITIONAL DECOMPOSITION INSTRUCTIONS ===\n{custom_extraction_prompt}"
        if custom_extraction_prompt
        else ""
    )
    builder_block = (
        f"\n\n=== BUILDER ASSIGNMENT / REFERENCE CONTEXT ===\n{builder_custom[:12000]}"
        if builder_custom
        else ""
    )
    return f"""You are running a **READ-ONLY PRE-BUILD PHASE EXTRACTION** step.

Your job is to inspect the requirement files (including any referenced PDFs or docs on disk) and the current repository state, then decompose the project into an ordered sequence of independently testable implementation phases.

CRITICAL RULES:
1. DO NOT create, edit, or delete any repository files during this pre-build step.
2. Produce between 1 and {max_phases} sequential phases. Every phase must build cleanly on the previous phase and have concrete, testable deliverables so a QA Evaluator can PASS/FAIL it without requiring later phases.
3. If the requirements already define explicit increments/phases/milestones, follow them closely.
4. Return ONLY a single valid JSON object (no markdown fences, no extra prose) matching this exact schema:
{{
  "rationale": "1-2 sentence summary of the decomposition strategy",
  "phases": [
    {{
      "id": "phase_01_short_slug",
      "name": "Phase 1: Concise Title",
      "scope": "Bulleted list of exact deliverables, modules, and acceptance tests required to pass this phase",
      "test_cmd": null
    }}
  ]
}}{extra_block}

=== REQUIREMENTS ===
{requirements}

=== SHARED HANDOFF MEMORY (if starting mid-project) ===
{handoff}{builder_block}
"""


def parse_extracted_phases(raw_text: str, max_phases: int) -> tuple[str, list[dict]]:
    """Parse Builder's JSON response into (rationale, list_of_phase_dicts)."""
    match = re.search(r"\{.*\}", raw_text, re.DOTALL)
    if not match:
        raise ValueError(f"Phase extraction did not return a JSON object: {raw_text[:400]}")
    data = json.loads(match.group(0))
    phases = data.get("phases")
    if not isinstance(phases, list) or not phases:
        raise ValueError(f"Phase extraction JSON missing non-empty 'phases' list: {raw_text[:400]}")

    cleaned = []
    for idx, item in enumerate(phases[:max_phases], start=1):
        if not isinstance(item, dict):
            continue
        cleaned.append({
            "id": sanitize_phase_id(item.get("id"), idx),
            "name": str(item.get("name") or f"Phase {idx}").strip(),
            "scope": str(item.get("scope") or "").strip(),
            "test_cmd": item.get("test_cmd") or None,
        })
    if not cleaned:
        raise ValueError("Phase extraction produced zero valid phase entries.")
    return str(data.get("rationale") or "").strip(), cleaned


def format_phase_scope_text(phase_cfg: dict, phase_idx: int, total_phases: int, completed_ids: list[str]) -> str:
    completed_str = ", ".join(completed_ids) if completed_ids else "None yet"
    return (
        f"- **Phase:** {phase_idx + 1} of {total_phases} — `{phase_cfg['id']}` ({phase_cfg['name']})\n"
        f"- **Completed Prior Phases:** {completed_str}\n\n"
        f"{phase_cfg['scope']}"
    )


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


def resolve_requirement_paths(paths: list[str] | str | None, base_dir: Path | None = None) -> str:
    """
    Format-agnostic requirement/reference resolver.
    Accepts one or more file or directory paths, resolves them to absolute paths
    (before any worktree chdir), and returns a clean path inventory for the agent.
    Never reads file contents in Python, so any format (PDF, MD, JSON, images, etc.) works.
    """
    if not paths:
        return "None"
    raw_list = [paths] if isinstance(paths, str) else list(paths)
    anchor = base_dir if base_dir is not None else Path.cwd()

    sections = []
    total_files = 0
    for raw in raw_list:
        if not raw:
            continue
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = (anchor / p).resolve()
        else:
            p = p.resolve()

        if not p.exists():
            raise FileNotFoundError(f"Requirement/reference path not found: '{raw}' (resolved: '{p}')")

        if p.is_file():
            sections.append(f"- {p}")
            total_files += 1
        elif p.is_dir():
            files = sorted(f for f in p.rglob("*") if f.is_file() and not any(part.startswith(".") for part in f.relative_to(p).parts))
            if not files:
                sections.append(f"Directory: {p} (empty)")
            else:
                listing = "\n".join(f"  - {f}" for f in files)
                sections.append(f"Directory: {p}\n{listing}")
                total_files += len(files)

    if total_files == 0 and not sections:
        raise FileNotFoundError(f"No requirement/reference paths configured or found: {raw_list}")

    return "\n\n".join(sections)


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
    command_role: str | None = None,
):
    role_cfg = cfg["roles"][role]
    agent_name = role_cfg["agent"]
    model = role_cfg.get("model")
    effort = role_cfg.get("effort")
    res_cfg = cfg["resilience"]
    wt_flag = " --worktree" if cfg.get("worktree", {}).get("enabled") else ""
    profile_key = command_role or role

    if agent_name not in cfg["agents"]:
        raise ValueError(f"Unknown agent '{agent_name}'. Defined in YAML: {list(cfg['agents'])}")
    agent_role_cfg = cfg["agents"][agent_name][profile_key]

    attempt = 0
    while True:
        prompt = prompt_fn(state)
        cmd = build_agent_cmd(agent_role_cfg, prompt, model, effort)
        code, out, err, timed_out = run_cmd(cmd, timeout=res_cfg["agent_timeout"])
        rate_limited = (not timed_out) and hit_token_or_rate_limit(
            out, err, res_cfg.get("limit_patterns", [])
        )

        if not timed_out and not rate_limited:
            return code, out, err, prompt

        reason = "time limit" if timed_out else "rate/token limit"
        if role == "builder" and state.get("phase") == "builder":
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
    phase_scope: str = "",
    is_multi_phase: bool = False,
) -> str:
    variables = {
        "requirements": requirements,
        "feedback": feedback or "None",
        "handoff": handoff,
        "handoff_path": handoff_path,
        "phase_scope": phase_scope or "Full project implementation.",
    }
    templated = render_template_if_applicable(custom_prompt, variables)
    if templated is not None:
        prefix = ""
        if is_multi_phase and "{phase_scope}" not in (custom_prompt or ""):
            prefix += f"=== ACTIVE PHASE SCOPE ===\n{phase_scope}\n\n"
        if resumed:
            prefix += (
                "NOTE: Your previous session was interrupted. Inspect `git status`, `git diff`, "
                "and the Shared Handoff Memory below first, then continue from the existing workspace state.\n\n"
            )
        return prefix + templated

    phase_block = f"\n\n=== ACTIVE PHASE SCOPE ===\n{phase_scope}" if is_multi_phase else ""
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
            f"{phase_block}{custom_block}{handoff_block}\n\n"
            f"=== PREVIOUS QA FEEDBACK (if any) ===\n{feedback or 'None'}\n\n"
            f"=== REQUIREMENTS ===\n{requirements}"
        )
    if feedback is None:
        return (
            "Implement the project according to the active phase scope and requirement files below. "
            "Write clean, modular code and ensure all tests pass."
            f"{phase_block}{custom_block}{handoff_block}\n\n{requirements}"
        )
    return (
        "The QA Evaluator rejected your previous changes. "
        "Fix every issue listed below while staying strictly aligned with the active phase scope and requirements."
        f"{phase_block}{custom_block}{handoff_block}\n\n"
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
    phase_scope: str = "",
    is_multi_phase: bool = False,
    max_diff_chars: int = 25000,
) -> str:
    variables = {
        "requirements": requirements,
        "git_diff": full_diff[:max_diff_chars],
        "test_code": str(test_code),
        "test_output": test_output[-4000:],
        "handoff": handoff,
        "phase_scope": phase_scope or "Full project audit.",
    }
    templated = render_template_if_applicable(custom_prompt, variables)
    if templated is not None:
        if is_multi_phase and "{phase_scope}" not in (custom_prompt or ""):
            return (
                f"=== ACTIVE PHASE SCOPE (AUDIT ONLY THIS PHASE + REGRESSIONS) ===\n"
                f"{phase_scope}\n\n" + templated
            )
        return templated

    phase_block = (
        f"\n\n=== ACTIVE PHASE SCOPE (AUDIT BOUNDARY) ===\n"
        f"Evaluate strictly against this phase's scope plus regressions on prior phases. "
        f"Do NOT fail this phase because later phases are not yet built.\n{phase_scope}\n"
        if is_multi_phase
        else ""
    )
    custom_block = f"\n\n=== CUSTOM QA CRITERIA ===\n{custom_prompt}\n" if custom_prompt else ""
    return f"""You are a strict QA Evaluator. Review the git diff and test results against the active phase scope and project requirements.

Return ONLY a valid JSON object matching this exact schema (no markdown fences, no extra text):
{{
  "status": "PASS" or "FAIL",
  "summary": "Brief 1-sentence verdict",
  "issues": ["Exact file, line/function, and fix required for each bug or missing requirement"]
}}

Rules:
- If tests failed (exit code != 0), status MUST be "FAIL".
- If any requirement in the active phase scope is missing or partially implemented, status MUST be "FAIL".
- Only return "PASS" if all tests pass and all active phase requirements are satisfied.{phase_block}{custom_block}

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
    parser.add_argument("--builder-effort", default=None, help="Override builder effort level (e.g., ultracode, high)")
    parser.add_argument("--qa", default=None, help="Override QA agent")
    parser.add_argument("--qa-model", default=None, help="Override QA model")
    parser.add_argument("--qa-effort", default=None, help="Override QA effort level (e.g., high, medium)")
    parser.add_argument("--handoff-file", default=None, help="Path to an external handoff/memory file to seed this run")
    parser.add_argument("--from-phase", default=None, help="Start a fresh run from a specific phase ID")

    # Auto phase extraction overrides
    parser.add_argument("--auto-phases", dest="auto_phases", action="store_true", default=None, help="Enable pre-build automatic phase extraction by Builder")
    parser.add_argument("--no-auto-phases", dest="auto_phases", action="store_false", help="Disable pre-build automatic phase extraction")
    parser.add_argument("--max-phases", type=int, default=None, help="Max phases to extract in pre-build step")
    parser.add_argument("--re-extract-phases", action="store_true", help="Force phase extraction even if `phases:` is defined in YAML")

    # Worktree overrides
    parser.add_argument("--worktree", dest="worktree", action="store_true", default=None, help="Run inside an isolated git worktree")
    parser.add_argument("--no-worktree", dest="worktree", action="store_false", help="Disable git worktree isolation")
    parser.add_argument("--worktree-branch", default=None, help="Override worktree branch name")
    parser.add_argument("--worktree-path", default=None, help="Override worktree directory path")
    args = parser.parse_args()

    cfg = load_config(args.config)
    cfg.setdefault("worktree", {})
    cfg.setdefault("memory", {"enabled": True, "handoff_file": "handoff.md", "max_chars": 12000})
    cfg.setdefault("phase_extraction", {"enabled": False, "max_phases": 8, "auto_commit": True, "override_existing": False})

    if args.builder:
        cfg["roles"]["builder"]["agent"] = args.builder
    if args.builder_model:
        cfg["roles"]["builder"]["model"] = args.builder_model
    if args.builder_effort:
        cfg["roles"]["builder"]["effort"] = args.builder_effort
    if args.qa:
        cfg["roles"]["qa"]["agent"] = args.qa
    if args.qa_model:
        cfg["roles"]["qa"]["model"] = args.qa_model
    if args.qa_effort:
        cfg["roles"]["qa"]["effort"] = args.qa_effort
    if args.handoff_file:
        cfg["memory"]["external_handoff_file"] = args.handoff_file
    if args.auto_phases is not None:
        cfg["phase_extraction"]["enabled"] = args.auto_phases
    if args.max_phases is not None:
        cfg["phase_extraction"]["max_phases"] = args.max_phases
    if args.re_extract_phases:
        cfg["phase_extraction"]["enabled"] = True
        cfg["phase_extraction"]["override_existing"] = True
    if args.worktree is not None:
        cfg["worktree"]["enabled"] = args.worktree
    if args.worktree_branch:
        cfg["worktree"]["branch"] = args.worktree_branch
    if args.worktree_path:
        cfg["worktree"]["path"] = args.worktree_path

    proj = cfg["project"]
    mem_cfg = cfg["memory"]
    pe_cfg = cfg["phase_extraction"]
    max_diff_chars = int(proj.get("max_diff_chars", 25000))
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

    # Resolve base reference/spec paths BEFORE switching into the worktree
    base_ref_paths = proj.get("reference_paths") or ([proj["specs_dir"]] if proj.get("specs_dir") else [])
    base_requirements = resolve_requirement_paths(base_ref_paths, base_dir=Path.cwd())
    builder_custom = resolve_custom_prompt(
        cfg["roles"]["builder"].get("prompt"), cfg["roles"]["builder"].get("prompt_file")
    )
    qa_custom = resolve_custom_prompt(
        cfg["roles"]["qa"].get("prompt"), cfg["roles"]["qa"].get("prompt_file")
    )
    extraction_custom = resolve_custom_prompt(
        pe_cfg.get("prompt"), pe_cfg.get("prompt_file")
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

    # Determine whether pre-build phase extraction should run on a fresh run
    should_extract = (
        bool(pe_cfg.get("enabled", False))
        and (bool(pe_cfg.get("override_existing", False)) or not (cfg.get("phases") or []))
    )

    if args.resume:
        state = load_state(state_file)
        state.setdefault("phase_index", 0)
        state.setdefault("phase_base_sha", None)
        state.setdefault("completed_phases", [])
        state.setdefault("extracted_phases", None)
        print(f"🔄 Resuming Run {state['run_id']} (step: {state['phase']})")
    else:
        run_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        state = {
            "run_id": run_id,
            "phase_index": 0,
            "phase_base_sha": None,
            "completed_phases": [],
            "extracted_phases": None,
            "iteration": 1,
            "phase": "phase_extraction" if should_extract else "builder",
            "feedback": None,
            "resumed_builder": False,
        }
        save_state(state_file, state)

    audit_run_dir = work_dir / "audit" / f"run_{state['run_id']}"
    audit_run_dir.mkdir(parents=True, exist_ok=True)
    print(f"📁 Audit trail directory: {audit_run_dir}")

    # --- PRE-BUILD STEP: AUTO PHASE EXTRACTION BY BUILDER ---
    if state["phase"] == "phase_extraction":
        max_phases = int(pe_cfg.get("max_phases", 8))
        b_role = cfg["roles"]["builder"]
        print(f"\n🧩 [Pre-Build] Extracting up to {max_phases} phases using Builder: {format_role_label(b_role)}...")

        current_handoff = read_handoff(handoff_file, handoff_max_chars) if memory_enabled else "None"
        extraction_prompt = build_phase_extraction_prompt(
            requirements=base_requirements,
            builder_custom=builder_custom,
            handoff=current_handoff,
            max_phases=max_phases,
            custom_extraction_prompt=extraction_custom,
        )
        write_audit_file(audit_run_dir / "00_phase_extraction_prompt.md", extraction_prompt)

        code, out, err, _ = invoke_agent_with_auto_resume(
            role="builder",
            prompt_fn=lambda _st: extraction_prompt,
            state=state,
            cfg=cfg,
            config_path=args.config,
            state_file=state_file,
        )
        write_audit_file(
            audit_run_dir / "00_phase_extraction_output.log",
            f"EXIT CODE: {code}\n\n=== STDOUT ===\n{out}\n\n=== STDERR ===\n{err}\n",
        )
        if code != 0:
            raise RuntimeError(f"Pre-build phase extraction failed (exit {code}): {err or out[:400]}")

        rationale, extracted = parse_extracted_phases(out, max_phases)
        state["extracted_phases"] = extracted
        state["phase"] = "builder"
        save_state(state_file, state)

        write_audit_file(
            audit_run_dir / "00_extracted_phases.json",
            json.dumps({"rationale": rationale, "phases": extracted}, indent=2) + "\n",
        )
        md_lines = [f"# Auto-Extracted Build Phases\n", f"**Rationale:** {rationale or 'N/A'}\n"]
        for idx, ep in enumerate(extracted, start=1):
            md_lines.append(f"## {idx}. `{ep['id']}` — {ep['name']}\n\n{ep['scope']}\n")
        write_audit_file(audit_run_dir / "00_extracted_phases.md", "\n".join(md_lines))
        print(f"✅ Extracted {len(extracted)} phases: {[p['id'] for p in extracted]}")

    # Resolve final normalized phase list (from extracted phases or YAML)
    phases = normalize_phases(cfg, raw_phases_override=state.get("extracted_phases"))

    # Apply --from-phase on fresh runs after phases are known
    if (not args.resume) and args.from_phase:
        ids = [p["id"] for p in phases]
        if args.from_phase not in ids:
            raise ValueError(f"Unknown --from-phase '{args.from_phase}'. Available: {ids}")
        start_idx = ids.index(args.from_phase)
        state["phase_index"] = start_idx
        state["completed_phases"] = ids[:start_idx]
        save_state(state_file, state)

    # Resolve any per-phase reference_paths (fall back to base_requirements)
    base_key = tuple(base_ref_paths)
    phase_requirements = {base_key: base_requirements}
    for p in phases:
        key = tuple(p["reference_paths"])
        if key not in phase_requirements:
            phase_requirements[key] = resolve_requirement_paths(p["reference_paths"], base_dir=base_dir)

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
            "builder_effort": cfg["roles"]["builder"].get("effort"),
            "qa": cfg["roles"]["qa"]["agent"],
            "qa_model": cfg["roles"]["qa"].get("model"),
            "qa_effort": cfg["roles"]["qa"].get("effort"),
            "external_handoff_file": mem_cfg.get("external_handoff_file"),
            "worktree_branch": cfg["worktree"].get("branch") if wt_path else None,
            "auto_extracted_phases": state.get("extracted_phases") is not None,
            "phase_ids": [p["id"] for p in phases],
            "total_phases": len(phases),
            "completed_phases": list(state["completed_phases"]),
            "rounds": [],
        }
        update_run_summary(audit_run_dir, run_summary)

    # --- OUTER LOOP: PHASES ---
    while state["phase_index"] < len(phases):
        p_idx = state["phase_index"]
        p_cfg = phases[p_idx]
        requirements = phase_requirements[tuple(p_cfg["reference_paths"])]
        phase_scope_text = format_phase_scope_text(p_cfg, p_idx, len(phases), state["completed_phases"])

        if not state.get("phase_base_sha"):
            state["phase_base_sha"] = get_git_head()
            save_state(state_file, state)

        if p_cfg["is_multi_phase"]:
            print(f"\n==================== PHASE {p_idx + 1}/{len(phases)}: {p_cfg['name']} ({p_cfg['id']}) ====================")
            phase_audit_root = audit_run_dir / f"phase_{p_idx + 1:02d}_{p_cfg['id']}"
        else:
            phase_audit_root = audit_run_dir

        phase_passed = False

        # --- INNER LOOP: BUILDER <-> QA ---
        while state["iteration"] <= p_cfg["max_iters"]:
            i = state["iteration"]
            b_role, q_role = cfg["roles"]["builder"], cfg["roles"]["qa"]
            round_dir = phase_audit_root / f"round_{i:02d}"
            round_dir.mkdir(parents=True, exist_ok=True)
            tag = f"[{p_cfg['id']} | Round {i}]" if p_cfg["is_multi_phase"] else f"[Round {i}]"

            # --- STEP 1: BUILDER ---
            if state["phase"] == "builder":
                current_handoff = read_handoff(handoff_file, handoff_max_chars) if memory_enabled else "None"
                if memory_enabled:
                    write_audit_file(round_dir / "00_handoff_in.md", current_handoff + "\n")

                print(f"\n{tag} Builder: {format_role_label(b_role)}...")
                code, out, err, used_prompt = invoke_agent_with_auto_resume(
                    role="builder",
                    prompt_fn=lambda st: build_builder_prompt(
                        requirements,
                        st["feedback"],
                        st["resumed_builder"],
                        builder_custom,
                        handoff=read_handoff(handoff_file, handoff_max_chars) if memory_enabled else "None",
                        handoff_path=str(handoff_file) if memory_enabled else "",
                        phase_scope=phase_scope_text,
                        is_multi_phase=p_cfg["is_multi_phase"],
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

            # --- STEP 2: DETERMINISTIC TESTS + QA EVALUATOR ---
            if state["phase"] == "qa":
                print(f"{tag} Running tests: `{p_cfg['test_cmd']}`...")
                test_code, test_out, test_err, _ = run_cmd(p_cfg["test_cmd"], timeout=proj["test_timeout"])
                combined_test_output = f"{test_out}\n{test_err}".strip()
                write_audit_file(
                    round_dir / "03_test_output.log",
                    f"COMMAND: {p_cfg['test_cmd']}\nEXIT CODE: {test_code}\n\n{combined_test_output}\n",
                )

                run_cmd("git add -N .")
                base_sha = state.get("phase_base_sha")
                if base_sha and p_cfg["diff_against_base"]:
                    _, diff_out, _, _ = run_cmd(["git", "diff", base_sha])
                else:
                    _, diff_out, _, _ = run_cmd("git diff")
                _, status_out, _, _ = run_cmd("git status --short")
                full_diff = (
                    f"DIFF BASE: {base_sha or 'working-tree'}\n"
                    f"GIT STATUS:\n{status_out}\n\nGIT DIFF:\n{diff_out}"
                )
                write_audit_file(round_dir / "04_git_diff.patch", full_diff + "\n")

                current_handoff = read_handoff(handoff_file, handoff_max_chars) if memory_enabled else "None"
                print(f"{tag} QA: {format_role_label(q_role)}...")
                qa_prompt = build_qa_prompt(
                    requirements,
                    full_diff,
                    test_code,
                    combined_test_output,
                    qa_custom,
                    handoff=current_handoff,
                    phase_scope=phase_scope_text,
                    is_multi_phase=p_cfg["is_multi_phase"],
                    max_diff_chars=max_diff_chars,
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
                print(f"{tag} Verdict: {verdict.get('status')} — {verdict.get('summary', '')}")

                write_audit_file(round_dir / "05_qa_verdict.json", json.dumps(verdict, indent=2) + "\n")
                issues_md = "\n".join(f"- {issue}" for issue in verdict.get("issues", [])) or "- None"
                feedback_doc = (
                    f"# {p_cfg['name']} — Round {i} QA Findings\n\n"
                    f"- **Phase ID:** {p_cfg['id']}\n"
                    f"- **Status:** {verdict.get('status')}\n"
                    f"- **Summary:** {verdict.get('summary', '')}\n"
                    f"- **Test Exit Code:** {test_code}\n"
                    f"- **Builder:** {format_role_label(b_role)}\n"
                    f"- **QA:** {format_role_label(q_role)}\n\n"
                    f"## Issues\n{issues_md}\n"
                )
                write_audit_file(round_dir / "06_qa_feedback.md", feedback_doc)

                with open(log_file, "a", encoding="utf-8") as log:
                    log.write(
                        f"\n--- RUN {state['run_id']} | PHASE {p_cfg['id']} | ROUND {i} "
                        f"({format_role_label(b_role)} -> {format_role_label(q_role)}) ---\n"
                    )
                    log.write(f"VERDICT: {json.dumps(verdict, indent=2)}\n")

                run_summary["rounds"].append({
                    "phase_id": p_cfg["id"],
                    "round": i,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "test_exit_code": test_code,
                    "verdict": verdict.get("status"),
                    "summary": verdict.get("summary", ""),
                    "issue_count": len(verdict.get("issues", [])),
                })

                if verdict.get("status") == "PASS" and test_code == 0:
                    phase_passed = True
                    if p_cfg["is_multi_phase"]:
                        print(f"\n✅ Phase '{p_cfg['id']}' PASSED!")
                        if p_cfg["auto_commit"]:
                            commit_phase_checkpoint(p_cfg["id"], p_cfg["name"])
                    state["completed_phases"].append(p_cfg["id"])
                    run_summary["completed_phases"] = list(state["completed_phases"])
                    update_run_summary(audit_run_dir, run_summary)
                    break

                update_run_summary(audit_run_dir, run_summary)
                state["feedback"] = f"Test Exit Code: {test_code}\nIssues to fix:\n{issues_md}"
                state["iteration"] += 1
                state["phase"] = "builder"
                save_state(state_file, state)

        if not phase_passed:
            run_summary["status"] = f"MAX_ITERS_REACHED_IN_{p_cfg['id']}"
            update_run_summary(audit_run_dir, run_summary)
            print(
                f"\n⚠️ Reached max iterations ({p_cfg['max_iters']}) in phase '{p_cfg['id']}' without PASS. "
                f"Audit saved at: {audit_run_dir}"
            )
            sys.exit(1)

        # Advance to next phase
        state["phase_index"] += 1
        state["phase_base_sha"] = None
        state["iteration"] = 1
        state["phase"] = "builder"
        state["feedback"] = None
        state["resumed_builder"] = False
        save_state(state_file, state)

    run_summary["status"] = "PASS"
    update_run_summary(audit_run_dir, run_summary)
    state_file.unlink(missing_ok=True)
    print(f"\n🎉 ALL PHASES PASSED! Full audit trail saved at: {audit_run_dir}")
    if repo_root and wt_path:
        finalize_worktree(repo_root, wt_path, cfg["worktree"])
    sys.exit(0)


if __name__ == "__main__":
    main()
