import { useCallback, useEffect, useRef, useState } from "react";
import { request } from "./api";
import type { Issue } from "./api";
import {
  COMPARE_EVENT, buttonBadgeText, canCompare, candidateStatusText, candidateStatusTone, compareDiffPath, compareListPath,
  compareTaskPath, diffLineKind, diffSummaryLine, hasActiveLosers, openCompare, testStatusText, testStatusTone, validCompareSubject,
} from "./CompareParts";
import type {
  CompareCandidate, CompareDiffReport, CompareListReport, CompareOpenDetail, ComparePreset, CompareTask,
} from "./CompareParts";
import "./compare.css";

// 高难 issue 双模型对比（Compare / Best-of-N）：
// 挂在 App 里一次（CompareHost），在 issue 详情用 CompareStart 按钮打开；全程本地 worktree 隔离，不写 GitHub。

const errorText = (e: unknown) => e instanceof Error ? e.message : "操作失败，请重试";
const clock = (value: string | null) =>
  value ? new Date(value).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false }) : "—";

export function CompareStart({ issue }: { issue: Issue }) {
  const [tasks, setTasks] = useState<CompareTask[]>([]);
  useEffect(() => {
    if (!canCompare(issue)) return;
    let alive = true;
    request<CompareListReport>(compareListPath(issue.subject))
      .then(res => { if (alive) setTasks(res.items); })
      .catch(() => {});
    return () => { alive = false; };
  }, [issue.subject, issue.scope, issue.push, issue.snooze]);

  if (!canCompare(issue)) return null;
  return <button
    title="为这条 issue 开两路隔离 worktree（默认方案 A: Claude Opus，方案 B: Codex），对比差异与测试后采纳胜出方案，不写 GitHub"
    onClick={() => openCompare(issue.subject, issue.title)}
  >
    {buttonBadgeText(tasks)}
  </button>;
}

export function CompareHost() {
  const [target, setTarget] = useState<CompareOpenDetail | null>(null);
  useEffect(() => {
    const onOpen = (event: Event) => {
      const detail = (event as CustomEvent<CompareOpenDetail>).detail;
      if (detail && typeof detail.subject === "string" && validCompareSubject(detail.subject)) {
        setTarget(detail);
      }
    };
    window.addEventListener(COMPARE_EVENT, onOpen);
    return () => window.removeEventListener(COMPARE_EVENT, onOpen);
  }, []);
  return target ? <CompareDialog key={target.subject} target={target} close={() => setTarget(null)} /> : null;
}

