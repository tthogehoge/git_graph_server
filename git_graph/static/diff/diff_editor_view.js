// 差分エディタ (変更前 | 変更後) の表示。/diff の「差分エディタ」ボタンと、/files の右ペインの差分で共用する。
// createDiffEditorView({box, text, phrases, loadScript}) は、box の中にツールバー・注意書き・変更前 / 変更後の見出し・エディタを作り、
//   load(params): /api/diff-sources (params は /diff と同じ hash / from・to / wip / path / old) から読み込んで出す。古い読み込みは捨てる。
//   close(): エディタを閉じて内容を捨てる。
// 引数: box (中身を作る要素) / text(key, values) (文言) / phrases() (検索パネルなどの文言) / loadScript() (GGText を読み込む Promise) /
//   vim ({get(), set(on)}。Vim モードの設定。省略すると、ファイル表示・編集と同じ localStorage の設定を使う)。
// エディタ本体 (GGText.createDiffEditor) は 1MB ほどあるので、ページには埋め込まず、最初に load するときに loadScript で読み込む。
// CodeMirror MergeView の差分精度。既定 scanLimit 500 だと大きな変更で粗い差分になる。
// vendor を再ビルドせず、create 後の reconfigure で上書きする (scanLimit=文字数, timeout=ms)。
const DIFF_SCAN = {scanLimit: 50000, timeout: 8000};

