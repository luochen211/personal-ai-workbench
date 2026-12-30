"""高难 issue 双模型对比（Compare / Best-of-N）：为同一条 issue 开多路隔离 worktree 并行试做、对比 Diff 与测试结果、采纳胜出方案并安全清理落选工作区。

核心边界（全程本地隔离，绝对不写 GitHub）：
- 不打 agent 标签、不 git push、不开 PR、不发 GitHub 评论。
- 准入把关复用本地项目配置校验（拒绝未登记、无推送权限上游仓库）、snooze.refusal（拒绝暂不处理）和 issue OPEN 校验。
- 数据持久化至数据目录 `compares.json`（文件权限 0o600，文件锁 + 原子写），运行日志存 `compare-logs/<id>-<slot>.log`，对外返回的日志与差异均经 `run_detail.mask()` 脱敏。
- 清理或淘汰工作区严禁 `rm -rf`：统一整目录移入 `_trash_root() / YYYYMMDD`（可通过 `WORKBENCH_TRASH` 配置，默认 `~/.personal-ai-workbench/trash`），追加 `清单.md`，再在主仓库执行 `git worktree prune`。
"""
from __future__ import annotations

import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from . import agent_watch, run_detail, snooze
from .errors import APIError


def _worktrees_root() -> Path:
    return Path(os.environ.get("WORKBENCH_WORKTREES") or (Path.home() / ".personal-ai-workbench" / "worktrees"))


def _trash_root() -> Path:
    return Path(os.environ.get("WORKBENCH_TRASH") or (Path.home() / ".personal-ai-workbench" / "trash"))


def _project_of(projects, repo):
    return next((p for p in projects or [] if (p.get("github") or "").lower() == str(repo).lower()), None)


def _project_refusal(project) -> str:
    if not project:
        return "这个仓库不在登记的项目里"
    if project.get("issue_scope") == "mine" and project.get("push_access") is not True:
        return "上游仓库你没有推送权限（登记里没写 push_access = true），不在本地开对比工作区"
    return ""


def _has_ref(cwd, ref) -> bool:
    return subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", ref],
        cwd=cwd, capture_output=True,
    ).returncode == 0


def _main_branch(project, cwd) -> str:
    named = (project.get("main_branch") or "").strip()
    if named:
        if not _has_ref(cwd, f"refs/remotes/origin/{named}"):
            raise ValueError(f"远端没有项目登记的主线 {named}")
        return named
    out = subprocess.run(
        ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
        cwd=cwd, capture_output=True, text=True,
    )
    if out.returncode == 0 and out.stdout.strip().startswith("origin/"):
        return out.stdout.strip().split("/", 1)[1]
    for name in ("main", "master"):
        if _has_ref(cwd, f"refs/remotes/origin/{name}"):
            return name
    raise ValueError("判断不出项目主线分支，请在 projects.toml 写明 main_branch")

FILE = "compares.json"
LOGS_DIR = "compare-logs"
DIFF_LIMIT = 200_000
LOG_TAIL_BYTES = 16_384
TEST_TAIL_CHARS = 4_000
UNTRACKED_MAX_BYTES = 512_000
GIT_TIMEOUT = 30
TEST_TIMEOUT = 300
MIN_CANDIDATES = 2
MAX_CANDIDATES = 3
RUNNERS = ("claude", "codex")

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{3,40}$")
SLOT_RE = re.compile(r"^[a-z0-9]{1,12}$")
SUBJECT_RE = re.compile(r"^([A-Za-z0-9][\w.-]*/[A-Za-z0-9][\w.-]*)#([1-9][0-9]*)$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,99}$")

SHELL_META_RE = re.compile(r"[;&|`$><\r\n\x00]")
ALLOWED_BARE_TEST_RUNNERS = frozenset({
    "pytest", "python", "python3", "npm", "npx", "pnpm", "yarn",
    "node", "go", "cargo", "make", "vitest", "jest",
})
PYTHON_EXE_RE = re.compile(r"^python(?:3(?:\.[0-9]+)?)?$")
ALLOWED_PYTHON_TEST_MODULES = frozenset({"pytest", "unittest", "doctest", "coverage", "nose2"})
ALLOWED_PYTHON_PRE_FLAGS = frozenset({"-u", "-B", "-O", "-OO", "-s", "-S", "-E", "-I", "-v", "-q"})
ALLOWED_NPX_TOOLS = frozenset({"vitest", "jest", "tsc", "eslint", "mocha", "ava", "playwright"})
SAFE_SCRIPT_NAME_RE = re.compile(r"^(?:test|check|lint|typecheck)(?:[:_-][A-Za-z0-9._-]+)?$")
SAFE_MAKE_TARGET_RE = re.compile(r"^(?:test|check|lint|typecheck)(?:[-_][A-Za-z0-9._-]+)?$")

DEFAULT_PRESET = "opus-vs-codex"
PRESETS = [
    {
        "id": "opus-vs-codex",
        "label": "Claude Opus vs Codex（默认）",
        "candidates": [
            {"slot": "a", "label": "方案 A · Claude Opus", "runner": "claude", "model": "claude-opus-5-5"},
            {"slot": "b", "label": "方案 B · Codex", "runner": "codex", "model": "gpt-5-codex"},
        ],
    },
    {
        "id": "opus-vs-sonnet",
        "label": "Claude Opus vs Sonnet",
        "candidates": [
            {"slot": "a", "label": "方案 A · Claude Opus", "runner": "claude", "model": "claude-opus-5-5"},
            {"slot": "b", "label": "方案 B · Claude Sonnet", "runner": "claude", "model": "claude-sonnet-5-5"},
        ],
    },
    {
        "id": "sonnet-vs-codex",
        "label": "Claude Sonnet vs Codex",
        "candidates": [
            {"slot": "a", "label": "方案 A · Claude Sonnet", "runner": "claude", "model": "claude-sonnet-5-5"},
            {"slot": "b", "label": "方案 B · Codex", "runner": "codex", "model": "gpt-5-codex"},
        ],
    },
]
MODELS = [
    {"runner": "claude", "model": "claude-opus-5-5", "label": "Claude Opus"},
    {"runner": "claude", "model": "claude-sonnet-5-5", "label": "Claude Sonnet"},
    {"runner": "codex", "model": "gpt-5-codex", "label": "Codex"},
]

_procs_lock = threading.Lock()
_procs: dict[tuple[str, str], subprocess.Popen] = {}
_threads: dict[tuple[str, str], threading.Thread] = {}
_stop_requested: set[tuple[str, str]] = set()


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def store_path(data) -> Path:
    return Path(data) / FILE


def logs_dir(data) -> Path:
    return Path(data) / LOGS_DIR


def _ensure_600(path: Path) -> None:
    try:
        if path.exists():
            os.chmod(path, 0o600)
    except OSError:
        pass


