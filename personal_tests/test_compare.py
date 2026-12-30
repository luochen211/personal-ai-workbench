"""高难 issue 双模型对比（personal/compare.py）：
全程用临时 git 仓库与假执行器测通：
- 准入把关（未登记、无推送权限上游、暂不处理、已关闭）
- 双隔离 worktree 与 compare-<id>-a/b 分支创建、受控派单元数据、.personal/compares.json 600 权限
- 实时 Diff 摘要（变更文件数、增删行数、最新 commit、未提交改动）、详细 Diff 与日志脱敏
- 受控测试执行与测试状态登记
- 后台并发执行与停止（WORKBENCH_COMPARE_RUNNER 假脚本，不调真实 LLM）
- 采纳胜出方案与落选工作区安全移入 _待删除 + 清单.md + git worktree prune
- /api/compare* 全套 HTTP 路由与同源/老板模式安全隔离
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from personal import __main__ as app
from personal import compare, github, snooze
from personal.errors import APIError

ENV = {
    "GIT_AUTHOR_NAME": "tester",
    "GIT_AUTHOR_EMAIL": "tester@example.invalid",
    "GIT_COMMITTER_NAME": "tester",
    "GIT_COMMITTER_EMAIL": "tester@example.invalid",
}


def sh(*args, cwd=None):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
        env={**os.environ, **ENV},
    ).stdout.strip()


@pytest.fixture
def origin(tmp_path):
    """一个带远端 bare 仓库（主线 trunk）的本地检出，远端比本地检出领先一个提交。"""
    seed, bare, local = tmp_path / "seed", tmp_path / "remote.git", tmp_path / "local"
    sh("init", "-q", "-b", "trunk", str(seed))
    (seed / "app.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
    sh("add", "app.py", cwd=seed)
    sh("commit", "-q", "-m", "initial", cwd=seed)
    sh("clone", "-q", "--bare", str(seed), str(bare))
    sh("clone", "-q", str(bare), str(local))
    # 远端主线推进一个提交：compare 创建 worktree 前应 fetch origin 并从最新 origin/trunk 开
    (seed / "app.py").write_text("line1\nline2-v2\nline3\n", encoding="utf-8")
    sh("commit", "-q", "-am", "remote advance", cwd=seed)
    sh("push", "-q", str(bare), "trunk", cwd=seed)
    return {"bare": bare, "local": local, "head": sh("rev-parse", "HEAD", cwd=seed)}


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    github.expire("detail")
    monkeypatch.setenv("WORKBENCH_WORKTREES", str(tmp_path / "worktrees"))
    monkeypatch.setenv("WORKBENCH_TRASH", str(tmp_path / "_待删除"))
    monkeypatch.delenv("WORKBENCH_COMPARE_RUNNER", raising=False)
    yield
    github.expire("detail")


def reader(title="重构核心路由", state="OPEN"):
    def read(repo, number):
        return {
            "number": int(number),
            "title": title,
            "body": "需要拆清状态机",
            "url": f"https://github.com/{repo}/issues/{number}",
            "labels": [],
            "author": {"login": "luochen211"},
            "createdAt": "2026-12-20T00:00:00Z",
            "updatedAt": "2026-12-20T00:00:00Z",
            "comments": [],
            "state": state,
        }
    return read


def project(**extra):
    return {"id": "wb", "name": "工作台", "github": "luochen211/wb", **extra}


def test_creates_dual_worktrees_branches_dispatch_metadata_and_600_storage(tmp_path, origin):
    data = tmp_path / "data"
    projects = [project(repo_path=str(origin["local"]))]
    task = compare.start(projects, "luochen211/wb#42", data, prompt="优先保证单测", read=reader())

    store = data / "compares.json"
    assert store.exists()
    assert stat.S_IMODE(store.stat().st_mode) == 0o600

    assert task["subject"] == "luochen211/wb#42"
    assert task["status"] == "ready"
    assert task["picked"] is None
    assert len(task["candidates"]) == 2

    cand_a, cand_b = task["candidates"]
    assert cand_a["slot"] == "a" and cand_a["runner"] == "claude" and "opus" in cand_a["model"]
    assert cand_b["slot"] == "b" and cand_b["runner"] == "codex"
    assert cand_a["branch"] == f"compare-{task['id']}-a"
    assert cand_b["branch"] == f"compare-{task['id']}-b"

    for c in (cand_a, cand_b):
        wt = Path(c["worktree"])
        assert wt.is_dir() and (wt / ".git").exists()
        assert sh("branch", "--show-current", cwd=wt) == c["branch"]
        assert sh("rev-parse", "HEAD", cwd=wt) == origin["head"]
        # 不跟踪主线分支
        assert subprocess.run(["git", "rev-parse", "--abbrev-ref", "@{u}"], cwd=wt, capture_output=True).returncode != 0
        # 受控派单元数据明确禁写 GitHub
        assert c["dispatch"]["no_github_writes"] is True
        assert "严禁 git push" in c["dispatch"]["prompt"]
        assert "优先保证单测" in c["dispatch"]["prompt"]
        assert c["dispatch"]["cwd"] == str(wt)
        assert c["test_status"]["state"] == "not_run"

    # 列表筛选
    listed = compare.listing(data, subject="luochen211/wb#42")
    assert len(listed["items"]) == 1 and listed["items"][0]["id"] == task["id"]
    assert compare.listing(data, subject="luochen211/wb#99")["items"] == []


def test_diff_summary_commits_untracked_and_secret_masking(tmp_path, origin):
    data = tmp_path / "data"
    projects = [project(repo_path=str(origin["local"]))]
    task = compare.start(projects, "luochen211/wb#43", data, read=reader())
    cid = task["id"]
    wt_a = Path(task["candidates"][0]["worktree"])
    wt_b = Path(task["candidates"][1]["worktree"])

    # 方案 A：改已有文件 + 新增已提交文件 + 1 个未跟踪新文件
    (wt_a / "app.py").write_text("line1\nline2-fixed\nline3\nline4\n", encoding="utf-8")
    (wt_a / "helper.py").write_text("def ok():\n    return True\n", encoding="utf-8")
    sh("add", "app.py", "helper.py", cwd=wt_a)
    sh("commit", "-q", "-m", "feat: route refactor A", cwd=wt_a)
    (wt_a / "notes.txt").write_text("draft note 1\ndraft note 2\n", encoding="utf-8")

    # 方案 B：提交包含模拟密钥字符串以验证 diff 脱敏
    (wt_b / "app.py").write_text("line1\nTOKEN=ghp_1234567890abcdef123456\n", encoding="utf-8")
    sh("add", "app.py", cwd=wt_b)
    sh("commit", "-q", "-m", "fix: approach B", cwd=wt_b)

    refreshed = compare.detail(cid, data)
    a, b = refreshed["candidates"]

    assert a["commits"] == 1
    assert a["latest_commit"]["subject"] == "feat: route refactor A"
    assert a["latest_commit"]["author"] == "tester"
    assert a["dirty"] == 1  # notes.txt 未跟踪
    assert a["files_changed"] == 3  # app.py + helper.py + notes.txt
    assert a["insertions"] == 2 + 2 + 2  # app.py(+2,-1), helper.py(+2), notes.txt(+2)
    assert a["deletions"] == 1

    assert b["commits"] == 1
    assert b["latest_commit"]["subject"] == "fix: approach B"
    assert b["dirty"] == 0
    assert b["files_changed"] == 1
    assert b["insertions"] == 1 and b["deletions"] == 2

    diff_a = compare.get_diff(cid, "a", data)
    assert diff_a["files_changed"] == 3
    assert "line2-fixed" in diff_a["diff"]
    assert "notes.txt" in diff_a["diff"]
    assert diff_a["truncated"] is False

    diff_b = compare.get_diff(cid, "b", data)
    assert "ghp_1234567890abcdef123456" not in diff_b["diff"]
    assert "TOKEN=****" in diff_b["diff"]


def test_run_tests_and_record_test_status(tmp_path, origin):
    data = tmp_path / "data"
    projects = [project(repo_path=str(origin["local"]))]
    task = compare.start(projects, "luochen211/wb#44", data, read=reader())
    cid = task["id"]
    wt_a = Path(task["candidates"][0]["worktree"])
    wt_b = Path(task["candidates"][1]["worktree"])

    (wt_a / "test_ok.py").write_text(
        "import unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_pass(self):\n"
        "        print('5 passed in 0.1s')\n",
        encoding="utf-8",
    )
    (wt_b / "test_fail.py").write_text(
        "import unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_boom(self):\n"
        "        self.fail('fail sk-ant-secret1234567890')\n",
        encoding="utf-8",
    )

    # 方案 A 跑通过的受控字符串命令（经 shlex.split 解析且 shell=False）
    res_a = compare.run_test(cid, data, slot="a", command=f"{sys.executable} -m unittest test_ok.py")
    ts_a = res_a["candidates"][0]["test_status"]
    assert ts_a["state"] == "passed"
    assert ts_a["exit_code"] == 0
    assert "5 passed" in ts_a["output_tail"]

    # 方案 B：验证命令行里的敏感 token 经 run_detail.mask 脱敏，且绝不传 shell=True
    res_b = compare.run_test(
        cid, data, slot="b",
        command=[sys.executable, "-m", "unittest", "test_fail.py", "-k", "token=ghp_1234567890abcdef123456"],
    )
    ts_b = res_b["candidates"][1]["test_status"]
    assert "ghp_1234567890abcdef123456" not in ts_b["command"]
    assert "token=****" in ts_b["command"]

    # 方案 B 跑失败的命令（输出经 run_detail.mask 脱敏）
    res_b2 = compare.run_test(cid, data, slot="b", command=[sys.executable, "-m", "unittest", "test_fail.py"])
    ts_b2 = res_b2["candidates"][1]["test_status"]
    assert ts_b2["state"] == "failed"
    assert ts_b2["exit_code"] != 0
    assert "sk-ant-secret1234567890" not in ts_b2["output_tail"]
    assert "sk-****" in ts_b2["output_tail"]

    # 也支持外部登记测试状态
    recorded = compare.run_test(cid, data, slot="b", state="passed", summary="手工复跑已绿", exit_code=0)
    assert recorded["candidates"][1]["test_status"]["state"] == "passed"
    assert recorded["candidates"][1]["test_status"]["summary"] == "手工复跑已绿"


@pytest.mark.parametrize("bad_cmd", [
    "rm -rf /tmp/evil",
    "pytest; whoami",
    "pytest && whoami",
    "pytest || whoami",
    "pytest | cat /etc/passwd",
    "pytest $(whoami)",
    "pytest `whoami`",
    "pytest > /tmp/out",
    "python -c 'print(1)'",
    "python3 -c 'import os; os.system(\"id\")'",
    [sys.executable, "-c", "print(1)"],
    "python3 -uc 'print(1)'",
    "python3 -m os",
    "python3 evil.py",
    "node -e 'process.exit(0)'",
    "node --eval=1",
    "node script.js",
    "npx -c whoami",
    "npx evil-pkg",
    "npm install evil",
    "npm run deploy",
    "sh -c whoami",
    "/bin/sh -c whoami",
    "../bin/pytest",
    "make SHELL=/bin/sh test",
    "make deploy",
    "go run main.go",
    "go test -exec=/bin/sh ./...",
    "cargo run",
])
def test_run_test_rejects_shell_and_malicious_commands(tmp_path, origin, bad_cmd):
    data = tmp_path / "data"
    projects = [project(repo_path=str(origin["local"]))]
    task = compare.start(projects, "luochen211/wb#441", data, read=reader())
    with pytest.raises(ValueError):
        compare.run_test(task["id"], data, slot="a", command=bad_cmd)


def test_get_diff_skips_untracked_symlinks_and_oversized_files(tmp_path, origin, monkeypatch):
    data = tmp_path / "data"
    projects = [project(repo_path=str(origin["local"]))]
    task = compare.start(projects, "luochen211/wb#442", data, read=reader())
    cid = task["id"]
    wt_a = Path(task["candidates"][0]["worktree"])

    # 1. 指向 worktree 外部敏感文件的未跟踪符号链接
    secret_outside = tmp_path / "outside-secret.txt"
    secret_outside.write_text("TOP_SECRET_OUTSIDE_CONTENT\n", encoding="utf-8")
    os.symlink(secret_outside, wt_a / "leak_link.txt")

    # 2. 指向外部目录的符号链接目录
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "hidden.txt").write_text("ESCAPED_DIR_SECRET\n", encoding="utf-8")
    os.symlink(outside_dir, wt_a / "linked_dir")

    # 3. 超大未跟踪文件：验证在 lstat 检查后直接跳过，不会调用 read() 整文件读入内存
    big_file = wt_a / "huge.log"
    big_file.write_bytes(b"A" * (compare.UNTRACKED_MAX_BYTES + 1024))

    orig_read_bytes = Path.read_bytes

    def forbid_read_bytes(self):
        if self.name in ("huge.log", "leak_link.txt", "outside-secret.txt"):
            raise AssertionError(f"should not call read_bytes on {self}")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", forbid_read_bytes)

    diff = compare.get_diff(cid, "a", data)
    assert "TOP_SECRET_OUTSIDE_CONTENT" not in diff["diff"]
    assert "ESCAPED_DIR_SECRET" not in diff["diff"]
    assert "skipped: symlink" in diff["diff"]
    assert "skipped: file too large" in diff["diff"]
    # _inspect_worktree 也不应统计外部 symlink 或超大文件行数
    refreshed = compare.detail(cid, data)
    assert refreshed["candidates"][0]["insertions"] == 0


def test_background_runner_and_stop(tmp_path, origin, monkeypatch):
    data = tmp_path / "data"
    projects = [project(repo_path=str(origin["local"]))]

    # 假执行器脚本：在各自工作区写文件、提交并打印带密钥的日志
    fake_runner = tmp_path / "fake-runner.py"
    fake_runner.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, subprocess\n"
        "slot = os.environ['COMPARE_SLOT']\n"
        "pathlib.Path(f'out_{slot}.txt').write_text(f'done by {slot}\\n')\n"
        "env = {**os.environ, 'GIT_AUTHOR_NAME': 'bot', 'GIT_AUTHOR_EMAIL': 'b@x', 'GIT_COMMITTER_NAME': 'bot', 'GIT_COMMITTER_EMAIL': 'b@x'}\n"
        "subprocess.run(['git', 'add', f'out_{slot}.txt'], check=True, env=env)\n"
        "subprocess.run(['git', 'commit', '-q', '-m', f'auto commit {slot}'], check=True, env=env)\n"
        "print(f'slot={slot} token=ghp_abcdef1234567890abcd')\n",
        encoding="utf-8",
    )
    fake_runner.chmod(0o755)
    monkeypatch.setenv("WORKBENCH_COMPARE_RUNNER", str(fake_runner))

    task = compare.start(projects, "luochen211/wb#45", data, auto_run=True, read=reader())
    cid = task["id"]
    compare.wait_all(cid, timeout=15)

    done = compare.detail(cid, data)
    assert done["status"] == "done"
    for c in done["candidates"]:
        assert c["status"] == "done" and c["exit_code"] == 0
        assert c["commits"] == 1
        assert f"auto commit {c['slot']}" == c["latest_commit"]["subject"]
        assert "ghp_abcdef1234567890abcd" not in c["log_tail"]
        assert "token=****" in c["log_tail"]

    # 测 stop：启动一个慢脚本然后立即停止
    slow_runner = tmp_path / "slow-runner.py"
    slow_runner.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n", encoding="utf-8")
    slow_runner.chmod(0o755)
    monkeypatch.setenv("WORKBENCH_COMPARE_RUNNER", str(slow_runner))

    task2 = compare.start(projects, "luochen211/wb#46", data, auto_run=True, read=reader())
    cid2 = task2["id"]
    time.sleep(0.2)
    stopped = compare.stop(cid2, data)
    compare.wait_all(cid2, timeout=10)
    final2 = compare.detail(cid2, data)
    assert stopped["candidates"][0]["status"] == "stopped"
    assert all(c["status"] == "stopped" for c in final2["candidates"])


def test_pick_winner_and_cleanup_moves_losers_to_trash_and_prunes(tmp_path, origin):
    data = tmp_path / "data"
    projects = [project(repo_path=str(origin["local"]))]

    # 场景 1：先标记采纳，再调 cleanup 清理全部落选（胜出工作区保持完整）
    task = compare.start(projects, "luochen211/wb#50", data, read=reader())
    cid = task["id"]
    wt_a = Path(task["candidates"][0]["worktree"])
    wt_b = Path(task["candidates"][1]["worktree"])

    picked = compare.pick(cid, "a", data, trash_losers=False)
    assert picked["picked"] == "a" and picked["status"] == "picked"
    assert picked["candidates"][0]["outcome"] == "picked"
    assert picked["candidates"][1]["outcome"] == "rejected"
    assert wt_a.is_dir() and wt_b.is_dir()

    cleaned = compare.cleanup(cid, data, today="20261223")
    assert len(cleaned["moved"]) == 1 and cleaned["moved"][0]["slot"] == "b"
    assert wt_a.is_dir()  # 胜出方案未被误删
    assert not wt_b.exists()  # 落选方案已移走
    moved_b = Path(cleaned["moved"][0]["moved_to"])
    assert moved_b.is_dir() and moved_b.parent == tmp_path / "_待删除" / "20261223"
    manifest = (tmp_path / "_待删除" / "20261223" / "清单.md").read_text(encoding="utf-8")
    assert str(wt_b) in manifest and f"compare-{cid}-b" in manifest
    # git worktree prune 已生效，主仓库不再挂着已移走的 worktree
    porcelain = sh("worktree", "list", "--porcelain", cwd=origin["local"])
    assert str(wt_a) in porcelain
    assert str(wt_b) not in porcelain

    # 已被清理的方案不能再采纳或读 diff
    with pytest.raises(APIError) as exc:
        compare.pick(cid, "b", data)
    assert exc.value.status == 409
    with pytest.raises(APIError) as exc:
        compare.get_diff(cid, "b", data)
    assert exc.value.status == 409

    # 场景 2：pick(..., trash_losers=True) 一步采纳并先停止+join 正在运行的落选线程，再移走落选
    slow_runner = tmp_path / "slow-loser.py"
    slow_runner.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n", encoding="utf-8")
    slow_runner.chmod(0o755)
    old_runner = os.environ.get("WORKBENCH_COMPARE_RUNNER")
    os.environ["WORKBENCH_COMPARE_RUNNER"] = str(slow_runner)
    try:
        task2 = compare.start(projects, "luochen211/wb#51", data, auto_run=True, read=reader())
        time.sleep(0.2)
        wt2_a = Path(task2["candidates"][0]["worktree"])
        wt2_b = Path(task2["candidates"][1]["worktree"])
        picked2 = compare.pick(task2["id"], "b", data, trash_losers=True, today="20261223")
        assert picked2["picked"] == "b"
        assert wt2_b.is_dir() and not wt2_a.exists()
        assert picked2["candidates"][0]["trashed"] is True
        assert picked2["candidates"][0]["status"] == "cleaned"
        assert Path(picked2["candidates"][0]["trashed_to"]).is_dir()
        compare.stop(task2["id"], data, slot="b")
        compare.wait_all(task2["id"], timeout=10)
        # 落选状态不应被退出后的后台线程覆盖回 failed/done
        assert compare.detail(task2["id"], data)["candidates"][0]["status"] == "cleaned"
    finally:
        if old_runner is None:
            os.environ.pop("WORKBENCH_COMPARE_RUNNER", None)
        else:
            os.environ["WORKBENCH_COMPARE_RUNNER"] = old_runner


def test_refusals_and_validation(tmp_path, origin):
    data = tmp_path / "data"
    local = str(origin["local"])

    with pytest.raises(ValueError, match="owner/repo#编号"):
        compare.start([project(repo_path=local)], "bad-subject", data, read=reader())
    with pytest.raises(ValueError, match="owner/repo#编号"):
        compare.start([project(repo_path=local)], "../bad#1", data, read=reader())
    with pytest.raises(ValueError, match="不在登记"):
        compare.start([project(repo_path=local)], "someone/other#1", data, read=reader())
    with pytest.raises(ValueError, match="推送权限"):
        compare.start([project(repo_path=local, issue_scope="mine")], "luochen211/wb#1", data, read=reader())
    with pytest.raises(ValueError, match="已经关闭"):
        compare.start([project(repo_path=local)], "luochen211/wb#1", data, read=reader(state="CLOSED"))

    # 暂时不处理（snooze）的 issue 拒绝创建
    snooze.put(data, [{"subject": "luochen211/wb#88", "their_at": ""}], wait="1d")
    with pytest.raises(ValueError, match="暂时不处理"):
        compare.start([project(repo_path=local)], "luochen211/wb#88", data, read=reader())

    # 方案数量、runner 与 model 参数注入校验
    with pytest.raises(ValueError, match="2 到 3"):
        compare.start([project(repo_path=local)], "luochen211/wb#2", data, candidates=[{"slot": "a"}], read=reader())
    with pytest.raises(ValueError, match="不支持的执行器"):
        compare.start([project(repo_path=local)], "luochen211/wb#2", data,
                      candidates=[{"slot": "a", "runner": "evil"}, {"slot": "b", "runner": "codex"}], read=reader())
    with pytest.raises(ValueError, match="不能以 - 开头"):
        compare.start([project(repo_path=local)], "luochen211/wb#2", data,
                      candidates=[{"slot": "a", "runner": "claude", "model": "--dangerously-skip-permissions"},
                                  {"slot": "b", "runner": "codex"}], read=reader())

    # 拒绝清理工作区根目录之外的路径
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    with pytest.raises(APIError) as exc:
        compare._trash_worktree(str(outside), "", "test")
    assert exc.value.status == 409 and outside.is_dir()


def test_local_repo_without_origin_remote_and_clone_without_local_checkout(tmp_path, origin):
    data = tmp_path / "data"
    # 纯本地仓库（无 origin 远端）
    solo = tmp_path / "solo"
    sh("init", "-q", "-b", "main", str(solo))
    (solo / "README.md").write_text("hello\n", encoding="utf-8")
    sh("add", "README.md", cwd=solo)
    sh("commit", "-q", "-m", "init", cwd=solo)

    t_local = compare.start([project(repo_path=str(solo))], "luochen211/wb#60", data, read=reader())
    assert len(t_local["candidates"]) == 2
    assert all(Path(c["worktree"]).is_dir() for c in t_local["candidates"])

    # 无 repo_path 时从 remote 克隆
    t_clone = compare.start([project()], "luochen211/wb#61", data, read=reader(), remote=str(origin["bare"]))
    assert all(sh("rev-parse", "HEAD", cwd=c["worktree"]) == origin["head"] for c in t_clone["candidates"])


def test_http_routes_end_to_end_and_security(tmp_path, origin, monkeypatch):
    from personal import issues
    data = tmp_path / "data"
    monkeypatch.setattr(app, "DATA", data)
    monkeypatch.setattr(issues, "read_detail", reader("接口闭环测试"))
    monkeypatch.setattr(app, "active_project_config", lambda: [project(repo_path=str(origin["local"]))])

    web = app.make_web(0)
    thread = threading.Thread(target=web.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{web.server_port}"
    opener = build_opener(ProxyHandler({}))

    def get(path):
        with opener.open(Request(url + path)) as resp:
            return json.load(resp)

    def post(path, payload, origin_header=url):
        req = Request(
            url + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"X-Paihuo-Request": "1", "Origin": origin_header, "Content-Type": "application/json"},
        )
        with opener.open(req) as resp:
            return json.load(resp)

    try:
        # 1. 跨源 POST 被拒（403）
        with pytest.raises(HTTPError) as err:
            post("/api/compare/start", {"subject": "luochen211/wb#70"}, origin_header="https://evil.invalid")
        assert err.value.code == 403

        # 2. 创建双模型对比任务
        created = post("/api/compare/start", {"subject": "luochen211/wb#70"})
        cid = created["id"]
        assert len(created["candidates"]) == 2
        assert stat.S_IMODE((data / "compares.json").stat().st_mode) == 0o600

        # 3. 列表与详情查询
        listed = get("/api/compare?subject=luochen211/wb%2370")
        assert len(listed["items"]) == 1 and listed["items"][0]["id"] == cid

        # 在方案 A 做一次提交
        wt_a = Path(created["candidates"][0]["worktree"])
        (wt_a / "app.py").write_text("line1\nhttp-test\nline3\n", encoding="utf-8")
        sh("commit", "-q", "-am", "http commit A", cwd=wt_a)

        got = get(f"/api/compare/{cid}")
        assert got["candidates"][0]["commits"] == 1
        assert got["candidates"][0]["files_changed"] == 1

        # 4. 读取 Diff
        diff = get(f"/api/compare/{cid}/diff?slot=a")
        assert "http-test" in diff["diff"]

        # 5. 运行安全测试命令，并拒绝恶意命令
        (wt_a / "test_http.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
            encoding="utf-8",
        )
        tested = post(f"/api/compare/{cid}/test", {"slot": "a", "command": [sys.executable, "-m", "unittest", "test_http.py"]})
        assert tested["candidates"][0]["test_status"]["state"] == "passed"

        with pytest.raises(HTTPError) as bad_test:
            post(f"/api/compare/{cid}/test", {"slot": "a", "command": "pytest; whoami"})
        assert bad_test.value.code == 400

        # 6. 严格布尔校验：字符串 "false" 不触发 trash_losers / all
        picked_keep = post(f"/api/compare/{cid}/pick", {"slot": "a", "trash_losers": "false"})
        assert picked_keep["picked"] == "a"
        assert picked_keep["candidates"][1]["trashed"] is False

        # 采纳胜出方案并清理落选
        picked = post(f"/api/compare/{cid}/pick", {"slot": "a", "trash_losers": True})
        assert picked["picked"] == "a"
        assert picked["candidates"][1]["trashed"] is True
        assert not Path(picked["candidates"][1]["worktree"]).exists()

        # cleanup all="false" 不清理已采纳的胜出方案
        cleaned_partial = post(f"/api/compare/{cid}/cleanup", {"all": "false"})
        assert cleaned_partial["task"]["candidates"][0]["trashed"] is False

        # 7. 清理剩余方案
        cleaned = post(f"/api/compare/{cid}/cleanup", {"all": True})
        assert cleaned["task"]["status"] == "cleaned"

        # 8. 不存在的 ID 返回 404
        with pytest.raises(HTTPError) as err:
            get("/api/compare/0000-ffffff")
        assert err.value.code == 404
    finally:
        web.shutdown()
        web.server_close()
        thread.join()
