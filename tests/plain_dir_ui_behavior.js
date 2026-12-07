// git の無いフォルダ (--plain) を開いたファイル画面が、実サーバーと実際の /files ページ (jsdom) で動くことの検査:
// 一覧が出る・ファイルを開ける・編集 / 移動 / 削除のボタンが出る・git が必要なボタンは出ない・失敗する API 呼び出しが無い。
// 実行: GG_BASE=http://127.0.0.1:ポート node tests/plain_dir_ui_behavior.js (jsdom が require できること)。tests/test_plain_dir.py から呼ぶ。
const {JSDOM, VirtualConsole} = require("jsdom");
const BASE = process.env.GG_BASE;
const sleep = ms => new Promise(r => setTimeout(r, ms));
const failures = [];
const check = (cond, msg) => { if (!cond) failures.push(msg); };

(async () => {
  const vc = new VirtualConsole();
  vc.on("jsdomError", e => failures.push("スクリプトのエラー: " + e.message.slice(0, 200)));
  const dom = await JSDOM.fromURL(BASE + "/files?hash=WIP", {
    runScripts: "dangerously", resources: "usable", pretendToBeVisual: true, virtualConsole: vc,
    beforeParse(w) {
      w.fetch = async (u, o = {}) => {
        const options = Object.assign({}, o);
        delete options.signal;
        const r = await fetch(new URL(u, BASE), options);
        if (!r.ok) failures.push("失敗した API 呼び出し: " + r.status + " " + (o.method || "GET") + " " + u);
        return r;
      };
      const rect = {left: 0, right: 0, top: 0, bottom: 0, width: 0, height: 0, x: 0, y: 0};
      w.Range.prototype.getClientRects = () => []; w.Range.prototype.getBoundingClientRect = () => rect; w.Element.prototype.getClientRects = () => [];
      w.document.elementFromPoint = () => null; w.Element.prototype.scrollIntoView = () => {}; w.confirm = () => true; w.scrollTo = () => {};
      w.matchMedia = () => ({matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}});
    },
  });
  const w = dom.window, d = w.document;
  await sleep(1500);
  const shown = id => { const e = d.getElementById(id); return !!e && !e.hidden && !e.disabled && w.getComputedStyle(e).display !== "none"; };
  const rows = () => [...d.querySelectorAll("#list .entry")].map(e => e.dataset.path);
  check(rows().includes("sub") && rows().includes("a.txt"), "一覧にフォルダとファイルが出る: " + rows());
  check(w.eval("CAN_COPY") === true && w.eval("isWip") === true, "編集できる状態 (CAN_COPY / isWip)");
  check(d.getElementById("navGraphBtn").disabled, "グラフへのボタンは無効");
  const row = p => [...d.querySelectorAll("#list .entry")].find(e => e.dataset.path === p);
  row("a.txt").click();
  await sleep(800);
  check(d.getElementById("content").textContent.includes("hello"), "ファイルの内容が出る");
  for (const id of ["fileEditBtn", "fileDownloadBtn", "fileMoveBtn", "fileDeleteBtn"]) check(shown(id), id + " が出る");
  for (const id of ["fileLogBtn", "fileBlameBtn", "fileDiffBtn", "fileCommitLogBtn", "fileCopyBtn"]) check(!shown(id), id + " は出ない (git が必要)");
  for (const id of ["cmpActionsWrap", "remoteActions", "undoBtn", "sideTabs"]) check(!shown(id), id + " は出ない (git が必要)");
  check(d.getElementById("repoSearchBtn") && !d.getElementById("repoSearchBtn").disabled, "ファイル検索は使える");
  w.close();
  if (failures.length) { console.error(failures.join("\n")); process.exit(1); }
})();