def _load_store(path: Path) -> dict:
    raw = agent_watch.read_json(path, {})
    tasks = raw.get("tasks") if isinstance(raw, dict) and isinstance(raw.get("tasks"), dict) else {}
    return {"tasks": dict(tasks)}


def _read_tasks(data) -> dict:
    return _load_store(store_path(data))["tasks"]


def _save_locked(data, fn):
    path = store_path(data)
    with agent_watch.locked(path, _load_store) as store:
        result = fn(store["tasks"])
    _ensure_600(path)
    return result


def parse_subject(subject: str) -> tuple[str, int]:
    if not isinstance(subject, str):
        raise ValueError("subject 要写成 owner/repo#编号")
    m = SUBJECT_RE.fullmatch(subject.strip())
    if not m:
        raise ValueError("subject 要写成 owner/repo#编号")
    return m.group(1), int(m.group(2))


def _valid_id(cid: str) -> str:
    if not isinstance(cid, str) or not ID_RE.fullmatch(cid):
        raise APIError(404, "对比任务编号不对")
    return cid


def _valid_slot(slot: str) -> str:
    if not isinstance(slot, str) or not SLOT_RE.fullmatch(slot.strip().lower()):
        raise ValueError("方案编号只能用小写字母和数字（1-12 位），例如 a、b")
    return slot.strip().lower()


def _normalize_candidates(preset_id=None, candidates=None) -> list[dict]:
    if candidates is None:
        key = (preset_id or DEFAULT_PRESET).strip() if isinstance(preset_id, str) else DEFAULT_PRESET
        preset = next((p for p in PRESETS if p["id"] == key), None)
        if not preset:
            raise ValueError(f"不认识的预设方案：{key}")
        raw = [dict(c) for c in preset["candidates"]]
    else:
        if not isinstance(candidates, list):
            raise ValueError("candidates 必须是数组")
        raw = candidates
    if not (MIN_CANDIDATES <= len(raw) <= MAX_CANDIDATES):
        raise ValueError(f"对比方案数必须在 {MIN_CANDIDATES} 到 {MAX_CANDIDATES} 之间")
    seen = set()
    out = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError("每个候选方案必须是对象")
        slot = _valid_slot(str(item.get("slot") or chr(ord("a") + idx)))
        if slot in seen:
            raise ValueError(f"候选方案编号重复：{slot}")
        seen.add(slot)
        runner = str(item.get("runner") or "claude").strip().lower()
        if runner not in RUNNERS:
            raise ValueError(f"不支持的执行器 {runner}，只支持 {', '.join(RUNNERS)}")
        model = str(item.get("model") or ("claude-opus-5-5" if runner == "claude" else "gpt-5-codex")).strip()
        if not model or model.startswith("-") or not MODEL_RE.fullmatch(model):
            raise ValueError("模型名不能为空、不能以 - 开头且只能包含字母、数字与 . _ : / @ -")
        label = str(item.get("label") or f"方案 {slot.upper()} · {model}").strip()[:80]
        out.append({"slot": slot, "label": label, "runner": runner, "model": model})
    return out


# ---------- git 辅助 ----------

def _git_readonly(cwd, *args, timeout=GIT_TIMEOUT) -> str | None:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    try:
        out = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout if out.returncode == 0 else None


def _git(cwd, *args, timeout=180) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    if out.returncode != 0:
        raise ValueError(f"git {' '.join(args)} 失败：{(out.stderr or out.stdout).strip()[:300]}")
    return out.stdout.strip()


def _has_origin(cwd) -> bool:
    out = subprocess.run(["git", "-C", str(cwd), "remote", "get-url", "origin"], capture_output=True, text=True)
    return out.returncode == 0 and bool(out.stdout.strip())


def _resolve_local_base(project, local: Path) -> tuple[str, str]:
    """返回 (base_name, base_ref)。有 origin 远端时 fetch 后取 origin/<主线>；纯本地仓库取本地主线分支。"""
    if _has_origin(local):
        _git(local, "fetch", "-q", "origin")
        base = _main_branch(project, local)
        return base, f"origin/{base}"
    named = (project.get("main_branch") or "").strip()
    if named:
        if not _has_ref(local, f"refs/heads/{named}"):
            raise ValueError(f"本地仓库没有项目登记的主线 {named}")
        return named, named
    for name in ("main", "master"):
        if _has_ref(local, f"refs/heads/{name}"):
            return name, name
    current = _git(local, "branch", "--show-current")
    if current:
        return current, current
    return "HEAD", "HEAD"


def _create_worktree(project, repo: str, number: int, cid: str, slot: str, *, root=None, remote=None) -> dict:
    root_dir = Path(root) if root else _worktrees_root()
    root_dir.mkdir(parents=True, exist_ok=True)
    repo_short = repo.split("/")[1]
    branch = f"compare-{cid}-{slot}"
    path = root_dir / f"{repo_short}-cmp-{int(number)}-{cid}-{slot}"
    if path.exists():
        raise ValueError(f"工作区目录已存在：{path}")
    local = (project.get("repo_path") or "").strip()
    if local:
        local_path = Path(local)
        if not (local_path / ".git").exists():
            raise ValueError(f"项目的本地检出 {local} 不是 git 仓库")
        base, base_ref = _resolve_local_base(project, local_path)
        base_sha = _git(local_path, "rev-parse", base_ref)
        _git(local_path, "worktree", "add", "-q", "--no-track", "-b", branch, str(path), base_ref)
        main_repo = str(local_path.resolve())
    else:
        _git(None, "clone", "-q", remote or f"https://github.com/{repo}.git", str(path))
        base = _main_branch(project, path)
        base_ref = f"origin/{base}"
        base_sha = _git(path, "rev-parse", base_ref)
        _git(path, "checkout", "-q", "--no-track", "-b", branch, base_ref)
        main_repo = ""
    return {
        "worktree": str(path.resolve()),
        "branch": branch,
        "base": base,
        "base_ref": base_ref,
        "base_sha": base_sha,
        "main_repo": main_repo,
    }


def _build_prompt(repo: str, number: int, title: str, slot: str, model: str, extra: str = "") -> str:
    clean_title = " ".join(str(title or "").split())
    lines = [
        f"双模型对比（方案 {slot.upper()} / {model}）：处理 {repo}#{int(number)}「{clean_title}」。",
        "严格边界：只在当前本地分支工作与提交，严禁 git push、严禁开 PR、严禁在 GitHub 发评论或改标签。",
    ]
    if extra and str(extra).strip():
        lines.append(f"补充要求：{str(extra).strip()[:2000]}")
    return "\n".join(lines)


