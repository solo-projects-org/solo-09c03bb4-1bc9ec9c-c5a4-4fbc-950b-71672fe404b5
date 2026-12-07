#!/usr/bin/env node
/*
 * 前端交互冒烟（jsdom）：加载真实 templates/index.html 与服务端分发的
 * /static/app.js，对接一个已运行的服务（默认 http://127.0.0.1:5000，
 * 可用环境变量 SMOKE_BASE 覆盖，例如 SMOKE_BASE=http://127.0.0.1:5055）。
 *
 * 用法：
 *   1) 先启动服务（docker compose up --build，或
 *      CARBON_DATA_DIR=./data python3 -m app.cli bootstrap &&
 *      CARBON_DATA_DIR=./data python3 -m gunicorn --bind 127.0.0.1:5000 'app.web:create_app()'）
 *   2) 安装 jsdom（仓库不依赖 npm）：
 *        npm install jsdom@24 --no-save
 *      或在任意目录安装后用 NODE_PATH 指向其 node_modules。
 *   3) node scripts/jsdom_smoke.cjs
 *
 * 覆盖：默认样例自动出结果；旧批同名歧义阻断 → 矩阵标记 → 一键/手动取消
 * 勾选恢复；明细复制；缺原文整批停算；停算期间换报；粘贴歧义新报被退回；
 * 全过程无页面脚本错误。退出码 0 表示全部通过。
 */
"use strict";

const fs = require("fs");
const path = require("path");

let JSDOM;
try {
  ({ JSDOM } = require("jsdom"));
} catch (err) {
  console.error("缺少 jsdom：请先 `npm install jsdom@24`（或设置 NODE_PATH 指向含 jsdom 的 node_modules）。");
  console.error("原始错误：", err.message);
  process.exit(2);
}

const ROOT = path.resolve(__dirname, "..");
const BASE = (process.env.SMOKE_BASE || "http://127.0.0.1:5000").replace(/\/+$/, "");
const html = fs.readFileSync(path.join(ROOT, "templates", "index.html"), "utf8");
const legacyPath = path.join(ROOT, "sample", "legacy_ambiguous.json");

let pass = 0, fail = 0;
const failures = [];
function check(name, cond, detail = "") {
  if (cond) { pass++; console.log("  PASS", name); }
  else { fail++; failures.push(name + " :: " + detail); console.log("  FAIL", name, detail); }
}
const sleep = ms => new Promise(r => setTimeout(r, ms));
async function waitUntil(fn, { timeout = 15000, label = "" } = {}) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeout) {
    try { const v = fn(); if (v) return v; } catch (_) { /* 轮询 */ }
    await sleep(120);
  }
  throw new Error("waitUntil timeout: " + label);
}

const pageErrors = [];
const dom = new JSDOM(html, {
  url: BASE + "/",
  runScripts: "dangerously",
  resources: "usable",
  pretendToBeVisual: true,
  beforeParse(window) {
    window.fetch = (url, opts) =>
      globalThis.fetch(new URL(String(url), BASE + "/").toString(), opts);
    window.matchMedia = window.matchMedia || (() => ({
      matches: false, addListener() {}, removeListener() {},
      addEventListener() {}, removeEventListener() {},
    }));
    window.navigator.clipboard = { writeText: async () => {} };
    const origError = window.console.error;
    window.console.error = (...a) => { pageErrors.push(a.map(String).join(" ")); origError.apply(window.console, a); };
    window.addEventListener("error", e => pageErrors.push("window.error: " + e.message));
  },
});
const { window } = dom;
const document = window.document;

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
const click = el => el.dispatchEvent(new window.MouseEvent("click", { bubbles: true, cancelable: true }));
function setCheckboxAndChange(chk, checked) {
  chk.checked = checked;
  chk.dispatchEvent(new window.Event("change", { bubbles: true }));
}

