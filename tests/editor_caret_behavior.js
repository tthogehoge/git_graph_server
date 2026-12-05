// エディタの位置の引き継ぎの検査。実際の vendor/text_editor.js (CodeMirror) を jsdom で動かす。
// (1) 差分エディタで「編集」を押す (diff_editor_view.js の setEditable): エディタを作り直すので、カーソルとスクロールを引き継ぐこと。
//     スクロールだけしてカーソルが画面外のときは、見えている最上部へ移すこと。
// (2) 内容表示 (読み取り専用) → 「編集」、および「編集」→ 内容表示 (キャンセル・保存後の復帰)
//     (files/js/06_edit.js の captureViewerCarry / captureEditCarry / carryEditPos と同じ処理): カーソルを引き継ぐこと。
// 実行: node tests/editor_caret_behavior.js (jsdom が require できること)。tests/test_editor_caret.py から呼ぶ。失敗は終了コード 1 と標準エラーへ。
const fs = require("fs"), path = require("path");
const {JSDOM} = require("jsdom");
const root = path.join(__dirname, "..", "git_graph", "static");
const textBundle = fs.readFileSync(root + "/vendor/text_editor.js", "utf8");
const failures = [];
const check = (cond, msg) => { if (!cond) failures.push(msg); };
const sleep = ms => new Promise(r => setTimeout(r, ms));
async function until(cond, what) {
  for (let i = 0; i < 300; i++) { if (cond()) return true; await sleep(10); }
  failures.push("待ちきれませんでした: " + what);
  return false;
}
const LINES = 400;
const DOC = Array.from({length: LINES}, (_, i) => "line " + (i + 1)).join("\n") + "\n";
const POS = DOC.indexOf("line 300");