def _build_dispatch(runner: str, model: str, worktree: str, prompt_text: str, cid: str, slot: str) -> dict:
    if runner == "claude":
        cmd = ["claude", "-p", prompt_text, "--model", model]
    else:
        cmd = ["codex", "exec", prompt_text, "--model", model]
    shell_command = f"cd {shlex.quote(worktree)} && {shlex.join(cmd)}"
    return {
        "command": cmd,
        "shell_command": shell_command,
        "cwd": worktree,
        "prompt": prompt_text,
        "env": {"COMPARE_ID": cid, "COMPARE_SLOT": slot, "COMPARE_NO_GITHUB_WRITE": "1"},
        "no_github_writes": True,
    }


# ---------- Diff / Commit / 日志实时巡检 ----------

def _count_file_lines(path: Path, wt_resolved: Path | None = None) -> int:
    try:
        if path.is_symlink():
            return 0
        if wt_resolved is not None and not path.resolve().is_relative_to(wt_resolved):
            return 0
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > UNTRACKED_MAX_BYTES:
            return 0
        with open(path, "rb") as fh:
            raw = fh.read(UNTRACKED_MAX_BYTES + 1)
        if len(raw) > UNTRACKED_MAX_BYTES or b"\x00" in raw:
            return 0
        return len(raw.splitlines())
    except OSError:
        return 0


def _read_log_tail(path: Path) -> str:
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > LOG_TAIL_BYTES:
                fh.seek(size - LOG_TAIL_BYTES)
            text = fh.read().decode("utf-8", errors="replace")
        return run_detail.mask(text)
    except OSError:
        return ""


def _inspect_worktree(candidate: dict) -> dict:
    """只读检查候选方案的 git worktree：相对 base_sha 的改动文件数、增删行数、最新提交、未提交改动数。"""
    wt = candidate.get("worktree") or ""
    base_sha = candidate.get("base_sha") or ""
    if candidate.get("trashed") or not wt or not Path(wt).is_dir():
        return {
            "worktree_exists": False,
            "head_sha": candidate.get("head_sha") or "",
            "commits": candidate.get("commits", 0),
            "latest_commit": candidate.get("latest_commit"),
            "dirty": candidate.get("dirty", 0),
            "files_changed": candidate.get("files_changed", 0),
            "insertions": candidate.get("insertions", 0),
            "deletions": candidate.get("deletions", 0),
            "changed_files": candidate.get("changed_files", []),
            "diff_stat": candidate.get("diff_stat", ""),
        }

    head_sha = (_git_readonly(wt, "rev-parse", "HEAD") or "").strip()
    commits_out = _git_readonly(wt, "rev-list", "--count", f"{base_sha}..HEAD") if base_sha else None
    commits = int(commits_out.strip()) if commits_out and commits_out.strip().isdigit() else 0

    latest_commit = None
    if commits > 0:
        log_out = _git_readonly(wt, "log", "-1", "--format=%H%x1f%h%x1f%s%x1f%an%x1f%cI", "HEAD")
        if log_out and "\x1f" in log_out:
            parts = log_out.rstrip("\n").split("\x1f")
            if len(parts) >= 5:
                latest_commit = {
                    "sha": parts[0],
                    "short_sha": parts[1],
                    "subject": parts[2],
                    "author": parts[3],
                    "committed_at": parts[4],
                }

    status_out = _git_readonly(wt, "status", "--porcelain") or ""
    dirty = sum(1 for line in status_out.splitlines() if line.strip())

    changed_files = []
    seen_paths = set()
    if base_sha:
        numstat = _git_readonly(wt, "diff", "--numstat", base_sha) or ""
        for line in numstat.splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            ins = int(parts[0]) if parts[0].isdigit() else 0
            dels = int(parts[1]) if parts[1].isdigit() else 0
            rel = parts[2]
            seen_paths.add(rel)
            changed_files.append({"path": rel, "insertions": ins, "deletions": dels, "untracked": False})

    wt_resolved = Path(wt).resolve()
    untracked_out = _git_readonly(wt, "ls-files", "--others", "--exclude-standard") or ""
    for rel in untracked_out.splitlines():
        rel = rel.strip()
        if not rel or rel in seen_paths:
            continue
        seen_paths.add(rel)
        changed_files.append({
            "path": rel,
            "insertions": _count_file_lines(Path(wt) / rel, wt_resolved),
            "deletions": 0,
            "untracked": True,
        })

    diff_stat = (_git_readonly(wt, "diff", "--stat", base_sha) or "").strip() if base_sha else ""
    untracked_names = [f["path"] for f in changed_files if f["untracked"]]
    if untracked_names:
        extra = "\n".join(f" {name} (未跟踪新文件)" for name in untracked_names[:20])
        diff_stat = f"{diff_stat}\n{extra}".strip() if diff_stat else extra

    return {
        "worktree_exists": True,
        "head_sha": head_sha,
        "commits": commits,
        "latest_commit": latest_commit,
        "dirty": dirty,
        "files_changed": len(changed_files),
        "insertions": sum(f["insertions"] for f in changed_files),
        "deletions": sum(f["deletions"] for f in changed_files),
        "changed_files": changed_files,
        "diff_stat": run_detail.mask(diff_stat),
    }


def _enrich_task(task: dict, data) -> dict:
    """在不修改持久化原对象的前提下，合并实时 git 指标与日志尾部。"""
    cid = task["id"]
    candidates = []
    for c in task.get("candidates") or []:
        live = _inspect_worktree(c)
        log_file = logs_dir(data) / f"{cid}-{c['slot']}.log"
        candidates.append({
            **c,
            **live,
            "log_tail": _read_log_tail(log_file),
        })
    return {**task, "candidates": candidates}


# ---------- 安全清理（移入 _待删除） ----------

def _trash_worktree(worktree_path: str, main_repo: str, reason: str, *, today=None, worktrees_root=None) -> dict:
    """整目录移入待删除目录（默认 ~/.personal-ai-workbench/trash/<YYYYMMDD>/），写清单并 git worktree prune；严禁 rm -rf。"""
    root = Path(worktrees_root).resolve() if worktrees_root else _worktrees_root().resolve()
    target = Path(worktree_path).resolve()
    if target == root or root not in target.parents:
        raise APIError(409, f"拒绝清理工作区根目录之外的路径：{target}")
    moved_to = ""
    manifest = ""
    if target.exists():
        dest = _trash_root() / (today or datetime.now().strftime("%Y%m%d"))
        dest.mkdir(parents=True, exist_ok=True)
        moved = dest / target.name
        n = 1
        while moved.exists():
            n += 1
            moved = dest / f"{target.name}-{n}"
        shutil.move(str(target), str(moved))
        moved_to = str(moved)
        manifest_path = dest / "清单.md"
        with open(manifest_path, "a", encoding="utf-8") as fh:
            fh.write(f"- `{target}`：{reason}（工作台「双模型对比」移入）\n")
        manifest = str(manifest_path)
    pruned = False
    if main_repo and Path(main_repo).is_dir():
        pruned = _git_readonly(main_repo, "worktree", "prune") is not None
    return {"path": str(target), "moved_to": moved_to, "manifest": manifest, "pruned": pruned}