function createDiffEditorView(opts) {
  const box = opts.box, text = opts.text;
  const VIM_KEY = "gitGraphEditorVim";  // files.html のエディタと同じ。どの画面で切り替えても、ほかの画面に引き継ぐ
  let vimMemory = false;  // localStorage が使えなくても (pywebview など)、切り替えはできる
  try { vimMemory = localStorage.getItem(VIM_KEY) === "1"; } catch (e) { vimMemory = false; }
  const vimPref = opts.vim || {
    get: () => vimMemory,
    set: on => { vimMemory = on; try { localStorage.setItem(VIM_KEY, on ? "1" : "0"); } catch (e) { /* 保存できなくても切り替わる */ } },
  };
  if (!document.getElementById("diffEditorViewCss")) {  // 見た目は、使うページ (/diff, /files) に依らず同じ
    const style = document.createElement("style");
    style.id = "diffEditorViewCss";
    style.textContent = [
      ".de-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin: 8px 0 4px; }",
      ".de-bar button { background: #e8eefc; border: 1px solid #b8c7ee; padding: 4px 8px; border-radius: 3px; cursor: pointer; }",
      ".de-bar button:hover { background: #d6e2fb; }",
      ".de-bar button:disabled { opacity: .5; cursor: default; }",
      ".de-bar label { display: inline-flex; align-items: center; gap: 4px; cursor: pointer; }",
      ".de-count { color: #666; }",
      ".de-note { color: #666; margin: 4px 0; white-space: pre-wrap; }",
      ".de-note.err { color: #c00; }",
      ".de-labels { display: flex; margin-top: 8px; border: 1px solid #ddd; border-bottom: none; background: #f6f8fa; font-weight: bold; }",
      ".de-labels[hidden] { display: none; }",
      ".de-labels span { flex: 1 1 0; min-width: 0; padding: 3px 8px; word-break: break-all; }",
      ".de-labels span + span { border-left: 1px solid #ddd; }",
      ".de-host { border: 1px solid #ddd; }",
      ".de-host:empty { border: none; }",
      /* 左右それぞれで横スクロール可能にし、位置は createDiffEditor 側で同期する */
      ".de-host .cm-mergeViewEditor { min-width: 0; overflow-x: auto; overflow-y: hidden; }",
      ".de-host .cm-mergeView .cm-scroller { overflow-x: auto !important; }",
          ".de-imgs { display: flex; gap: 0; border: 1px solid #ddd; background: #fafafa; min-height: 80px; }",
      ".de-imgs .de-img-side { flex: 1 1 0; min-width: 0; padding: 8px; text-align: center; overflow: auto; }",
      ".de-imgs .de-img-side + .de-img-side { border-left: 1px solid #ddd; }",
      ".de-imgs .de-img-side img { max-width: 100%; height: auto; vertical-align: middle; background: linear-gradient(45deg,#eee 25%,transparent 25%),linear-gradient(-45deg,#eee 25%,transparent 25%),linear-gradient(45deg,transparent 75%,#eee 75%),linear-gradient(-45deg,transparent 75%,#eee 75%); background-size: 16px 16px; background-position: 0 0,0 8px,8px -8px,-8px 0; }",
      ".de-imgs .de-img-missing { color: #888; padding: 24px 8px; }",
      ".de-loading { display: flex; flex-direction: column; align-items: center; justify-content: center; min-height: 100px; gap: 10px; color: #555; }",
      ".de-spin { width: 32px; height: 32px; border: 3px solid #ddd; border-top-color: #06c; border-radius: 50%; animation: de-spin 1s linear infinite; }",
      "@keyframes de-spin { to { transform: rotate(360deg); } }",
].join("\n");
    document.head.appendChild(style);
  }
  box.textContent = "";
  const make = (tag, cls, label) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (label !== undefined) el.textContent = label;
    return el;
  };
  const WRAP_KEY = "gitGraphEditorWrap";  // files.html の表示・編集と同じ
  let wrapOn = true;
  try { const w = localStorage.getItem(WRAP_KEY); if (w === "0") wrapOn = false; else if (w === "1") wrapOn = true; } catch (e) { wrapOn = true; }
  const bar = make("div", "de-bar"), prev = make("button", "", text("diff_editor_prev")), next = make("button", "", text("diff_editor_next"));
  const count = make("span", "de-count"), collapseLabel = make("label"), collapse = make("input");
  const wrapLabel = make("label"), wrapBox = make("input");
  const vimLabel = make("label"), vimBox = make("input");
  prev.type = next.type = "button";
  collapse.type = wrapBox.type = vimBox.type = "checkbox";
  collapse.checked = true;
  wrapBox.checked = wrapOn;
  vimBox.checked = !!vimPref.get();
  wrapLabel.title = text("edit_wrap_tip");
  vimLabel.title = text("vim_readonly_tip");
  collapseLabel.append(collapse, document.createTextNode(text("diff_editor_collapse")));
  wrapLabel.append(wrapBox, document.createTextNode(text("edit_wrap")));
  vimLabel.append(vimBox, document.createTextNode(text("edit_vim")));
  bar.append(prev, next, count, collapseLabel, wrapLabel, vimLabel);
  const notes = make("div"), labels = make("div", "de-labels"), labelOld = make("span"), labelNew = make("span"), host = make("div", "de-host");
  labels.hidden = true;
  labels.append(labelOld, labelNew);
  box.append(bar, notes, labels, host);
  let editor = null, data = null, seq = 0, lastParams = null;
  let editMode = false, editModeOld = false, editOnChange = null, editOnSave = null;

  function setNotes(lines, isError) {
    notes.textContent = "";
    for (const line of lines) notes.appendChild(make("div", isError ? "de-note err" : "de-note", line));
  }
  function clear() {
    if (editor) editor.destroy();
    editor = null;
    host.textContent = "";
    labels.hidden = true;
    prev.disabled = next.disabled = true;
    count.textContent = "";
  }
  const sideName = side => side.label + (side.exists ? "" : " " + text("diff_editor_missing"));
  function sideImgUrl(which) {
    const p = new URLSearchParams(lastParams || {});
    p.set("side", which);
    return "/raw?" + p.toString();
  }
  function renderImageDiff(a, b) {
    labelOld.textContent = sideName(a);
    labelNew.textContent = sideName(b);
    labels.hidden = false;
    prev.disabled = next.disabled = true;
    count.textContent = "";
    const row = document.createElement("div");
    row.className = "de-imgs";
    function cell(side, which) {
      const box = document.createElement("div");
      box.className = "de-img-side";
      if (!side.exists) {
        box.innerHTML = '<div class="de-img-missing">' + text("diff_editor_missing") + "</div>";
      } else if (side.image) {
        const img = document.createElement("img");
        img.src = sideImgUrl(which);
        img.alt = data.path || "";
        box.appendChild(img);
      } else if (side.binary) {
        box.innerHTML = '<div class="de-img-missing">' + text("diff_editor_binary") + "</div>";
      } else {
        box.innerHTML = '<div class="de-img-missing">' + text("diff_editor_unavailable") + "</div>";
      }
      return box;
    }
    row.appendChild(cell(a, "old"));
    row.appendChild(cell(b, "new"));
    host.appendChild(row);
  }
  function render() {  // data (両側の内容) から、エディタを作り直す (折りたたみの切り替えでも使う)
    clear();
    const [a, b] = [data.old, data.new];
    const lines = [];
    if ((a.image || b.image) && lastParams) {
      renderImageDiff(a, b);
    } else if (a.binary || b.binary) {
      lines.push(text("diff_editor_binary"));
    } else if (!a.exists && !b.exists) {
      lines.push(text("diff_editor_unavailable"));
    } else {
      if (a.truncated || b.truncated) lines.push(text("large_file_head"));
      if (a.exists && b.exists && a.eol && b.eol && a.eol !== b.eol) {  // エディタは改行を LF として比べるので、改行コードだけの違いは出ない
        lines.push(text("diff_editor_eol", {old: a.eol.toUpperCase(), new: b.eol.toUpperCase()}));
      }
      labelOld.textContent = sideName(a);
      labelNew.textContent = sideName(b);
      labels.hidden = false;
      editor = GGText.createDiffEditor({
        parent: host, old: a.content, new: b.content, path: data.path,
        oldPath: data.old_path || data.path,
        collapse: collapse.checked, wrap: wrapBox.checked, vim: vimBox.checked, phrases: opts.phrases(),
        editable: !!editMode, editableOld: !!editModeOld, onChange: editOnChange, onSave: editOnSave,
      });
      if (editor.view && editor.view.reconfigure) editor.view.reconfigure({diffConfig: DIFF_SCAN});
      const chunks = editor.chunkCount();
      prev.disabled = next.disabled = !chunks;
      count.textContent = chunks ? text("diff_editor_chunks", {n: chunks}) : text("diff_editor_none");
    }
    setNotes(lines, false);
  }
  prev.onclick = () => { if (editor) editor.jump(-1); };
  next.onclick = () => { if (editor) editor.jump(1); };
  collapse.onchange = () => { if (data) render(); };
  wrapBox.onchange = () => {
    wrapOn = wrapBox.checked;
    try { localStorage.setItem(WRAP_KEY, wrapOn ? "1" : "0"); } catch (e) { /* 保存できなくても切り替わる */ }
    if (editor && editor.setWrap) editor.setWrap(wrapOn);
  };
  vimBox.onchange = () => { vimPref.set(vimBox.checked); if (editor) editor.setVim(vimBox.checked); };
  function carrySide(v) {  // エディタを作り直す前に、カーソル位置と、その行の画面内での位置を覚える
    if (!v || !v.state) return null;
    const s = v.state.selection.main;
    let head = s.head;
    try {  // 読み取り専用のスクロールではカーソルは動かない。画面外なら、見えている最上部へ移す
      const rect = v.scrollDOM ? v.scrollDOM.getBoundingClientRect() : null;
      const headRect = rect && v.coordsAtPos(s.head);
      if (rect && (!headRect || headRect.top < rect.top - 1 || headRect.bottom > rect.bottom + 1)) {
        const content = v.contentDOM ? v.contentDOM.getBoundingClientRect() : rect;
        const pos = v.posAtCoords({x: content.left + 2, y: rect.top + 2});
        if (pos != null) head = pos;
      }
    } catch (e) { /* 測れないときはそのまま */ }
    let margin = 0;  // カーソルの行の上端が、画面上端から何 px 下にあったか
    try {
      const scrollRect = v.scrollDOM ? v.scrollDOM.getBoundingClientRect() : null;
      const lineRect = scrollRect && v.coordsAtPos(v.state.doc.lineAt(head).from);
      if (scrollRect && lineRect) margin = Math.max(0, lineRect.top - scrollRect.top);
    } catch (e) { /* 測れなければ画面上端に出す */ }
    return {anchor: head, head: head, margin: margin};
  }
  function restoreSide(v, c) {  // 作り直したエディタに、カーソルとスクロール位置を戻す
    if (!v || !v.state || !c) return;
    const len = v.state.doc.length;
    // scrollIntoView (CM の測定後に効く) で位置を出す。生の scrollTop 設定は、直後の再描画でずれるため
    v.dispatch({selection: {anchor: Math.min(c.anchor, len), head: Math.min(c.head, len)},
                effects: v.constructor.scrollIntoView(Math.min(c.head, len), {y: "start", yMargin: c.margin || 0})});
  }
  return {
    load: params => {
      const mine = ++seq;
      data = null;
      editMode = false; editModeOld = false; editOnChange = null; editOnSave = null;
      clear();
      setNotes([], false);
      notes.innerHTML = '<div class="de-loading"><div class="de-spin" aria-hidden="true"></div><div>' + text("loading") + "</div></div>";
      lastParams = params instanceof URLSearchParams ? params : new URLSearchParams(params);
      const url = "/api/diff-sources?" + lastParams;
      const fetched = fetch(url).then(r => r.ok ? r.json() : r.text().then(m => { throw new Error(m || r.status); }));
      return Promise.all([fetched, opts.loadScript()]).then(([r]) => {
        if (mine !== seq) return;  // 読み込んでいる間に、閉じられたか、別のファイルを読み込み直した
        data = r;
        render();
      }).catch(e => { if (mine === seq) setNotes([e.message], true); });
    },
    // 変更後側を編集可能にする (差分表示からの編集)。data が無いと何もしない。
    // handlers.both: true なら変更前側も編集可能 (WIP の 2 ファイル比較)。
    setEditable: (on, handlers) => {
      handlers = handlers || {};
      const carry = editor ? {a: carrySide(editor.view.a), b: carrySide(editor.view.b)} : null;  // 編集の切替でエディタを作り直すので、位置を覚える
      editMode = !!on;
      editModeOld = !!(on && handlers.both);
      editOnChange = on ? (handlers.onChange || null) : null;
      editOnSave = on ? (handlers.onSave || null) : null;
      if (data) {
        render();
        if (carry && editor) { restoreSide(editor.view.a, carry.a); restoreSide(editor.view.b, carry.b); }
      }
      if (on && editor) editor.focus();
    },
    getText: () => (editor && editor.getText ? editor.getText() : null),
    getTextOld: () => (editor && editor.getTextOld ? editor.getTextOld() : null),
    isEditable: () => editMode,
    close: () => { seq++; data = null; editMode = false; editModeOld = false; editOnChange = null; editOnSave = null; clear(); setNotes([], false); },
  };
}