function CompareDialog({ target, close }: { target: CompareOpenDetail; close: () => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  const [items, setItems] = useState<CompareTask[]>([]);
  const [presets, setPresets] = useState<ComparePreset[]>([]);
  const [preset, setPreset] = useState("opus-vs-codex");
  const [prompt, setPrompt] = useState("");
  const [autoRun, setAutoRun] = useState(false);
  const [activeId, setActiveId] = useState("");
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [diffView, setDiffView] = useState<CompareDiffReport | null>(null);
  const [testCmds, setTestCmds] = useState<Record<string, string>>({});

  useEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);

  const load = useCallback(async (keepId?: string) => {
    setLoading(true);
    setError("");
    try {
      const got = await request<CompareListReport>(compareListPath(target.subject));
      setItems(got.items);
      setPresets(got.presets);
      if (got.default_preset) setPreset(p => p || got.default_preset);
      setActiveId(prev => {
        const want = keepId ?? prev;
        if (want && got.items.some(i => i.id === want)) return want;
        return got.items[0]?.id ?? "";
      });
    } catch (e) {
      setError(errorText(e));
    } finally {
      setLoading(false);
    }
  }, [target.subject]);

  useEffect(() => { void load(); }, [load]);

  const active = items.find(i => i.id === activeId) ?? items[0] ?? null;
  const anyRunning = !!active && active.candidates.some(c => c.status === "running");

  useEffect(() => {
    if (!anyRunning || !active) return;
    const id = setInterval(() => {
      const path = compareTaskPath(active.id);
      if (!path) return;
      request<CompareTask>(path).then(updated => {
        setItems(prev => prev.map(item => item.id === updated.id ? updated : item));
      }).catch(() => {});
    }, 3000);
    return () => clearInterval(id);
  }, [anyRunning, active?.id]);

  const replaceTask = (updated: CompareTask) => {
    setItems(prev => {
      const exists = prev.some(i => i.id === updated.id);
      return exists ? prev.map(i => i.id === updated.id ? updated : i) : [updated, ...prev];
    });
    setActiveId(updated.id);
  };

  const createTask = async () => {
    setBusy("create"); setError(""); setNotice(""); setDiffView(null);
    try {
      const created = await request<CompareTask>("/api/compare/start", {
        subject: target.subject,
        preset,
        prompt: prompt.trim(),
        auto_run: autoRun,
      });
      replaceTask(created);
      setPrompt("");
      setNotice(`已创建双模型对比 ${created.id}，两路隔离 worktree 已就绪${autoRun ? "并已开始后台执行" : ""}。`);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy("");
    }
  };

  const runAction = async (key: string, fn: () => Promise<void>) => {
    setBusy(key); setError(""); setNotice("");
    try { await fn(); } catch (e) { setError(errorText(e)); } finally { setBusy(""); }
  };

  const openDiff = async (taskId: string, slot: string) => {
    const path = compareDiffPath(taskId, slot);
    if (!path) return;
    await runAction(`diff-${slot}`, async () => {
      const got = await request<CompareDiffReport>(path);
      setDiffView(got);
    });
  };

  return <dialog ref={ref} className="detail compare-dialog" aria-label="双模型对比" onCancel={event => { event.preventDefault(); close(); }}>
    <button className="close" onClick={close} aria-label="关闭双模型对比">关闭 ×</button>
    <div className="eyebrow">{target.subject} · 双模型对比（Best-of-N）</div>
    <h2>{target.title || active?.title || target.subject}</h2>
    <p className="meta">为同一条 issue 开两路隔离 git worktree 与独立分支（<code>compare-&lt;id&gt;-a/b</code>），全程只在本地对比差异和测试结果，不写 GitHub、不推送、不开 PR。</p>

    <section className="detail-section">
      <div className="compare-create">
        <div className="compare-create-row">
          <label>
            组合：
            <select value={preset} onChange={e => setPreset(e.target.value)} disabled={!!busy}>
              {(presets.length ? presets : [{ id: "opus-vs-codex", label: "Claude Opus vs Codex（默认）", candidates: [] }]).map(p =>
                <option key={p.id} value={p.id}>{p.label}</option>
              )}
            </select>
          </label>
          <input type="text" value={prompt} onChange={e => setPrompt(e.target.value)} disabled={!!busy}
            placeholder="可选补充要求（例如：优先保证测试覆盖和最小改动）" />
        </div>
        <div className="compare-create-row">
          <label><input type="checkbox" checked={autoRun} onChange={e => setAutoRun(e.target.checked)} disabled={!!busy} /> 创建后立即后台并发执行</label>
          <button className="primary" disabled={!!busy} onClick={() => void createTask()}>
            {busy === "create" ? "正在创建双工作区…" : "＋ 新建双模型对比"}
          </button>
          <button className="text-button" disabled={loading || !!busy} onClick={() => void load(active?.id)}>
            {loading ? "刷新中…" : "↻ 刷新差异"}
          </button>
        </div>
      </div>
    </section>

    {error && <div className="error" role="alert">{error}</div>}
    {notice && <div className="success-note" role="status">{notice}</div>}

    {items.length > 1 && <div className="compare-tabs" role="tablist" aria-label="历史对比任务">
      {items.map(t => <button key={t.id} role="tab" aria-selected={active?.id === t.id}
        className={`compare-tab${active?.id === t.id ? " active" : ""}`}
        onClick={() => { setActiveId(t.id); setDiffView(null); }}>
        {t.id}{t.picked ? ` · 已采纳 ${t.picked.toUpperCase()}` : ""}
      </button>)}
    </div>}

    {!active && !loading && <p className="meta">这条 issue 还没有双模型对比任务。点上方「新建双模型对比」即可创建两路隔离 worktree。</p>}

    {active && <>
      <div className="compare-grid">
        {active.candidates.map(c => <CandidateCard
          key={c.slot}
          task={active}
          c={c}
          busy={busy}
          testCmd={testCmds[`${active.id}:${c.slot}`] ?? c.test_status?.command ?? ""}
          setTestCmd={v => setTestCmds(prev => ({ ...prev, [`${active.id}:${c.slot}`]: v }))}
          onDiff={() => void openDiff(active.id, c.slot)}
          onRun={() => void runAction(`run-${c.slot}`, async () => {
            const updated = await request<CompareTask>(compareTaskPath(active.id, "run")!, { slot: c.slot });
            replaceTask(updated);
            setNotice(`已启动方案 ${c.slot.toUpperCase()} 后台执行。`);
          })}
          onStop={() => void runAction(`stop-${c.slot}`, async () => {
            const updated = await request<CompareTask>(compareTaskPath(active.id, "stop")!, { slot: c.slot });
            replaceTask(updated);
            setNotice(`已停止方案 ${c.slot.toUpperCase()}。`);
          })}
          onTest={cmd => void runAction(`test-${c.slot}`, async () => {
            const updated = await request<CompareTask>(compareTaskPath(active.id, "test")!, { slot: c.slot, command: cmd });
            replaceTask(updated);
            setNotice(`方案 ${c.slot.toUpperCase()} 测试已运行完成。`);
          })}
          onPick={trashLosers => void runAction(`pick-${c.slot}`, async () => {
            const updated = await request<CompareTask>(compareTaskPath(active.id, "pick")!, { slot: c.slot, trash_losers: trashLosers });
            replaceTask(updated);
            setDiffView(null);
            setNotice(trashLosers
              ? `已采纳方案 ${c.slot.toUpperCase()}（${c.branch}），落选工作区已安全移入 _待删除 并完成 worktree prune。`
              : `已标记采纳方案 ${c.slot.toUpperCase()}（${c.branch}），落选工作区暂保留。`);
          })}
          onCleanup={() => void runAction(`clean-${c.slot}`, async () => {
            const res = await request<{ task: CompareTask; moved: { slot: string; moved_to: string }[] }>(
              compareTaskPath(active.id, "cleanup")!, { slots: [c.slot] },
            );
            replaceTask(res.task);
            if (diffView?.slot === c.slot) setDiffView(null);
            setNotice(`方案 ${c.slot.toUpperCase()} 的工作区已移入 _待删除 并记清单。`);
          })}
        />)}
      </div>

      {diffView && <section className="compare-diff-box" aria-label="Diff 详情">
        <div className="compare-diff-head">
          <strong>方案 {diffView.slot.toUpperCase()}（{diffView.branch}）· {diffView.files_changed} 个文件 · +{diffView.insertions} −{diffView.deletions}{diffView.truncated ? " · 已截断至 200KB" : ""}</strong>
          <button className="text-button" onClick={() => setDiffView(null)}>收起差异</button>
        </div>
        {diffView.diff ? <div className="compare-diff-lines">
          {diffView.diff.split("\n").map((line, i) => <div key={i} className={`compare-diff-line ${diffLineKind(line)}`}>{line || " "}</div>)}
        </div> : <p className="meta" style={{ padding: "10px 12px" }}>相对主线（{diffView.base_sha.slice(0, 10)}）暂无改动。</p>}
      </section>}

      <div className="compare-footer">
        <span className="meta">任务 {active.id} · 创建于 {clock(active.created_at)}{active.picked ? ` · 已采纳方案 ${active.picked.toUpperCase()}` : ""}</span>
        <div className="compare-actions">
          {hasActiveLosers(active) && <button disabled={!!busy} onClick={() => void runAction("clean-losers", async () => {
            const res = await request<{ task: CompareTask }>(compareTaskPath(active.id, "cleanup")!, {});
            replaceTask(res.task);
            setNotice("已将全部落选工作区安全移入 _待删除 并执行 git worktree prune。");
          })}>{busy === "clean-losers" ? "清理中…" : "清理全部落选工作区（移入 _待删除）"}</button>}
        </div>
      </div>
    </>}
  </dialog>;
}