def _stop_slot_process(cid: str, slot: str) -> bool:
    with _procs_lock:
        proc = _procs.get((cid, slot))
    if not proc or proc.poll() is not None:
        return False
    try:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
    except OSError:
        pass
    return True


def _stop_and_join_slot(cid: str, slot: str, timeout: float = 5.0) -> None:
    """杀进程前先标记 _stop_requested，并有限超时 join 对应槽位线程，避免与清理/采纳竞态。"""
    key = (cid, slot)
    with _procs_lock:
        _stop_requested.add(key)
        thread = _threads.get(key)
    _stop_slot_process(cid, slot)
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=timeout)
    with _procs_lock:
        active = _threads.get(key)
        if active is None or not active.is_alive():
            _stop_requested.discard(key)


def wait_all(cid: str, timeout: float = 15.0) -> None:
    """等待该对比任务下正在运行的后台线程结束（供测试与优雅退出使用）。"""
    deadline = time.monotonic() + timeout
    while True:
        with _procs_lock:
            active = [t for (tid, _), t in _threads.items() if tid == cid and t.is_alive()]
        if not active:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        active[0].join(min(0.2, remaining))


# ---------- 后台并发运行 ----------

def _update_candidate(data, cid: str, slot: str, patch: dict) -> None:
    def apply(tasks):
        task = tasks.get(cid)
        if not task:
            return
        for c in task["candidates"]:
            if c["slot"] == slot:
                c.update(patch)
                break
        statuses = {c.get("status") for c in task["candidates"]}
        if task.get("status") not in ("picked", "cleaned"):
            if "running" in statuses:
                task["status"] = "running"
            elif statuses <= {"done", "failed", "stopped", "cleaned"}:
                task["status"] = "stopped" if statuses == {"stopped"} else "done"
        task["updated_at"] = now_iso()
    _save_locked(data, apply)


def _run_one(data, cid: str, slot: str, runner_fn=None) -> None:
    tasks = _read_tasks(data)
    task = tasks.get(cid)
    if not task:
        return
    cand = next((c for c in task["candidates"] if c["slot"] == slot), None)
    if not cand or cand.get("trashed"):
        return

    log_dir = logs_dir(data)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"{cid}-{slot}.log"
    started = time.monotonic()
    _update_candidate(data, cid, slot, {
        "status": "running",
        "started_at": now_iso(),
        "finished_at": None,
        "exit_code": None,
        "error": "",
    })

    exit_code = 1
    usage = None
    error_msg = ""
    try:
        with _procs_lock:
            if (cid, slot) in _stop_requested:
                exit_code = 0
                return
        if runner_fn is not None:
            result = runner_fn(dict(cand), dict(task), log_file)
            if isinstance(result, dict):
                exit_code = int(result.get("exit_code", 0))
                usage = result.get("usage")
                if result.get("log"):
                    log_file.write_text(str(result["log"]), encoding="utf-8")
            else:
                exit_code = int(result) if result is not None else 0
        else:
            override = (os.environ.get("WORKBENCH_COMPARE_RUNNER") or "").strip()
            cmd = [override] if override else list(cand["dispatch"]["command"])
            env = {
                **os.environ,
                "GIT_TERMINAL_PROMPT": "0",
                "COMPARE_ID": cid,
                "COMPARE_SLOT": slot,
                "COMPARE_RUNNER": cand["runner"],
                "COMPARE_MODEL": cand["model"],
                "COMPARE_SUBJECT": task["subject"],
                "COMPARE_BRANCH": cand["branch"],
                "COMPARE_WORKTREE": cand["worktree"],
                "COMPARE_PROMPT": cand["dispatch"]["prompt"],
                "COMPARE_NO_GITHUB_WRITE": "1",
            }
            with open(log_file, "wb") as out_fh:
                with _procs_lock:
                    if (cid, slot) in _stop_requested:
                        exit_code = 0
                        return
                proc = subprocess.Popen(cmd, cwd=cand["worktree"], stdout=out_fh, stderr=subprocess.STDOUT, env=env)
                abort_now = False
                with _procs_lock:
                    _procs[(cid, slot)] = proc
                    abort_now = (cid, slot) in _stop_requested
                if abort_now:
                    _stop_slot_process(cid, slot)
                try:
                    exit_code = proc.wait()
                finally:
                    with _procs_lock:
                        _procs.pop((cid, slot), None)
    except Exception as exc:  # noqa: BLE001 — 后台执行线程记录失败原因给页面
        exit_code = 1
        error_msg = run_detail.mask(f"{type(exc).__name__}: {exc}")[:300]
        try:
            with open(log_file, "a", encoding="utf-8") as fh:
                fh.write(f"\n[compare error] {error_msg}\n")
        except OSError:
            pass
    finally:
        elapsed = round(time.monotonic() - started, 2)
        with _procs_lock:
            stop_flagged = (cid, slot) in _stop_requested
            _stop_requested.discard((cid, slot))
        current = _read_tasks(data).get(cid, {})
        current_cand = next((c for c in current.get("candidates", []) if c["slot"] == slot), {})
        was_stopped = stop_flagged or current_cand.get("status") == "stopped"
        was_cleaned = current_cand.get("trashed") is True
        final_status = "cleaned" if was_cleaned else "stopped" if was_stopped else ("done" if exit_code == 0 else "failed")
        patch = {
            "status": final_status,
            "finished_at": now_iso(),
            "seconds": elapsed,
            "exit_code": exit_code,
            "error": error_msg,
        }
        if usage is not None:
            patch["usage"] = usage
        _update_candidate(data, cid, slot, patch)
        with _procs_lock:
            _threads.pop((cid, slot), None)


def _launch_slots(data, cid: str, slots: list[str], runner_fn=None) -> None:
    for slot in slots:
        key = (cid, slot)
        with _procs_lock:
            existing = _threads.get(key)
            if existing and existing.is_alive():
                continue
            _stop_requested.discard(key)
            t = threading.Thread(target=_run_one, args=(data, cid, slot, runner_fn), daemon=True, name=f"compare-{cid}-{slot}")
            _threads[key] = t
            t.start()


# ---------- 公开业务接口 ----------

def listing(data, *, subject: str | None = None) -> dict:
    tasks = _read_tasks(data)
    items = list(tasks.values())
    if subject:
        want = subject.strip().lower()
        items = [t for t in items if (t.get("subject") or "").lower() == want]
    items.sort(key=lambda t: t.get("created_at") or "", reverse=True)
    return {
        "items": [_enrich_task(t, data) for t in items],
        "presets": PRESETS,
        "models": MODELS,
        "default_preset": DEFAULT_PRESET,
    }