function newWindow(html) {
  const dom = new JSDOM(html, {url: "http://x/", runScripts: "outside-only", pretendToBeVisual: true});
  const w = dom.window;
  const rect = {left: 0, right: 0, top: 0, bottom: 0, width: 800, height: 600, x: 0, y: 0};
  w.Range.prototype.getClientRects = () => [];
  w.Range.prototype.getBoundingClientRect = () => rect;
  w.Element.prototype.getClientRects = () => [];
  w.Element.prototype.getBoundingClientRect = () => rect;
  w.document.elementFromPoint = () => null;
  return w;
}
(async () => {
  // ---- (1) 差分エディタ: setEditable(true) でカーソル保持 ----
  {
    const w = newWindow('<!doctype html><div id="box"></div>');
    w.eval(textBundle);
    w.__origGG = w.GGText;
    w.eval("window.__origGG = GGText; GGText = Object.create(window.__origGG); Object.defineProperty(GGText, \"createDiffEditor\", {value: function (...a) { const ed = window.__origGG.createDiffEditor(...a); window.__ed = ed; return ed; }, writable: true, configurable: true});");
    w.eval(fs.readFileSync(root + "/diff/diff_editor_view.js", "utf8"));
    const view = w.createDiffEditorView({box: w.document.getElementById("box"), text: k => k, loadScript: () => Promise.resolve(), phrases: () => ({})});
    w.fetch = () => Promise.resolve({ok: true, json: () => Promise.resolve({
      path: "a.txt",
      old: {content: DOC, exists: true, label: "OLD", eol: "lf"},
      new: {content: DOC, exists: true, label: "NEW", eol: "lf"},
    })});
    view.load(new URLSearchParams("p=1"));
    w.addEventListener("error", e => console.error("window error:", e.message));
    check(await until(() => w.__ed, "差分エディタの初期表示"), "diff load (box: " + w.document.getElementById("box").textContent.slice(0, 120) + ")");
    const ed0 = w.__ed;
    if (!ed0) { failures.push("diff load 後もエディタ無し (box: " + w.document.getElementById("box").textContent.slice(0, 200) + ")"); }
    check(ed0 && !!(ed0.view && ed0.view.a && ed0.view.b), "MergeView の両側 (実際: " + !!ed0 + ")");
    if (ed0) {
    ed0.view.b.dispatch({selection: {anchor: POS, head: POS}});
    const before = ed0.view.b.state.selection.main.anchor;
    view.setEditable(true, {});
    const ed1 = w.__ed;
    check(ed1 && ed1 !== ed0, "setEditable でエディタが作り直される");
    if (ed1) check(ed1.view.b.state.selection.main.anchor === before,
      "setEditable(true) 後にカーソルが保持される (before=" + before + ", after=" + ed1.view.b.state.selection.main.anchor + ")");
    // 編集をやめる方向も
    ed1.view.b.dispatch({selection: {anchor: POS + 3, head: POS + 3}});
    view.setEditable(false, {});
    const ed2 = w.__ed;
    check(ed2 && ed2 !== ed1, "setEditable(false) でも作り直される");
    if (ed2) check(ed2.view.b.state.selection.main.anchor === POS + 3,
      "setEditable(false) 後もカーソルが保持される (実際: " + ed2.view.b.state.selection.main.anchor + ")");

    // ---- スクロールのみでカーソル未設定 (画面外) のときは、見えている最上部へ ----
    const ed3 = ed2;
    ed3.view.b.dispatch({selection: {anchor: 0, head: 0}});
    ed3.view.b.coordsAtPos = () => null;  // カーソルは画面外 (測定できない = 見えていない扱い)
    ed3.view.b.posAtCoords = () => POS;  // 見えている最上部は line 300
    ed3.view.b.scrollDOM.getBoundingClientRect = () => ({top: 0, bottom: 600, left: 0, right: 800, width: 800, height: 600});
    view.setEditable(true, {});
    const ed4 = w.__ed;
    check(ed4 && ed4.view.b.state.selection.main.anchor === POS,
      "画面外カーソルは見えている位置へ移る (実際: " + (ed4 && ed4.view.b.state.selection.main.anchor) + ", 期待: " + POS + ")");

    // ---- カーソルが画面内にあるときは、そのまま保持 ----
    const P2 = DOC.indexOf("line 100");
    ed4.view.b.dispatch({selection: {anchor: P2, head: P2}});
    ed4.view.b.coordsAtPos = () => ({top: 100, bottom: 120, left: 0, right: 10});  // 画面内
    ed4.view.b.scrollDOM.getBoundingClientRect = () => ({top: 0, bottom: 600, left: 0, right: 800, width: 800, height: 600});
    view.setEditable(true, {});
    const ed5 = w.__ed;
    check(ed5 && ed5.view.b.state.selection.main.anchor === P2,
      "画面内カーソルはそのまま (実際: " + (ed5 && ed5.view.b.state.selection.main.anchor) + ", 期待: " + P2 + ")");
    }
  }

  // ---- (2) 内容表示 (readonly) -> 編集 (06_edit.js の captureViewerCarry / carryEditPos と同じ処理) ----
  {
    const capture = (viewer) => {  // 06_edit.js の captureViewerCarry と同じ (visibleHeadPos 込み)
      const view = viewer.view;
      const sel = view.state.selection.main;
      let seen = null;
      try {
        const rect = view.scrollDOM.getBoundingClientRect();
        const headRect = view.coordsAtPos(sel.head);
        if (headRect && headRect.top >= rect.top - 1 && headRect.bottom <= rect.bottom + 1) seen = null;
        else {
          const content = view.contentDOM.getBoundingClientRect();
          seen = view.posAtCoords({x: content.left + 2, y: rect.top + 2});
        }
      } catch (e) { seen = null; }
      const head = seen == null ? sel.head : seen;
      let margin = 0;  // カーソルの行の上端が、画面上端から何 px 下にあったか
      try {
        const scrollRect = view.scrollDOM.getBoundingClientRect();
        const lineRect = scrollRect && view.coordsAtPos(view.state.doc.lineAt(head).from);
        if (scrollRect && lineRect) margin = Math.max(0, lineRect.top - scrollRect.top);
      } catch (e) { margin = 0; }
      return {anchor: seen == null ? sel.anchor : head, head: head, margin: margin};
    };
    const carryOver = (editor, carry) => {  // 06_edit.js の carryEditPos と同じ
      const v = editor.view, len = v.state.doc.length;
      if (carry.anchor > len || carry.head > len) { failures.push("carry が長さ超過"); return; }
      v.dispatch({selection: {anchor: carry.anchor, head: carry.head},
                  effects: v.constructor.scrollIntoView(carry.head, {y: "start", yMargin: carry.margin || 0})});
    };
    const build = () => w.GGText.createTextEditor({parent: w.document.getElementById("host"), text: DOC, path: "a.txt", ...opts});
    const w = newWindow('<!doctype html><div id="main"><div id="host"></div></div>');
    w.eval(textBundle);
    const opts = {wrap: true, vim: false, phrases: {}};
    {  // カーソルが画面内 (jsdom では測定できないので posAtCoords は null = 移動できない扱い)
      const viewer = build();
      viewer.view.dispatch({selection: {anchor: POS, head: POS}});
      viewer.view.posAtCoords = () => null;
      const carry = capture(viewer);
      viewer.destroy();
      const editor = build();
      carryOver(editor, carry);
      check(editor.view.state.selection.main.anchor === POS,
        "内容->編集でカーソルが保持される (実際: " + editor.view.state.selection.main.anchor + ", 期待: " + POS + ")");
    }
    {  // スクロールのみでカーソル未設定: 見えている最上部へ移る
      const viewer = build();
      viewer.view.dispatch({selection: {anchor: 0, head: 0}});
      viewer.view.coordsAtPos = () => null;  // 画面外 (未描画)
      viewer.view.posAtCoords = () => POS;   // 見えている最上部は line 300
      viewer.view.scrollDOM.getBoundingClientRect = () => ({top: 0, bottom: 600, left: 0, right: 800, width: 800, height: 600});
      const carry = capture(viewer);
      viewer.destroy();
      const editor = build();
      carryOver(editor, carry);
      check(editor.view.state.selection.main.anchor === POS,
        "スクロールのみのときは見えている位置へカーソルを移す (実際: " + editor.view.state.selection.main.anchor + ", 期待: " + POS + ")");
    }
    {  // 編集 -> 内容表示 (キャンセル・保存後の復帰)。captureEditCarry は、どのファイルの位置かも覚える
      const viewer = build();
      viewer.view.dispatch({selection: {anchor: POS + 5, head: POS + 5}});
      viewer.view.coordsAtPos = () => ({top: 100, bottom: 120, left: 0, right: 10});  // カーソルは画面内 (jsdom では測れないので明示する)
      viewer.view.scrollDOM.getBoundingClientRect = () => ({top: 0, bottom: 600, left: 0, right: 800, width: 800, height: 600});
      const carry = capture(viewer);
      carry.path = "a.txt";
      viewer.destroy();
      const editor = build();
      carryOver(editor, carry);
      check(editor.view.state.selection.main.anchor === POS + 5,
        "編集->内容表示でもカーソルが保持される (実際: " + editor.view.state.selection.main.anchor + ", 期待: " + (POS + 5) + ")");
    }
  }

  if (failures.length) { console.error("FAIL\n" + failures.join("\n")); process.exit(1); }
  console.log("ALL PASS");
  process.exit(0);
})().catch(e => { console.error(e); process.exit(1); });