(async () => {
  try {
    await waitUntil(() => $$("#resultTbody tr.sum-row").length === 8, { label: "initial 8 results" });
    check("初始样例自动渲染 8 套结果", $$("#resultTbody tr.sum-row").length === 8);
    check("初始无阻断面板", $("#blockPanel").hidden === true);
    check("初始审计面板为干净结论", /未发现歧义/.test($("#auditPanel").textContent));
    check("导出按钮已启用", $("#btnExport").disabled === false);

    click($("#btnLoadLegacyAmb"));
    await waitUntil(() => !$("#blockPanel").hidden && /仍有 2 套歧义配方/.test($("#blockPanel").textContent),
      { label: "ambiguous block panel" });
    check("歧义阻断面板出现且文案正确", /本次不给差额和复算 JSON/.test($("#blockPanel").textContent));
    check("阻断时结果表隐藏", $("#resultTable").hidden === true);
    check("阻断时无结果行", $$("#resultTbody tr.sum-row").length === 0);
    check("阻断面板列出 2 个歧义配方块", $$("#blockPanel .audit-holder").length === 2);
    const blockText = $("#blockPanel").textContent;
    check("阻断面板含原引用「水泥」", blockText.includes("水泥"));
    check("阻断面板含候选编号 CEM-PO425 / CEM-PC325",
      blockText.includes("CEM-PO425") && blockText.includes("CEM-PC325"));
    check("批号徽章切到 LEGACY-AMB-0001", $("#batchNo").textContent === "LEGACY-AMB-0001", $("#batchNo").textContent);

    await waitUntil(() => $$("#recipeTable tbody tr.row-ambiguous").length === 2, { label: "row marks" });
    check("配方表 2 行标记 row-ambiguous", $$("#recipeTable tbody tr.row-ambiguous").length === 2);
    check("材料表头 2 个同名列标记", $$("#recipeTable thead th.mat-dup").length === 2);
    check("歧义行存在静默落点单元格 cell-assigned", $$("#recipeTable td.cell-assigned").length >= 2,
      String($$("#recipeTable td.cell-assigned").length));
    check("歧义行有「材料引用歧义」徽标", $$("#recipeTable .amb-tag.amb").length === 2);
    check("审计卡片展示同名材料组", $$("#auditPanel .dup-group").length === 1);

    click($("#btnUncheckAmbiguous"));
    await waitUntil(() => $$("#resultTbody tr.sum-row").length === 4 && $("#blockPanel").hidden,
      { label: "recovery after quick uncheck" });
    check("一键取消后恢复 4 套结果", $$("#resultTbody tr.sum-row").length === 4);
    check("阻断面板已隐藏", $("#blockPanel").hidden);
    check("导出按钮恢复启用", $("#btnExport").disabled === false);
    check("已选计数为 4 / 6 套", /已选 4 \/ 6 套/.test($("#selCount").textContent), $("#selCount").textContent);
    const firstRows = $$("#resultTbody tr.sum-row").map(tr => tr.textContent).join("");
    check("恢复结果包含 LEG-R3~R6", ["LEG-R3", "LEG-R4", "LEG-R5", "LEG-R6"].every(id => firstRows.includes(id)));
    check("恢复结果不含歧义 LEG-R1/R2", !firstRows.includes("LEG-R1") && !firstRows.includes("LEG-R2"));

    const chk0 = $(`#recipeTable tbody .row-chk[data-idx="0"]`);
    setCheckboxAndChange(chk0, true);
    await waitUntil(() => !$("#blockPanel").hidden && /仍有 1 套歧义配方/.test($("#blockPanel").textContent),
      { label: "re-block after recheck R1" });
    check("重新勾选 LEG-R1 后再次阻断（只 1 套）", /仍有 1 套歧义配方/.test($("#blockPanel").textContent));
    check("再次阻断只列 LEG-R1",
      $$("#blockPanel .audit-holder .holder-id").map(e => e.textContent).join(",") === "LEG-R1");

    const tr0 = $(`#recipeTable tbody tr[data-idx="0"]`);
    click(tr0);
    await waitUntil(() => $$("#resultTbody tr.sum-row").length === 4 && $("#blockPanel").hidden,
      { label: "recovery after manual row uncheck" });
    check("手动点行取消勾选后恢复 4 套", $$("#resultTbody tr.sum-row").length === 4);

    const toggle = $("#resultTbody [data-toggle]");
    click(toggle);
    await waitUntil(() => $$(".detail-row:not([hidden]) .mini-table").length >= 1, { label: "detail expand" });
    check("复算明细可展开（因子表）", $$(".detail-row:not([hidden]) .mini-table").length >= 1);
    const copyBtn = $('.detail-row:not([hidden]) [data-copy]');
    check("明细内有复制复算 JSON 按钮", !!copyBtn);
    if (copyBtn) {
      click(copyBtn);
      await sleep(400);
      check("复制后出现成功 toast", /复制/.test($("#toast").textContent) && !$("#toast").hidden);
    }

    click($("#btnLoadLegacyNoRaw"));
    await waitUntil(() => !$("#blockPanel").hidden && $("#blockPanel").classList.contains("halt"),
      { label: "missing raw halt" });
    check("缺原文批次显示 halt 面板", /整批停算/.test($("#blockPanel").textContent) && /原始 JSON/.test($("#blockPanel").textContent));
    check("缺原文时无结果行", $$("#resultTbody tr.sum-row").length === 0);
    check("审计卡片显示原文缺失横幅", /缺少留存的原始 JSON/.test($("#auditPanel").textContent));
    check("批号切到 LEGACY-NORAW-0001", $("#batchNo").textContent === "LEGACY-NORAW-0001");

    click($("#btnLoadSample"));
    await waitUntil(() => $$("#resultTbody tr.sum-row").length === 8 && $("#blockPanel").hidden,
      { label: "sample reload recovery" });
    check("停算期间换报（载入样例）后恢复 8 套", $$("#resultTbody tr.sum-row").length === 8);
    check("新批核对干净", /未发现歧义/.test($("#auditPanel").textContent));

    $("#pasteArea").value = fs.readFileSync(legacyPath, "utf8");
    click($("#btnPasteUpload"));
    await waitUntil(() => !$("#rejectAuditPanel").hidden && /CEM-PO425/.test($("#rejectAuditPanel").textContent),
      { label: "paste rejection panel" });
    check("粘贴歧义新报被退回并渲染候选编号",
      /被退回新报的材料引用核对/.test($("#rejectAuditPanel").textContent)
      && $("#rejectAuditPanel").textContent.includes("CEM-PC325"));
    check("错误提示说明沿用原生效批", /继续使用/.test($("#alertBox").textContent));
    const activeNoAfterReject = $("#batchNo").textContent;
    check("退回后页面生效批号未变（样例重新载入批次）", /^B\d{8}-/.test(activeNoAfterReject), activeNoAfterReject);
    await sleep(500);
    check("全过程无页面脚本错误", pageErrors.length === 0, pageErrors.slice(0, 5).join(" | "));
  } catch (e) {
    fail++;
    failures.push("HARNESS EXCEPTION: " + e.stack);
    console.log("  FAIL  冒烟脚本异常：", e.message);
    console.log(e.stack);
  } finally {
    console.log(`\njsdom 冒烟（${BASE}）：通过 ${pass}，失败 ${fail}`);
    if (fail) {
      console.log("失败明细：");
      failures.forEach(f => console.log(" -", f));
      process.exit(1);
    }
    process.exit(0);
  }
})();