def detail(cid: str, data) -> dict:
    cid = _valid_id(cid)
    task = _read_tasks(data).get(cid)
    if not task:
        raise APIError(404, f"没找到对比任务 {cid}")
    return _enrich_task(task, data)


def get_diff(cid: str, slot: str, data) -> dict:
    cid = _valid_id(cid)
    slot = _valid_slot(slot)
    task = _read_tasks(data).get(cid)
    if not task:
        raise APIError(404, f"没找到对比任务 {cid}")
    cand = next((c for c in task["candidates"] if c["slot"] == slot), None)
    if not cand:
        raise APIError(404, f"对比任务 {cid} 里没有方案 {slot}")
    wt = cand.get("worktree") or ""
    if cand.get("trashed") or not wt or not Path(wt).is_dir():
        raise APIError(409, f"方案 {slot} 的工作区已清理或不存在，无法读取差异")

    base_sha = cand.get("base_sha") or ""
    live = _inspect_worktree(cand)
    raw_diff = (_git_readonly(wt, "diff", base_sha) or "") if base_sha else ""
    wt_resolved = Path(wt).resolve()
    extra_parts = []
    for f in live["changed_files"]:
        if not f["untracked"]:
            continue
        p = Path(wt) / f["path"]
        try:
            if p.is_symlink():
                extra_parts.append(
                    f"diff --git a/{f['path']} b/{f['path']}\nnew file (skipped: symlink)\n"
                )
                continue
            resolved = p.resolve()
            if not resolved.is_relative_to(wt_resolved):
                extra_parts.append(
                    f"diff --git a/{f['path']} b/{f['path']}\nnew file (skipped: path escapes worktree)\n"
                )
                continue
            st = p.lstat()
            if not stat.S_ISREG(st.st_mode):
                extra_parts.append(
                    f"diff --git a/{f['path']} b/{f['path']}\nnew file (skipped: non-regular file)\n"
                )
                continue
            if st.st_size > UNTRACKED_MAX_BYTES:
                extra_parts.append(
                    f"diff --git a/{f['path']} b/{f['path']}\nnew file (skipped: file too large, {st.st_size} bytes > {UNTRACKED_MAX_BYTES} bytes)\n"
                )
                continue
            with open(p, "rb") as fh:
                body = fh.read(UNTRACKED_MAX_BYTES + 1)
            if len(body) > UNTRACKED_MAX_BYTES or b"\x00" in body:
                extra_parts.append(f"diff --git a/{f['path']} b/{f['path']}\nnew file (binary or too large)\n")
            else:
                lines = body.decode("utf-8", errors="replace").splitlines()
                added = "\n".join(f"+{ln}" for ln in lines)
                extra_parts.append(f"diff --git a/{f['path']} b/{f['path']}\nnew file\n--- /dev/null\n+++ b/{f['path']}\n{added}\n")
        except OSError:
            pass
    combined = raw_diff + ("\n" + "\n".join(extra_parts) if extra_parts else "")
    encoded = combined.encode("utf-8", errors="replace")
    truncated = len(encoded) > DIFF_LIMIT
    if truncated:
        combined = encoded[:DIFF_LIMIT].decode("utf-8", errors="ignore")
    return {
        "id": cid,
        "slot": slot,
        "label": cand.get("label") or slot,
        "branch": cand.get("branch") or "",
        "base_sha": base_sha,
        "stat": live["diff_stat"],
        "diff": run_detail.mask(combined),
        "files_changed": live["files_changed"],
        "insertions": live["insertions"],
        "deletions": live["deletions"],
        "latest_commit": live["latest_commit"],
        "truncated": truncated,
    }


def start(
    projects,
    subject: str,
    data,
    *,
    preset: str | None = None,
    candidates=None,
    prompt: str = "",
    auto_run: bool | None = None,
    read=None,
    root=None,
    remote=None,
    runner=None,
) -> dict:
    """为一条 OPEN issue 创建双模型对比任务（开隔离 worktree 与分支 + 受控派单元数据；可选立即后台并发跑）。"""
    repo, number = parse_subject(subject)
    project = _project_of(projects, repo)
    reason = _project_refusal(project)
    if reason:
        raise ValueError(f"不能创建对比：{reason}")
    canonical_repo = project["github"]
    canonical_subject = f"{canonical_repo}#{number}"
    snooze_reason = snooze.refusal(data, canonical_subject)
    if snooze_reason:
        raise ValueError(f"不能创建对比：{snooze_reason}")

    from . import issues
    item = issues.detail(projects, canonical_repo, number, read=read)
    if (item.get("state") or "OPEN") != "OPEN":
        raise ValueError(f"不能创建对比：{canonical_subject} 已经关闭")
    title = item.get("title") or ""

    specs = _normalize_candidates(preset, candidates)
    cid = f"{datetime.now().strftime('%m%d')}-{secrets.token_hex(3)}"
    created_at = now_iso()

    built_candidates = []
    created_spaces = []
    try:
        for spec in specs:
            space = _create_worktree(project, canonical_repo, number, cid, spec["slot"], root=root, remote=remote)
            created_spaces.append(space)
            prompt_text = _build_prompt(canonical_repo, number, title, spec["slot"], spec["model"], prompt)
            dispatch = _build_dispatch(spec["runner"], spec["model"], space["worktree"], prompt_text, cid, spec["slot"])
            built_candidates.append({
                "slot": spec["slot"],
                "label": spec["label"],
                "runner": spec["runner"],
                "model": spec["model"],
                "status": "ready",
                "outcome": "pending",
                "worktree": space["worktree"],
                "branch": space["branch"],
                "base": space["base"],
                "base_ref": space["base_ref"],
                "base_sha": space["base_sha"],
                "main_repo": space["main_repo"],
                "dispatch": dispatch,
                "started_at": None,
                "finished_at": None,
                "seconds": None,
                "exit_code": None,
                "error": "",
                "usage": None,
                "trashed": False,
                "trashed_at": None,
                "trashed_to": "",
                "test_status": {
                    "state": "not_run",
                    "command": "",
                    "exit_code": None,
                    "summary": "",
                    "output_tail": "",
                    "ran_at": None,
                    "seconds": None,
                },
            })
    except Exception:
        # 任一路创建失败时，安全回滚已建出的空工作区（同样不 rm -rf，移入待删除目录）
        for space in created_spaces:
            try:
                _trash_worktree(space["worktree"], space["main_repo"], f"对比任务 {cid} 创建失败回滚", worktrees_root=root)
            except Exception:
                pass
        raise

    should_run = (runner is not None) if auto_run is None else (auto_run is True)
    task = {
        "id": cid,
        "subject": canonical_subject,
        "repo": canonical_repo,
        "number": number,
        "project_id": project.get("id") or "",
        "project_name": project.get("name") or project.get("id") or canonical_repo,
        "title": title,
        "prompt": str(prompt or "").strip()[:2000],
        "status": "running" if should_run else "ready",
        "picked": None,
        "picked_at": None,
        "created_at": created_at,
        "updated_at": created_at,
        "candidates": built_candidates,
    }

    def save(tasks):
        tasks[cid] = task
    _save_locked(data, save)

    if should_run:
        _launch_slots(data, cid, [c["slot"] for c in built_candidates], runner_fn=runner)

    return detail(cid, data)


