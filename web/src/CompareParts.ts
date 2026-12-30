import type { Issue } from "./api";

// 高难 issue 双模型对比（Compare / Best-of-N）：纯 TS 类型与换算函数（无 JSX，供 node --test 直接测试）

export const COMPARE_EVENT = "paihuo:compare";

export interface ComparePresetCandidate {
  slot: string;
  label: string;
  runner: "claude" | "codex";
  model: string;
}

export interface ComparePreset {
  id: string;
  label: string;
  candidates: ComparePresetCandidate[];
}

export interface CompareModel {
  runner: "claude" | "codex";
  model: string;
  label: string;
}

export interface CompareCommit {
  sha: string;
  short_sha: string;
  subject: string;
  author: string;
  committed_at: string;
}

export interface CompareChangedFile {
  path: string;
  insertions: number;
  deletions: number;
  untracked: boolean;
}

export interface CompareTestStatus {
  state: "not_run" | "running" | "passed" | "failed" | "error";
  command: string;
  exit_code: number | null;
  summary: string;
  output_tail: string;
  ran_at: string | null;
  seconds: number | null;
}

export interface CompareDispatch {
  command: string[];
  shell_command: string;
  cwd: string;
  prompt: string;
  no_github_writes: boolean;
}

export interface CompareCandidate {
  slot: string;
  label: string;
  runner: "claude" | "codex";
  model: string;
  status: "ready" | "running" | "done" | "failed" | "stopped" | "cleaned";
  outcome: "pending" | "picked" | "rejected";
  worktree: string;
  worktree_exists: boolean;
  branch: string;
  base: string;
  base_sha: string;
  head_sha: string;
  commits: number;
  latest_commit: CompareCommit | null;
  dirty: number;
  files_changed: number;
  insertions: number;
  deletions: number;
  changed_files: CompareChangedFile[];
  diff_stat: string;
  dispatch: CompareDispatch;
  started_at: string | null;
  finished_at: string | null;
  seconds: number | null;
  exit_code: number | null;
  error: string;
  trashed: boolean;
  trashed_at: string | null;
  trashed_to: string;
  log_tail: string;
  test_status: CompareTestStatus;
}

export interface CompareTask {
  id: string;
  subject: string;
  repo: string;
  number: number;
  project_id: string;
  project_name: string;
  title: string;
  prompt: string;
  status: "ready" | "running" | "done" | "stopped" | "picked" | "cleaned";
  picked: string | null;
  picked_at: string | null;
  created_at: string;
  updated_at: string;
  candidates: CompareCandidate[];
}

export interface CompareListReport {
  items: CompareTask[];
  presets: ComparePreset[];
  models: CompareModel[];
  default_preset: string;
}

export interface CompareDiffReport {
  id: string;
  slot: string;
  label: string;
  branch: string;
  base_sha: string;
  stat: string;
  diff: string;
  files_changed: number;
  insertions: number;
  deletions: number;
  latest_commit: CompareCommit | null;
  truncated: boolean;
}

export interface CompareOpenDetail {
  subject: string;
  title?: string;
}

const SUBJECT_RE = /^[A-Za-z0-9][\w.-]*\/[A-Za-z0-9][\w.-]*#[1-9][0-9]*$/;
const ID_RE = /^[a-z0-9][a-z0-9-]{3,40}$/;

/** 哪些 issue 允许发起双模型对比：同「在终端自己做」，自己的仓库或有 push_access、未接管、未搁置。 */
export const canCompare = (i: Pick<Issue, "scope" | "push" | "snooze">) =>
  !i.snooze && (!i.scope || !!i.push);

export const validCompareSubject = (subject: string) => SUBJECT_RE.test(subject.trim());

export const compareListPath = (subject?: string) =>
  subject ? `/api/compare?subject=${encodeURIComponent(subject)}` : "/api/compare";

export const compareTaskPath = (id: string, action?: "run" | "stop" | "test" | "pick" | "cleanup") => {
  if (!ID_RE.test(id)) return null;
  return action ? `/api/compare/${id}/${action}` : `/api/compare/${id}`;
};

export const compareDiffPath = (id: string, slot: string) => {
  if (!ID_RE.test(id) || !/^[a-z0-9]{1,12}$/.test(slot)) return null;
  return `/api/compare/${id}/diff?slot=${encodeURIComponent(slot)}`;
};

export const openCompare = (subject: string, title?: string) => {
  if (!validCompareSubject(subject)) return;
  window.dispatchEvent(new CustomEvent<CompareOpenDetail>(COMPARE_EVENT, { detail: { subject, title } }));
};

export const candidateStatusText = (c: Pick<CompareCandidate, "status" | "outcome" | "trashed">) => {
  if (c.outcome === "picked") return "已采纳";
  if (c.trashed || c.status === "cleaned") return "已移入待删除";
  if (c.outcome === "rejected") return "已落选";
  const map: Record<string, string> = {
    ready: "工作区就绪",
    running: "运行中",
    done: "已完成",
    failed: "执行失败",
    stopped: "已停止",
    cleaned: "已清理",
  };
  return map[c.status] ?? c.status;
};

export const candidateStatusTone = (c: Pick<CompareCandidate, "status" | "outcome" | "trashed">) => {
  if (c.outcome === "picked") return "ok";
  if (c.status === "failed") return "bad";
  if (c.status === "running") return "warn";
  return "";
};

export const testStatusText = (t: CompareTestStatus | undefined) => {
  if (!t || t.state === "not_run") return "未跑测试";
  const map: Record<CompareTestStatus["state"], string> = {
    not_run: "未跑测试",
    running: "测试中…",
    passed: "测试通过",
    failed: "测试失败",
    error: "测试异常",
  };
  return map[t.state] ?? t.state;
};

export const testStatusTone = (t: CompareTestStatus | undefined) => {
  if (!t) return "";
  if (t.state === "passed") return "ok";
  if (t.state === "failed" || t.state === "error") return "bad";
  if (t.state === "running") return "warn";
  return "";
};

export const diffSummaryLine = (c: Pick<CompareCandidate, "files_changed" | "insertions" | "deletions" | "commits" | "dirty">) => {
  const parts = [`${c.files_changed} 个文件`, `+${c.insertions} −${c.deletions}`, `${c.commits} 个提交`];
  if (c.dirty > 0) parts.push(`${c.dirty} 处未提交`);
  return parts.join(" · ");
};

export const buttonBadgeText = (tasks: CompareTask[]) => {
  if (!tasks.length) return "双模型对比";
  const latest = tasks[0];
  if (latest.picked) return `双模型对比（已采纳 ${latest.picked.toUpperCase()}）`;
  if (latest.candidates.some(c => c.status === "running")) return "双模型对比（运行中）";
  if (latest.status === "cleaned") return "双模型对比（已清理）";
  return `双模型对比（${tasks.length} 组）`;
};

export const hasActiveLosers = (task: CompareTask) =>
  !!task.picked && task.candidates.some(c => c.slot !== task.picked && !c.trashed);

export const diffLineKind = (line: string): "add" | "del" | "hunk" | "meta" | "ctx" => {
  if (line.startsWith("+++") || line.startsWith("---") || line.startsWith("diff --git") || line.startsWith("index ") || line.startsWith("new file")) return "meta";
  if (line.startsWith("@@")) return "hunk";
  if (line.startsWith("+")) return "add";
  if (line.startsWith("-")) return "del";
  return "ctx";
};
