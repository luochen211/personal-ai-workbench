// 双模型对比（CompareParts.ts）：准入条件、接口路径、状态与 Diff 摘要文案、窗口事件
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  COMPARE_EVENT,
  buttonBadgeText,
  canCompare,
  candidateStatusText,
  candidateStatusTone,
  compareDiffPath,
  compareListPath,
  compareTaskPath,
  diffLineKind,
  diffSummaryLine,
  hasActiveLosers,
  openCompare,
  testStatusText,
  testStatusTone,
  validCompareSubject,
} from "../src/CompareParts.ts";

test("canCompare matches pushable non-hub non-snoozed issues", () => {
  assert.equal(canCompare({ scope: "", snooze: null }), true);
  assert.equal(canCompare({ scope: "mine", push: true, snooze: null }), true);
  assert.equal(canCompare({ scope: "mine", push: false, snooze: null }), false);
  assert.equal(canCompare({ scope: "", snooze: { at: "2026-12-23", until: "", line: "", from: "todo" } }), false);
});

test("subject and API paths validate strictly", () => {
  assert.equal(validCompareSubject("luochen211/wb#42"), true);
  assert.equal(validCompareSubject("luochen211/wb#0"), false);
  assert.equal(validCompareSubject("../bad#1"), false);
  assert.equal(compareListPath(), "/api/compare");
  assert.equal(compareListPath("luochen211/wb#42"), "/api/compare?subject=luochen211%2Fwb%2342");
  assert.equal(compareTaskPath("1223-a1b2c3"), "/api/compare/1223-a1b2c3");
  assert.equal(compareTaskPath("1223-a1b2c3", "pick"), "/api/compare/1223-a1b2c3/pick");
  assert.equal(compareTaskPath("../bad", "pick"), null);
  assert.equal(compareDiffPath("1223-a1b2c3", "a"), "/api/compare/1223-a1b2c3/diff?slot=a");
  assert.equal(compareDiffPath("1223-a1b2c3", "bad/slot"), null);
});

test("status, test badges, diff summary and loser detection format cleanly", () => {
  assert.equal(candidateStatusText({ status: "ready", outcome: "pending", trashed: false }), "工作区就绪");
  assert.equal(candidateStatusText({ status: "done", outcome: "picked", trashed: false }), "已采纳");
  assert.equal(candidateStatusText({ status: "cleaned", outcome: "rejected", trashed: true }), "已移入待删除");
  assert.equal(candidateStatusTone({ status: "done", outcome: "picked", trashed: false }), "ok");
  assert.equal(candidateStatusTone({ status: "failed", outcome: "pending", trashed: false }), "bad");
  assert.equal(candidateStatusTone({ status: "running", outcome: "pending", trashed: false }), "warn");

  assert.equal(testStatusText(undefined), "未跑测试");
  assert.equal(testStatusText({ state: "passed", command: "", exit_code: 0, summary: "", output_tail: "", ran_at: null, seconds: null }), "测试通过");
  assert.equal(testStatusTone({ state: "passed", command: "", exit_code: 0, summary: "", output_tail: "", ran_at: null, seconds: null }), "ok");
  assert.equal(testStatusTone({ state: "failed", command: "", exit_code: 1, summary: "", output_tail: "", ran_at: null, seconds: null }), "bad");

  assert.equal(diffSummaryLine({ files_changed: 3, insertions: 42, deletions: 7, commits: 2, dirty: 0 }), "3 个文件 · +42 −7 · 2 个提交");
  assert.equal(diffSummaryLine({ files_changed: 1, insertions: 2, deletions: 0, commits: 0, dirty: 1 }), "1 个文件 · +2 −0 · 0 个提交 · 1 处未提交");

  assert.equal(diffLineKind("+++ b/a.py"), "meta");
  assert.equal(diffLineKind("@@ -1,2 +1,3 @@"), "hunk");
  assert.equal(diffLineKind("+hello"), "add");
  assert.equal(diffLineKind("-old"), "del");
  assert.equal(diffLineKind(" ctx"), "ctx");

  const task = {
    id: "1223-abcdef",
    subject: "o/r#1",
    repo: "o/r",
    number: 1,
    project_id: "r",
    project_name: "R",
    title: "T",
    prompt: "",
    status: "picked",
    picked: "a",
    picked_at: null,
    created_at: "",
    updated_at: "",
    candidates: [
      { slot: "a", status: "done", outcome: "picked", trashed: false },
      { slot: "b", status: "done", outcome: "rejected", trashed: false },
    ],
  };
  assert.equal(buttonBadgeText([]), "双模型对比");
  assert.equal(buttonBadgeText([task]), "双模型对比（已采纳 A）");
  assert.equal(hasActiveLosers(task), true);
  assert.equal(hasActiveLosers({ ...task, candidates: [task.candidates[0], { ...task.candidates[1], trashed: true }] }), false);
});

test("openCompare dispatches one window custom event with subject and title", () => {
  const seen = [];
  globalThis.window = new EventTarget();
  globalThis.window.addEventListener(COMPARE_EVENT, e => seen.push(e.detail));
  try {
    openCompare("luochen211/wb#42", "标题");
    openCompare("invalid");
  } finally {
    delete globalThis.window;
  }
  assert.deepEqual(seen, [{ subject: "luochen211/wb#42", title: "标题" }]);
});