def run_candidates(cid: str, data, *, slot: str | None = None, runner=None) -> dict:
    """启动指定或全部未清理候选方案的后台执行。"""
    cid = _valid_id(cid)
    task = _read_tasks(data).get(cid)
    if not task:
        raise APIError(404, f"没找到对比任务 {cid}")
    if slot is not None:
        slot = _valid_slot(slot)
        targets = [c for c in task["candidates"] if c["slot"] == slot]
        if not targets:
            raise APIError(404, f"对比任务 {cid} 里没有方案 {slot}")
    else:
        targets = [c for c in task["candidates"] if not c.get("trashed")]
    if not targets:
        raise APIError(409, "没有可执行的候选工作区")
    for c in targets:
        if c.get("trashed") or not Path(c["worktree"]).is_dir():
            raise APIError(409, f"方案 {c['slot']} 的工作区已清理或不存在，不能运行")
    _launch_slots(data, cid, [c["slot"] for c in targets], runner_fn=runner)
    return detail(cid, data)


def stop(cid: str, data, *, slot: str | None = None) -> dict:
    """停止正在运行的候选方案子进程。"""
    cid = _valid_id(cid)
    task = _read_tasks(data).get(cid)
    if not task:
        raise APIError(404, f"没找到对比任务 {cid}")
    want_slots = [_valid_slot(slot)] if slot is not None else [c["slot"] for c in task["candidates"]]
    known = {c["slot"] for c in task["candidates"]}
    for s in want_slots:
        if s not in known:
            raise APIError(404, f"对比任务 {cid} 里没有方案 {s}")

    for s in want_slots:
        _stop_and_join_slot(cid, s, timeout=3.0)

    def apply(tasks):
        t = tasks.get(cid)
        if not t:
            return
        for c in t["candidates"]:
            if c["slot"] in want_slots and c.get("status") in ("running", "stopped"):
                c["status"] = "stopped"
                c["finished_at"] = c.get("finished_at") or now_iso()
        if t.get("status") == "running" and not any(c.get("status") == "running" for c in t["candidates"]):
            t["status"] = "stopped"
        t["updated_at"] = now_iso()
    _save_locked(data, apply)
    return detail(cid, data)


def _classify_test_executable(exe: str) -> str:
    """校验测试命令可执行文件是否在安全白名单中，返回规范化类别（python/pytest/npm/npx/pnpm/yarn/node/go/cargo/make/vitest/jest）。"""
    if not exe or SHELL_META_RE.search(exe):
        raise ValueError("测试命令可执行文件不合法")
    if "/" not in exe and "\\" not in exe:
        if exe in ALLOWED_BARE_TEST_RUNNERS:
            return "python" if PYTHON_EXE_RE.fullmatch(exe) else exe
        if PYTHON_EXE_RE.fullmatch(exe):
            return "python"
        raise ValueError(f"不允许执行该测试命令：{exe}（仅允许常见测试运行器）")
    if "\\" in exe:
        raise ValueError(f"不允许的测试命令路径：{exe}")
    exe_path = Path(exe)
    if ".." in exe_path.parts or exe_path.parent.name != "bin":
        raise ValueError(f"仅允许虚拟环境或 bin 目录内的 python/pytest 路径：{exe}")
    base = exe_path.name
    if base == "pytest":
        return "pytest"
    if PYTHON_EXE_RE.fullmatch(base):
        return "python"
    raise ValueError(f"仅允许虚拟环境或 bin 目录内的 python/pytest 路径：{exe}")


def _validate_test_argv(argv: list[str]) -> None:
    if not argv:
        raise ValueError("测试命令不能为空")
    for tok in argv:
        if not isinstance(tok, str) or not tok:
            raise ValueError("测试命令参数必须为非空字符串")
        if SHELL_META_RE.search(tok):
            raise ValueError("测试命令禁止包含 shell 元字符、管道、重定向或命令替换")
    args = argv[1:]
    for arg in args:
        if arg in ("-c", "-e", "--eval", "--command") or arg.startswith(("--eval=", "--command=")):
            raise ValueError(f"测试命令禁止任意代码执行参数：{arg}")

    kind = _classify_test_executable(argv[0])

    if kind == "python":
        idx = 0
        while idx < len(args) and args[idx] != "-m":
            tok = args[idx]
            if tok in ALLOWED_PYTHON_PRE_FLAGS:
                idx += 1
            elif tok in ("-W", "-X"):
                idx += 2
            elif tok.startswith(("-W", "-X")) and len(tok) > 2:
                idx += 1
            else:
                raise ValueError("Python 测试命令仅允许使用 -m <测试模块>（例如 python3 -m pytest / unittest）")
        if idx >= len(args) or args[idx] != "-m" or idx + 1 >= len(args):
            raise ValueError("Python 测试命令必须使用 -m <测试模块>（例如 python3 -m pytest / unittest）")
        mod = args[idx + 1]
        if mod not in ALLOWED_PYTHON_TEST_MODULES:
            raise ValueError(f"Python 测试命令不支持模块 {mod}，仅允许：{', '.join(sorted(ALLOWED_PYTHON_TEST_MODULES))}")
        return

    if kind == "node":
        has_test = False
        for arg in args:
            if arg == "--test":
                has_test = True
            elif (
                arg in ("-", "-p", "--print", "-r", "--require", "--import", "--loader", "--experimental-loader", "-i", "--interactive")
                or arg.startswith(("-c", "-e", "-p", "-r", "--print=", "--require=", "--import=", "--loader=", "--experimental-loader="))
            ):
                raise ValueError(f"node 测试命令禁止参数：{arg}")
        if not has_test:
            raise ValueError("node 测试命令必须使用 --test（禁止直接执行任意脚本）")
        return

    if kind in ("npm", "pnpm", "yarn"):
        for arg in args:
            if arg == "--script-shell" or arg.startswith("--script-shell="):
                raise ValueError(f"{kind} 测试命令禁止参数：{arg}")
        positional = [a for a in args if not a.startswith("-")]
        if not positional:
            raise ValueError(f"{kind} 测试命令缺少子命令（例如 {kind} test）")
        sub = positional[0]
        if sub in ("test", "t", "tst") or (kind in ("pnpm", "yarn") and sub in ("vitest", "jest")):
            return
        if sub == "run" and len(positional) >= 2 and SAFE_SCRIPT_NAME_RE.fullmatch(positional[1]):
            return
        raise ValueError(f"{kind} 仅允许 test 或 run test/check/lint/typecheck 子命令")

    if kind == "npx":
        tool = None
        for arg in args:
            if arg in ("--no", "--no-install"):
                continue
            if arg in ("-p", "--package", "-y", "--yes", "--call") or arg.startswith(("-p", "-c", "-e", "--package=", "--call=")):
                raise ValueError(f"npx 测试命令禁止参数：{arg}")
            if not arg.startswith("-"):
                tool = arg
                break
        if tool not in ALLOWED_NPX_TOOLS:
            raise ValueError(f"npx 仅允许运行测试工具：{', '.join(sorted(ALLOWED_NPX_TOOLS))}")
        return

    if kind == "go":
        if not args or args[0] not in ("test", "vet"):
            raise ValueError("go 仅允许执行 go test 或 go vet")
        for arg in args[1:]:
            if arg in ("-exec", "-toolexec") or arg.startswith(("-exec=", "-toolexec=")):
                raise ValueError(f"go 测试命令禁止参数：{arg}")
        return

    if kind == "cargo":
        if not args or args[0] not in ("test", "check", "clippy"):
            raise ValueError("cargo 仅允许执行 cargo test / check / clippy")
        return

    if kind == "make":
        for arg in args:
            if "=" in arg:
                raise ValueError("make 测试命令禁止变量覆盖参数")
            if arg in ("-f", "--file", "--makefile", "-C", "--directory", "--environment-overrides") or arg.startswith(("-f", "-C", "--file=", "--makefile=", "--directory=")):
                raise ValueError(f"make 测试命令禁止参数：{arg}")
            if not arg.startswith("-") and not SAFE_MAKE_TARGET_RE.fullmatch(arg):
                raise ValueError(f"make 仅允许 test/check/lint/typecheck 目标：{arg}")
        return