interface CardProps {
  task: CompareTask;
  c: CompareCandidate;
  busy: string;
  testCmd: string;
  setTestCmd: (v: string) => void;
  onDiff: () => void;
  onRun: () => void;
  onStop: () => void;
  onTest: (cmd: string) => void;
  onPick: (trashLosers: boolean) => void;
  onCleanup: () => void;
}

function CandidateCard({ c, busy, testCmd, setTestCmd, onDiff, onRun, onStop, onTest, onPick, onCleanup }: CardProps) {
  const picked = c.outcome === "picked";
  const canOperate = !c.trashed && c.worktree_exists;
  return <article className={`compare-card${picked ? " picked" : ""}${c.trashed ? " trashed" : ""}`}>
    <div className="compare-card-head">
      <strong>{c.label}</strong>
      <span className={`tag ${candidateStatusTone(c)}`}>{candidateStatusText(c)}</span>
      <span className={`tag ${testStatusTone(c.test_status)}`}>{testStatusText(c.test_status)}</span>
    </div>

    <div className="compare-meta-grid">
      <div>模型：<code>{c.runner} / {c.model}</code></div>
      <div>分支：<code>{c.branch}</code>（基线 <code>{c.base}@{c.base_sha.slice(0, 8)}</code>）</div>
      <div>工作区：<code>{c.worktree}</code>{c.trashed && c.trashed_to ? <> → 已移至 <code>{c.trashed_to}</code></> : null}</div>
    </div>

    <div className="compare-metrics">
      <span>{diffSummaryLine(c)}</span>
      <span className="ins">+{c.insertions}</span>
      <span className="del">−{c.deletions}</span>
      {c.seconds != null && <span>耗时 {c.seconds}s</span>}
    </div>

    {c.latest_commit ? <div className="compare-commit">
      <code>{c.latest_commit.short_sha}</code>
      <span>{c.latest_commit.subject}</span>
      <div className="meta">{c.latest_commit.author} · {clock(c.latest_commit.committed_at)}</div>
    </div> : <div className="meta">相对主线还没有新提交</div>}

    {c.test_status?.summary && <div className="meta">测试摘要：{c.test_status.summary}{c.test_status.seconds != null ? `（${c.test_status.seconds}s）` : ""}</div>}
    {c.error && <div className="error">{c.error}</div>}

    {canOperate && <div className="compare-test-bar">
      <input type="text" value={testCmd} onChange={e => setTestCmd(e.target.value)} disabled={!!busy}
        placeholder="测试命令（如 pytest -q / npm test）" aria-label={`方案 ${c.slot} 测试命令`} />
      <button disabled={!!busy || !testCmd.trim()} onClick={() => onTest(testCmd.trim())}>
        {busy === `test-${c.slot}` ? "测验中…" : "跑测试"}
      </button>
    </div>}

    {c.dispatch?.shell_command && <details className="compare-dispatch">
      <summary>受控派单命令（本地隔离，不写 GitHub）</summary>
      <pre>{c.dispatch.shell_command}</pre>
    </details>}

    {c.log_tail && <details className="compare-dispatch">
      <summary>最近运行日志（已脱敏）</summary>
      <pre className="compare-log">{c.log_tail}</pre>
    </details>}

    <div className="compare-actions">
      {canOperate && <button disabled={!!busy} onClick={onDiff}>{busy === `diff-${c.slot}` ? "读取中…" : "看 Diff"}</button>}
      {canOperate && c.status !== "running" && <button disabled={!!busy} onClick={onRun}>
        {busy === `run-${c.slot}` ? "启动中…" : c.status === "ready" ? "启动执行" : "重新执行"}
      </button>}
      {c.status === "running" && <button disabled={!!busy} onClick={onStop}>停止</button>}
      {canOperate && !picked && <button className="primary" disabled={!!busy} onClick={() => onPick(true)}>
        {busy === `pick-${c.slot}` ? "处理中…" : "采纳并清理落选"}
      </button>}
      {canOperate && !picked && <button disabled={!!busy} onClick={() => onPick(false)}>仅标记采纳</button>}
      {canOperate && <button className="text-button" disabled={!!busy} onClick={onCleanup}>移入 _待删除</button>}
    </div>
  </article>;
}