def _parse_test_command(command) -> tuple[list[str], str]:
    """将测试命令解析为受控 argv 数组（严禁 shell=True）并做白名单与防注入校验。"""
    if isinstance(command, str):
        cmd_str = command.strip()
        if not cmd_str or len(cmd_str) > 500:
            raise ValueError("测试命令不能为空且不能超过 500 字")
        if SHELL_META_RE.search(cmd_str):
            raise ValueError("测试命令禁止包含 shell 元字符、管道、重定向或命令替换")
        try:
            argv = shlex.split(cmd_str, posix=True)
        except ValueError as exc:
            raise ValueError(f"测试命令语法无效：{exc}") from None
    elif isinstance(command, list) and command and all(isinstance(x, str) for x in command):
        argv = list(command)
        cmd_str = shlex.join(argv)
        if not cmd_str or len(cmd_str) > 500:
            raise ValueError("测试命令不能为空且不能超过 500 字")
    else:
        raise ValueError("请提供测试命令（command）或测试状态（state）")

    _validate_test_argv(argv)
    return argv, run_detail.mask(shlex.join(argv))


def run_test(
    cid: str,
    data,
    *,
    slot: str | None = None,
    command=None,
    state: str | None = None,
    summary: str = "",
    exit_code: int | None = None,
    timeout: int = TEST_TIMEOUT,
    worktrees_root=None,
) -> dict:
    """在候选工作区里运行受控测试命令（禁用 shell=True），或登记外部测试状态（passed / failed / error / not_run）。"""
    cid = _valid_id(cid)
    task = _read_tasks(data).get(cid)
    if not task:
        raise APIError(404, f"没找到对比任务 {cid}")

    if slot is not None:
        slot = _valid_slot(slot)
        targets = [c for c in task["candidates"] if c["slot"] == slot]
        if not targets:
            raise APIError(404, f"对比任务 {cid} 里没有方案 {slot}")
    else:
        targets = [c for c in task["candidates"] if not c.get("trashed")]
        if not targets:
            raise APIError(409, "没有可测验的工作区")

    # 模式 A：直接登记外部测试状态
    if command is None and state is not None:
        valid_states = ("not_run", "running", "passed", "failed", "error")
        if state not in valid_states:
            raise ValueError(f"测试状态只能是 {', '.join(valid_states)}")
        stamp = now_iso()
        record = {
            "state": state,
            "command": "",
            "exit_code": exit_code,
            "summary": run_detail.mask(str(summary or "").strip()[:300]),
            "output_tail": "",
            "ran_at": stamp,
            "seconds": None,
        }
        target_slots = {c["slot"] for c in targets}

        def apply(tasks):
            t = tasks.get(cid)
            if not t:
                return
            for c in t["candidates"]:
                if c["slot"] in target_slots:
                    c["test_status"] = dict(record)
            t["updated_at"] = stamp
        _save_locked(data, apply)
        return detail(cid, data)

    # 模式 B：在工作区内执行受控测试命令（严格 argv 白名单，严禁 shell=True）
    cmd_argv, masked_cmd = _parse_test_command(command)

    root = Path(worktrees_root).resolve() if worktrees_root else _worktrees_root().resolve()
    results = {}
    for c in targets:
        wt = Path(c["worktree"]).resolve()
        if c.get("trashed") or not wt.is_dir():
            raise APIError(409, f"方案 {c['slot']} 的工作区已清理或不存在")
        if wt == root or root not in wt.parents:
            raise APIError(409, f"拒绝在工作区根目录之外执行测试：{wt}")
        t0 = time.monotonic()
        try:
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
            proc = subprocess.run(cmd_argv, cwd=str(wt), shell=False, capture_output=True, text=True, timeout=timeout, env=env)
            elapsed = round(time.monotonic() - t0, 2)
            combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            masked = run_detail.mask(combined)
            lines = [ln.strip() for ln in masked.splitlines() if ln.strip()]
            results[c["slot"]] = {
                "state": "passed" if proc.returncode == 0 else "failed",
                "command": masked_cmd,
                "exit_code": proc.returncode,
                "summary": (lines[-1] if lines else ("测试通过" if proc.returncode == 0 else f"退出码 {proc.returncode}"))[:300],
                "output_tail": masked[-TEST_TAIL_CHARS:],
                "ran_at": now_iso(),
                "seconds": elapsed,
            }
        except subprocess.TimeoutExpired:
            elapsed = round(time.monotonic() - t0, 2)
            results[c["slot"]] = {
                "state": "error",
                "command": masked_cmd,
                "exit_code": None,
                "summary": f"测试超时（>{timeout}s）",
                "output_tail": "",
                "ran_at": now_iso(),
                "seconds": elapsed,
            }
        except OSError as exc:
            results[c["slot"]] = {
                "state": "error",
                "command": masked_cmd,
                "exit_code": None,
                "summary": run_detail.mask(f"无法执行测试：{exc}")[:300],
                "output_tail": "",
                "ran_at": now_iso(),
                "seconds": 0.0,
            }

    def save_tests(tasks):
        t = tasks.get(cid)
        if not t:
            return
        for c in t["candidates"]:
            if c["slot"] in results:
                c["test_status"] = results[c["slot"]]
        t["updated_at"] = now_iso()
    _save_locked(data, save_tests)
    return detail(cid, data)


def pick(cid: str, slot: str, data, *, trash_losers: bool = False, today=None, worktrees_root=None) -> dict:
    """采纳胜出方案；可选同步将落选方案工作区移入 _待删除 并 git worktree prune。"""
    cid = _valid_id(cid)
    slot = _valid_slot(slot)
    task = _read_tasks(data).get(cid)
    if not task:
        raise APIError(404, f"没找到对比任务 {cid}")
    winner = next((c for c in task["candidates"] if c["slot"] == slot), None)
    if not winner:
        raise APIError(404, f"对比任务 {cid} 里没有方案 {slot}")
    if winner.get("trashed"):
        raise APIError(409, f"方案 {slot} 的工作区已被清理，不能采纳")

    losers = [c for c in task["candidates"] if c["slot"] != slot]
    moved_map = {}
    if trash_losers:
        for loser in losers:
            _stop_and_join_slot(cid, loser["slot"])
            if not loser.get("trashed"):
                reason = f"双模型对比 {task['subject']}（{cid}）已采纳方案 {slot.upper()}，落选分支 {loser['branch']}"
                moved_map[loser["slot"]] = _trash_worktree(
                    loser["worktree"], loser.get("main_repo") or "", reason, today=today, worktrees_root=worktrees_root,
                )

    stamp = now_iso()

    def apply(tasks):
        t = tasks.get(cid)
        if not t:
            return
        t["picked"] = slot
        t["picked_at"] = stamp
        t["status"] = "picked"
        t["updated_at"] = stamp
        for c in t["candidates"]:
            if c["slot"] == slot:
                c["outcome"] = "picked"
            else:
                c["outcome"] = "rejected"
                if c["slot"] in moved_map:
                    c["trashed"] = True
                    c["trashed_at"] = stamp
                    c["trashed_to"] = moved_map[c["slot"]]["moved_to"]
                    c["status"] = "cleaned"
    _save_locked(data, apply)
    return detail(cid, data)


def cleanup(cid: str, data, *, slots=None, all_slots: bool = False, today=None, worktrees_root=None) -> dict:
    """将指定或落选工作区安全移入 _待删除/<YYYYMMDD>/，追加清单并 git worktree prune。"""
    cid = _valid_id(cid)
    task = _read_tasks(data).get(cid)
    if not task:
        raise APIError(404, f"没找到对比任务 {cid}")

    by_slot = {c["slot"]: c for c in task["candidates"]}
    if slots is not None:
        if not isinstance(slots, list) or not slots:
            raise ValueError("slots 必须是非空数组")
        want = [_valid_slot(s) for s in slots]
        for s in want:
            if s not in by_slot:
                raise APIError(404, f"对比任务 {cid} 里没有方案 {s}")
    elif all_slots or not task.get("picked"):
        want = list(by_slot.keys())
    else:
        want = [s for s in by_slot if s != task["picked"]]

    moved = []
    moved_map = {}
    for s in want:
        c = by_slot[s]
        _stop_and_join_slot(cid, s)
        if c.get("trashed"):
            continue
        why = (f"双模型对比 {task['subject']}（{cid}）已采纳方案 {task['picked'].upper()}，清理落选分支 {c['branch']}"
               if task.get("picked") and s != task.get("picked")
               else f"双模型对比 {task['subject']}（{cid}）手动清理分支 {c['branch']}")
        info = _trash_worktree(c["worktree"], c.get("main_repo") or "", why, today=today, worktrees_root=worktrees_root)
        info["slot"] = s
        moved.append(info)
        moved_map[s] = info

    stamp = now_iso()

    def apply(tasks):
        t = tasks.get(cid)
        if not t:
            return
        for c in t["candidates"]:
            if c["slot"] in moved_map:
                c["trashed"] = True
                c["trashed_at"] = stamp
                c["trashed_to"] = moved_map[c["slot"]]["moved_to"]
                c["status"] = "cleaned"
        if all(c.get("trashed") for c in t["candidates"]):
            t["status"] = "cleaned"
        t["updated_at"] = stamp
    _save_locked(data, apply)
    return {"task": detail(cid, data), "moved": moved}


# ---------- HTTP 路由分发 ----------

def handle_get(path: str, query: dict, projects, data) -> dict:
    del projects  # GET 只读本机 compares.json 与工作区 git 状态
    if path == "/api/compare":
        subject = (query.get("subject") or [None])[-1]
        return listing(data, subject=subject)
    if m := re.fullmatch(r"/api/compare/([a-z0-9][a-z0-9-]{3,40})", path):
        return detail(m[1], data)
    if m := re.fullmatch(r"/api/compare/([a-z0-9][a-z0-9-]{3,40})/diff", path):
        slot = (query.get("slot") or [""])[-1]
        if not slot:
            raise ValueError("缺少参数 slot")
        return get_diff(m[1], slot, data)
    raise APIError(404, "没这个对比接口")


def handle_post(path: str, body: dict, projects, data) -> dict:
    if path in ("/api/compare", "/api/compare/start"):
        return start(
            projects,
            body.get("subject", ""),
            data,
            preset=body.get("preset"),
            candidates=body.get("candidates"),
            prompt=body.get("prompt") or "",
            auto_run=body.get("auto_run"),
        )
    if m := re.fullmatch(r"/api/compare/([a-z0-9][a-z0-9-]{3,40})/run", path):
        return run_candidates(m[1], data, slot=body.get("slot"))
    if m := re.fullmatch(r"/api/compare/([a-z0-9][a-z0-9-]{3,40})/stop", path):
        return stop(m[1], data, slot=body.get("slot"))
    if m := re.fullmatch(r"/api/compare/([a-z0-9][a-z0-9-]{3,40})/test", path):
        return run_test(
            m[1],
            data,
            slot=body.get("slot"),
            command=body.get("command"),
            state=body.get("state"),
            summary=body.get("summary") or "",
            exit_code=body.get("exit_code"),
        )
    if m := re.fullmatch(r"/api/compare/([a-z0-9][a-z0-9-]{3,40})/pick", path):
        if not body.get("slot"):
            raise ValueError("请指定要采纳的方案 slot")
        return pick(m[1], body["slot"], data, trash_losers=body.get("trash_losers") is True)
    if m := re.fullmatch(r"/api/compare/([a-z0-9][a-z0-9-]{3,40})/cleanup", path):
        return cleanup(m[1], data, slots=body.get("slots"), all_slots=body.get("all") is True)
    raise APIError(404, "没这个对比接口")
