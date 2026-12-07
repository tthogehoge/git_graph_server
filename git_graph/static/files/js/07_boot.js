/* ---- files/07_boot.js ---- */
// ---- ログの行をドラッグ&ドロップして A / B にセットする (ドラッグ元が A、ドロップ先が B)。ドラッグの動きはグラフ画面と共通 (commit_log.js)。落としたら、メニューバーの AB操作メニューを開く ----
const commitDrag = CommitLog.createDrag({
  hitAt: (x, y) => {
    const at = document.elementFromPoint(x, y), tr = at && at.closest("#content tr.clickable");
    return tr && tr.dataset.h ? {el: tr, hash: tr.dataset.h} : null;
  },
  tip: (from, hit) => "A: " + from.slice(0, 7) + (hit ? "  →  B: " + hit.hash.slice(0, 7) : ""),
  onDrop: (from, hit) => { if (window.mbSetAB) window.mbSetAB(from, hit.hash); },
});
content.addEventListener("pointerdown", ev => {  // ログの行からドラッグを始める (リンク・入力欄・コピー記号の上は除く)
  const tr = ev.target.closest("tr.clickable");
  if (!tr || ev.target.closest("a, input, select, textarea, .copy")) return;
  commitDrag.start(tr, tr.dataset.h, ev);
});
// ---- ログの行のキーボード操作 (右ペイン): ↑ / ↓ で選択し、その時点で表示コミットを切り替える (左ペインのファイル一覧・変更ファイルも合わせる)。Enter で行のクリックと同じ遷移。Space は特に扱わない ----
// ボタンやリンクにフォーカスがあるときの Enter は、そのボタンなどの操作を優先する (↑ / ↓ だけ、右ペインへフォーカスを移して受ける)
let logSwitchTimer = null;
document.addEventListener("keydown", ev => {
  if (ev.defaultPrevented || ev.altKey || ev.ctrlKey || ev.metaKey || ev.shiftKey) return;
  if (ev.key !== "ArrowUp" && ev.key !== "ArrowDown" && ev.key !== "Enter") return;
  const main = document.getElementById("main");
  if (!main || !ev.target.closest || !ev.target.closest("#main")) return;
  if (ev.target.closest("input, textarea, select, [contenteditable], .cm-editor")) return;  // 入力欄とエディタの中は、それぞれの操作
  if (document.querySelector('[id$="Modal"]:not([hidden]), #dlgBg')) return;
  const rows = [...content.querySelectorAll("tr.clickable[data-h]")];
  if (!rows.length) return;
  const onButton = !!ev.target.closest("button, a[href], summary");
  const h = (LogSel.load() || {}).actionHash;
  let idx = h ? rows.findIndex(r => r.dataset.h === h) : -1;
  if (ev.key === "Enter") {
    if (onButton || idx < 0) return;
    ev.preventDefault();
    rows[idx].click();  // 行のクリックと同じ: 対象にして、そのコミットの表示へ移る
    return;
  }
  ev.preventDefault();
  if (onButton) main.focus({preventScroll: true});
  if (idx < 0) idx = ev.key === "ArrowDown" ? -1 : rows.length;  // 未選択のときは、↓ で先頭、↑ で末尾から
  const next = ev.key === "ArrowUp" ? idx - 1 : idx + 1;
  if (next < 0 || next >= rows.length) return;
  const nh = rows[next].dataset.h;
  if (window.mbSetTarget) window.mbSetTarget(nh);
  rows[next].scrollIntoView({block: "nearest"});
  // カーソルで選んだ時点で表示コミットを切り替える (連続キーは最後の行だけ)
  if (logSwitchTimer) clearTimeout(logSwitchTimer);
  logSwitchTimer = setTimeout(() => {
    logSwitchTimer = null;
    if (typeof switchViewCommit === "function") switchViewCommit(nh, {keepLog: true});
  }, 80);
});
let twoFileDiffPair = null;  // {a, b}: 2 ファイル比較中 (右クリック差分)。null なら通常の 1 ファイル差分

function applyTwoFileDiffActions(pathA, pathB) {
  // 2 ファイル比較のツールバー。作業ツリーなら右側 (pathB) を編集できる
  twoFileDiffPair = {a: pathA, b: pathB};
  fileDiffBtn.hidden = true;
  fileContentBtn.hidden = false;  // 右側のファイル内容へ
  const canEdit = isWip && CAN_EDIT;
  fileEditBtn.hidden = !canEdit;
  fileEditBtn.disabled = !canEdit;
  fileExtEditBtn.hidden = !(DESKTOP && isWip);
  fileExtEditBtn.disabled = !(DESKTOP && isWip);
  fileLogBtn.hidden = true;
  fileCommitLogBtn.hidden = true;
  fileBlameBtn.hidden = true;
  fileGraphLogBtn.hidden = true;
  fileDownloadBtn.hidden = true;
  fileCopyBtn.disabled = true;
  if (fileDeleteBtn) { fileDeleteBtn.hidden = true; fileDeleteBtn.disabled = true; }
  if (fileMoveBtn) { fileMoveBtn.hidden = true; fileMoveBtn.disabled = true; }
  if (fileExtDiffBtn) fileExtDiffBtn.hidden = true;
  if (fileMergeBtn) fileMergeBtn.hidden = true;
  if (typeof updateUploadBtn === "function") updateUploadBtn();
}

function openTwoFileDiff(pathA, pathB, opts) {
  // 同じコミット (または WIP) 上の 2 ファイルを差分エディタで並べて表示する
  // opts.push: URL を履歴に積む (右クリックから開いたとき)。restore では false
  if (!leaveEdit()) return;
  closeEditor();
  showFilePane();
  currentFile = pathB;  // 後側を「開いているファイル」扱い (URL 用 / 編集対象)
  currentView = "diff";
  fileData = null;  // 編集時に /api/file で取り直す
  if (typeof fileDataOld !== "undefined") fileDataOld = null;
  dirLogOn = commitLogOn = false;
  dirActions.hidden = true;
  fileActions.hidden = false;
  applyTwoFileDiffActions(pathA, pathB);
  const label = pathA + " → " + pathB;
  setDocumentTitle(t("file_diff_title", {path: label}));
  title.textContent = t("file_diff_title", {path: label});
  const params = isWip
    ? {path: pathA, path2: pathB, wip: "unstaged"}  // path2 指定時は両側とも作業ツリー
    : {path: pathA, path2: pathB, hash: hash};
  const p = new URLSearchParams(location.search);
  p.set("hash", hash);
  p.set("file", pathB);
  p.set("view", "diff");
  p.set("path2", pathA);  // 左=path2, 右=file として復元
  p.delete("dfrom"); p.delete("dto"); p.delete("dwip"); p.delete("dold");
  const st = {path: current, file: pathB, view: "diff", path2: pathA};
  const url = "?" + p.toString();
  if (opts && opts.push) history.pushState(st, "", url);
  else history.replaceState(st, "", url);
  content.className = "";
  if (typeof loadingHtml === "function") content.innerHTML = loadingHtml();
  else content.textContent = t("loading");
  const box = document.createElement("div");
  content.appendChild(box);
  if (typeof createDiffEditorView !== "function") {
    content.className = "hint";
    content.textContent = t("error") + "diff editor";
    return;
  }
  diffView = createDiffEditorView({box: box, text: t, phrases: editorPhrases, loadScript: loadEditorScript, vim: {get: () => vimOn, set: setVimPref}});
  const spin = content.querySelector(".loading");
  Promise.resolve(diffView.load(params)).finally(() => { if (spin && spin.parentNode) spin.remove(); });
}

function loadFileDiff(path) {  // 右ペインに、このファイルの差分を差分エディタ (変更前 | 変更後) で出す
  twoFileDiffPair = null;
  closeEditor();  // 表示のエディタ
  fileDiffBtn.hidden = true;  // 差分表示中は内容ボタンだけ (差分ボタンは出さない)
  fileContentBtn.hidden = false;
  fileLogBtn.hidden = !logHash();  // 差分からも、このファイルのログへ移れる (作業ツリーに HEAD が無いときは、ログが無い)
  fileCommitLogBtn.hidden = !logHash();
  fileLogBtn.disabled = !logHash();
  fileBlameBtn.hidden = false;  // 差分表示中もこのファイルの blame へ移れる
  fileBlameBtn.disabled = (fileData && fileData.binary) || (isWip && !wipHead);
  fileGraphLogBtn.hidden = true;
  setDocumentTitle(t("file_diff_title", {path: path}));
  title.textContent = t("file_diff_title", {path: path});
  // 変更の一覧 (commitChanges) の読み込み前に URL から開かれても出せるよう、コミットは hash と path だけでも (変更前の名前は分からないが) 開く
  const params = diffParams(path) || (isWip ? null : {hash: hash, path: path});
  if (!params) { content.className = "hint"; content.textContent = t("no_diff"); return; }
  content.className = "";
  content.innerHTML = loadingHtml();
  const box = document.createElement("div");
  content.appendChild(box);
  diffView = createDiffEditorView({box: box, text: t, phrases: editorPhrases, loadScript: loadEditorScript, vim: {get: () => vimOn, set: setVimPref}});
  // エディタ側の読み込み表示に任せる (box が中身を描く)。外側のぐるぐるは load 開始で消す
  const spin = content.querySelector(".loading");
  Promise.resolve(diffView.load(params)).finally(() => { if (spin && spin.parentNode) spin.remove(); });
}
function loadFileLog(path) {
  closeEditor();  // 表示のエディタ
  const hash = logHash();
  if (!hash) return;
  fileDiffBtn.hidden = true;
  fileContentBtn.hidden = false;
  fileCommitLogBtn.hidden = !logHash();
  fileLogBtn.hidden = true;
  fileBlameBtn.hidden = true;
  fileGraphLogBtn.hidden = false;
  setDocumentTitle(t("file_history_title", {path: path}));
  title.textContent = t("file_history_title", {path: path});
  showLogList(path, () => currentFile === path && currentView === "log");
}
function loadFileCommitLog() {  // 右ペインに、通常のコミットログ (パスで絞らない。この時点までの全コミット) を出す
  closeEditor();  // 表示のエディタ
  const rev = logHash(), path = currentFile;
  if (!rev) return;
  fileDiffBtn.hidden = true;
  fileContentBtn.hidden = false;
  fileCommitLogBtn.hidden = true;  // 表示中のログのボタンは出さない (ほかの表示と同じ)
  fileLogBtn.hidden = false;
  fileLogBtn.disabled = false;
  fileBlameBtn.hidden = false;
  fileBlameBtn.disabled = (fileData && fileData.binary) || (isWip && !wipHead);
  fileGraphLogBtn.hidden = true;
  setDocumentTitle(t("commit_log_title", {rev: rev.slice(0, 7)}));
  title.textContent = t("commit_log_title", {rev: rev.slice(0, 7)});
  showLogList("", () => currentFile === path && currentView === "clog");
}
let logCtx = null, logPager = null, logFresh = false;  // logCtx: 表示中のログ (検索し直すときに使う)、logPager: 続きの読み込み、logFresh: 検索し直し (戻るでの復元ではない)
function showLogList(path, alive, search) {  // 右ペインに git log を出す (path: 空ならパスで絞らない通常のコミットログ)。alive: 別の表示に移っていたら false (古い応答を捨てる)
  // 続きの読み込み (無限スクロール) と検索は、グラフ画面のログと共通 (commit_log.js)
  const rev = logHash();
  if (!rev) return;
  if (logPager) logPager.stop();
  search = CommitLog.normSearch(search);
  logCtx = {path: path, alive: alive};
  content.className = "";
  content.innerHTML = '<div class="log-head"><span class="meta" id="logCount">' + loadingInlineHtml() + '</span>' +
    '<button class="sbtn iconbtn log-search-btn' + (search ? " on" : "") + '" title="' + esc(t("search_open")) + '">🔍</button></div>' +
    CommitLog.searchHtml(search) + CommitLog.tableHtml("") + '<div id="logSentinel" class="hint"></div>';
  document.getElementById("main").scrollTop = 0;
  const rows = content.querySelector("table.log tbody"), count = content.querySelector("#logCount"), sentinel = content.querySelector("#logSentinel");
  const searchP = CommitLog.searchParams(search);
  if (search) content.querySelector("#logSearch input").focus({preventScroll: true});
  // 戻るで戻ったときは、前に見ていた位置 (history.state.logScroll) まで行を足しながら戻す。検索し直したときは先頭から
  let restoreTop = logFresh ? 0 : (history.state && history.state.logScroll) || 0;
  logFresh = false;
  // マージグラフを付けるのは、パスで絞らない通常のコミットログだけ (グラフ画面と同じ。パスで絞ると親が途中で抜けるので描けない。検索結果も途中のコミットが抜ける)
  const graphRow = !path && !search
    ? logGraph({host: content, rows: () => rows, target: () => (LogSel.load() || {}).actionHash || ""}) : null;
  logGraphCur = graphRow;
  const pg = logPager = CommitLog.createPager({
    root: document.getElementById("main"), sentinel: sentinel,
    alive: () => logPager === pg && alive(),
    load: skip => Promise.all([api("/api/log", Object.assign({rev: rev, path: path, skip: skip, limit: CommitLog.CHUNK}, searchP, graphRow ? {graph: 1} : {})), refsReady]).then(([r]) => r),
    onPage: r => {
      rows.insertAdjacentHTML("beforeend", r.commits.map(c => fileLogRow(c, graphRow ? graphRow(c) : "")).join(""));
      if (graphRow) graphRow.sync();  // 行が増えた: 長い線の描き直しと、操作の対象の線
      count.textContent = CommitLog.countText(search, pg.done, pg.skip, pg.total);
      sentinel.textContent = pg.done ? (pg.skip === 0 ? t("none") : "") : t("loading");
      if (restoreTop > 0) {  // 戻り先の位置へ (まだ行が足りなければ、次のページでもう一度戻す)
        const m = document.getElementById("main");
        m.scrollTop = Math.max(0, Math.min(restoreTop, m.scrollHeight - m.clientHeight));
        if (m.scrollTop >= restoreTop - 1 || pg.done) restoreTop = 0;
      }
    },
    onError: e => { sentinel.textContent = t("error") + e.message; },
  });
  pg.watch();
}
CommitLog.bindSearch(content, {
  apply: search => {
    if (!logCtx) return;
    logFresh = true;  // 検索し直しは、戻るでの復元ではない (先頭から)
    showLogList(logCtx.path, logCtx.alive, search);
  },
  toggled: () => { if (logGraphCur) logGraphCur.sync(); },  // 検索欄を開閉すると行が下へずれるので、選択中の線 (ログ全体にかぶせた svg) を描き直す
});
// ログをスクロールしたら、その位置を履歴に残す (コミットを選んで別の表示へ移ったあと、戻るで戻ったときに showLogList が復元する)
let logScrollQueued = false;
document.getElementById("main").addEventListener("scroll", () => {
  const onLog = currentFile ? (currentView === "log" || currentView === "clog") : (dirLogOn || commitLogOn);
  if (logScrollQueued || !logPager || !onLog) return;
  logScrollQueued = true;
  requestAnimationFrame(() => {
    logScrollQueued = false;
    if (!logPager) return;
    history.replaceState(Object.assign({}, history.state, {logScroll: document.getElementById("main").scrollTop}), "");
  });
});
fileCommitLogBtn.onclick = () => { if (currentFile) openView("clog"); };  // 通常のコミットログは右ペインに出す (履歴に積むので、戻るで元の表示へ戻れる)
dirCommitLogBtn.onclick = openCommitLogView;
fileLogBtn.onclick = () => { if (currentFile) openView("log"); };
fileBlameBtn.onclick = () => openView("blame");
fileContentBtn.onclick = () => { if (currentFile) openView(""); };  // 履歴に積むので戻るで差分などへ戻れる
fileGraphLogBtn.onclick = () => {
  const rev = logHash();
  if (rev && currentFile) location.href = "/?file_log_hash=" + encodeURIComponent(rev) + "&file_log_path=" + encodeURIComponent(currentFile);
};
let otherListSeq = 0;  // その他メニューの一覧 (コマンド実行など) の表示代。起動時のディレクトリ描画が上書きしないように使う
function restoreFromUrl(first) {  // URL の path / file / view の状態を画面に反映する
  const otherSeq = otherListSeq;  // ツリーの読み込みのあいだにその他の一覧が出たら、起動時のディレクトリ描画は捨てる
  const p = new URLSearchParams(location.search), dir = p.get("path") || "", file = p.get("file") || "";
  const view = file ? (p.get("view") || (p.get("edit") === "1" ? "edit" : "")) : "";
  if (!first && editing && (file !== currentFile || view !== "edit")) {  // 編集中に戻る/進む: 破棄しないなら編集画面にとどまる
    if (!leaveEdit()) {
      // 戻ろうとした先が同じファイルの別の表示なら、保存/キャンセルでそこへ戻れるようにする
      history.pushState({path: current, file: currentFile, view: "edit", viaPush: file === currentFile},
                        "", pageUrl(current, currentFile, "edit"));
      return;
    }
  }
  if (first) sideReveal(file ? parentDir(file) : dir);  // 開いたとき: 左のツリーは、開いているファイル / フォルダの所まで展開する
  const tree = first || dir !== current ? loadTree(dir, false) : Promise.resolve();
  // WIP ではツリーの読み込みで HEAD が分かってから開く (ログ / blame ボタンの表示に使う)
  return tree.then(() => {
    if (!file) {
      if (otherListSeq !== otherSeq) return;  // 読み込み中にその他の一覧 (コマンド実行など) が出た。そちらを優先する
      if (currentFile) clearFile();
      const v = p.get("view");  // ファイルを開かない view=log は、ディレクトリのログ。view=clog は、通常のコミットログ
      if (v === "log") showDirLog(); else if (v === "clog") showDirLog(true); else showDir();
      return;
    }
    const from = p.get("dfrom"), to = p.get("dto"), dwip = p.get("dwip");
    const path2 = p.get("path2") || "";
    // path2 あり: 2 ファイル比較 (左 path2 / 右 file)
    if (view === "diff" && path2) {
      openTwoFileDiff(path2, file, {push: false});
      return;
    }
    diffSel = view === "diff" && from && to
      ? {path: file, from: from, to: to, wip: to === "WIP" ? "compare" : "", old: p.get("dold") || ""}
      : view === "diff" && (dwip || p.get("dold"))
        ? {path: file, wip: dwip || "", old: p.get("dold") || ""} : null;
    const reload = first || file !== currentFile || !view || currentView === "edit" || !fileData;
    return (reload ? loadFile(file, false) : Promise.resolve()).then(() => { if (view) renderView(view); });
  }).then(() => {
    if (p.get("wip_commit") === "1") showWipCommitPane(); else showFilePane();
    const f = afterRestore; afterRestore = null;
    return Promise.resolve(f ? f() : null).then(() => {
      if (!first && p.get("wip_commit") === "1") return refreshWipCommitPanel();
    });
  });
}
let repoSearchRestoreSeq = 0;
window.onpopstate = ev => {
  const restoreSeq = ++repoSearchRestoreSeq;
  ++otherListSeq;
  const search = ev.state && ev.state.repoSearch;
  if (!search) {
    if (ev.state && ev.state.consoleRun) { window.showOtherConsole(); return; }  // 戻る / 進むでコマンド実行画面へ
    return restoreFromUrl(false);
  }
  const show = () => {
    if (restoreSeq === repoSearchRestoreSeq && history.state && history.state.repoSearch) showRepoSearch(search);
  };
  if (search.pathDefault !== current) loadTree(search.pathDefault || "", false).then(show);
  else show();
};
// 更新ボタン (作業ツリーの表示だけ): 一覧と開いているファイル / 表示を、いまの作業ツリーから読み直す。
// コミットの内容は変わらないので、コミット表示では出さない。編集中の変更は、捨ててよいか確認してから読み直す
const reloadBtn = document.getElementById("reloadBtn");
reloadBtn.disabled = !isWip || !hash;  // 作業ツリーのときだけ使える (それ以外は無効)
reloadBtn.onclick = () => {
  if (reloadBtn.disabled) return;
  const viewerScroll = textEditor && !editing ? {path: currentFile, top: textEditor.getScrollTop()} : null;  // leaveEdit() が閉じる前に控える
  if (!leaveEdit()) return;
  keepViewerScroll = viewerScroll;
  const treeEl = document.getElementById("tree"), mainEl = document.getElementById("main");
  const keep = {tree: treeEl.scrollTop, main: mainEl.scrollTop};
  reloadBtn.disabled = true;
  stageOverrides.clear();
  stageDirty = false;
  entryInfo = {};
  Promise.resolve(restoreFromUrl(true))
    .then(() => refreshRefLabels())  // HEAD が動いていたら左上のブランチ / タグ名も取り直す
    .then(refreshWipCommitPanel).finally(() => {
    treeEl.scrollTop = keep.tree; mainEl.scrollTop = keep.main;
    reloadBtn.disabled = false;
  });
};
updateDiffBtn();  // 差分アイコンは、ファイルを開く前から押せる
sideTabs.hidden = !hash;
sideChangesBtn.textContent = t("side_changes");
if (hash) changesEl.innerHTML = loadingHtml();
if (hash) applySideMode();
if (!hash) showError(new Error(t("commit_required"))); else {
  loadCommitChanges();
  // 起動時に state が置き換えられる前に控える (戻るでコマンド実行画面に戻ったときの復元用)
  const bootConsoleRun = !!(history.state && history.state.consoleRun);
  Promise.resolve(restoreFromUrl(true)).then(() => {
    if (new URLSearchParams(location.search).get("repo_search") === "1") window.showRepoSearch(null, true);
    if (bootConsoleRun) {
      window.showOtherConsole({noHistory: true});
      history.replaceState(Object.assign({}, history.state, {consoleRun: true}), "", location.href);
    }
  });
}

// ---- その他メニューの一覧 (ブランチ / タグ / stash / reflog など) を右ペインに表示。グラフ画面の showRefList 等と同じ API・同じ行 (CommitLog) を使う ----

function beginOtherListView() {
  // その他メニューの一覧表示の共通前処理。ディレクトリの tree-log が本文を上書きしないよう止める
  closeEditor();
  if (typeof leaveEdit === "function" && !leaveEdit()) return false;
  if (logPager) logPager.stop();
  if (typeof treeLogAbort !== "undefined" && treeLogAbort) {
    try { treeLogAbort.abort(); } catch (e) { /* ignore */ }
    treeLogAbort = null;
  }
  if (typeof dirLogSeq !== "undefined") dirLogSeq++;  // 進行中の showDir / tree-log を無効化
  if (currentFile) clearFile();
  dirLogOn = commitLogOn = false;
  dirActions.hidden = true;
  fileActions.hidden = true;
  if (typeof showFilePane === "function") showFilePane();
  return true;
}

function showOtherList(kind, titleKey, helpKey, apiPath, params, opts) {
  opts = opts || {};
  if (!beginOtherListView()) return;
  const seq = ++otherListSeq;
  const alive = () => otherListSeq === seq && !currentFile;  // ファイルを開いたら捨てる (簡易)
  title.textContent = t(titleKey);
  setDocumentTitle(t(titleKey));
  content.className = "";
  const top = helpKey ? '<div class="meta">' + esc(t(helpKey)) + "</div>" : "";
  content.innerHTML = top + '<div class="log-head"><span class="meta" id="logCount">' + loadingInlineHtml() + '</span></div>' +
    CommitLog.tableHtml("") + '<div id="logSentinel" class="hint"></div>';
  document.getElementById("main").scrollTop = 0;
  const rows = content.querySelector("table.log tbody"), count = content.querySelector("#logCount"), sentinel = content.querySelector("#logSentinel");
  const p0 = Object.assign({}, params || {});
  const pg = logPager = CommitLog.createPager({
    root: document.getElementById("main"), sentinel: sentinel,
    alive: () => logPager === pg && alive(),
    load: skip => api(apiPath, Object.assign({}, p0, {skip: skip, limit: CommitLog.CHUNK})),
    onPage: r => {
      const list = r.commits || r.list || [];
      rows.insertAdjacentHTML("beforeend", list.map(c => {
        if (opts.rowHtml) return opts.rowHtml(c, r);
        return fileLogRow(c);  // グラフと同じ行 (ハッシュリンク + 件名)
      }).join(""));
      count.textContent = CommitLog.countText(null, pg.done, pg.skip, r.total !== undefined ? r.total : pg.total);
      sentinel.textContent = pg.done ? (pg.skip === 0 ? t("none") : "") : t("loading");
    },
    onError: e => { sentinel.textContent = t("error") + e.message; },
  });
  pg.watch();
  // 行クリック: そのコミットのファイル画面へ (グラフでは詳細)
  content.onclick = ev => {
    if (otherListSeq !== seq) return;
    const tr = ev.target.closest("tr.clickable");
    if (!tr || !tr.dataset.h || ev.target.closest("a, .copy")) return;
    if (ev.detail > 1) return;
    if (!history.state || !history.state.viaPush) {
      history.pushState({path: current, viaPush: true}, "", location.href);
    }
    location.href = "/files?hash=" + encodeURIComponent(tr.dataset.h);
  };
}
window.showOtherList = showOtherList;
window.showOtherBranchList = () => showOtherList("branches", "branch_list_title", "branch_list_help", "/api/branches", {});
window.showOtherTagList = () => showOtherList("tags", "tag_list_title", "tag_list_help", "/api/tags", {});
window.showOtherStashList = () => showOtherList("stash", "stash_list_title", "stash_list_help", "/api/stash-list", {});
window.showOtherReflog = function (branch) {
  // ブランチ選択付き reflog (グラフの showReflog に近づける)
  if (!beginOtherListView()) return;
  const seq = ++otherListSeq;
  title.textContent = "reflog " + (branch || "HEAD");
  setDocumentTitle("reflog " + (branch || "HEAD"));
  content.className = "";
  content.innerHTML = '<div class="meta"><label>' + esc(t("target_label") || "Target") +
    ': <select class="reflog-ref" id="filesReflogRef"><option value="">HEAD</option></select></label></div>' +
    '<div class="meta">' + esc(t("reflog_help")) + '</div>' +
    '<div class="log-head"><span class="meta" id="logCount">' + loadingInlineHtml() + '</span></div>' +
    CommitLog.tableHtml("") + '<div id="logSentinel" class="hint"></div>';
  document.getElementById("main").scrollTop = 0;
  // ブランチ候補を埋める
  api("/api/branches", {}).then(r => {
    if (otherListSeq !== seq) return;
    const sel = document.getElementById("filesReflogRef");
    if (!sel) return;
    const names = [];
    (r.commits || []).forEach(c => {
      // c[2] はラベル (★ name など)。ローカル名だけ拾う簡易版
      const lab = String(c[2] || "").replace(/^★\s*/, "");
      if (lab && !lab.includes("/") && !names.includes(lab)) names.push(lab);
    });
    names.sort();
    names.forEach(n => {
      const o = document.createElement("option");
      o.value = n; o.textContent = n;
      if (n === branch) o.selected = true;
      sel.appendChild(o);
    });
    if (branch) sel.value = branch;
  }).catch(() => {});
  function loadReflog(br) {
    if (logPager) logPager.stop();
    const rows = content.querySelector("table.log tbody");
    const count = content.querySelector("#logCount");
    const sentinel = content.querySelector("#logSentinel");
    if (rows) rows.innerHTML = "";
    title.textContent = "reflog " + (br || "HEAD");
    setDocumentTitle("reflog " + (br || "HEAD"));
    const p0 = br ? {branch: br} : {};
    const pg = logPager = CommitLog.createPager({
      root: document.getElementById("main"), sentinel: sentinel,
      alive: () => logPager === pg && otherListSeq === seq && !currentFile,
      load: skip => api("/api/reflog", Object.assign({}, p0, {skip: skip, limit: CommitLog.CHUNK})),
      onPage: r => {
        const list = r.commits || [];
        rows.insertAdjacentHTML("beforeend", list.map(c => fileLogRow(c)).join(""));
        count.textContent = CommitLog.countText(null, pg.done, pg.skip, r.total !== undefined ? r.total : pg.total);
        sentinel.textContent = pg.done ? (pg.skip === 0 ? t("none") : "") : t("loading");
      },
      onError: e => { sentinel.textContent = t("error") + e.message; },
    });
    pg.watch();
  }
  loadReflog(branch || "");
  content.onchange = ev => {
    if (otherListSeq !== seq) return;
    if (ev.target && ev.target.id === "filesReflogRef") loadReflog(ev.target.value);
  };
  content.onclick = ev => {
    if (otherListSeq !== seq) return;
    const tr = ev.target.closest("tr.clickable");
    if (!tr || !tr.dataset.h || ev.target.closest("a, .copy")) return;
    if (ev.detail > 1) return;
    if (!history.state || !history.state.viaPush) {
      history.pushState({path: current, viaPush: true}, "", location.href);
    }
    location.href = "/files?hash=" + encodeURIComponent(tr.dataset.h);
  };
};

// ---- 操作履歴 (その他メニュー)。グラフと同じ API + OtherLists.opHistoryHtml ----
window.showOtherOpHistory = function () {
  if (!beginOtherListView()) return;
  const seq = ++otherListSeq;
  title.textContent = t("op_history_title");
  setDocumentTitle(t("op_history_title"));
  content.className = "";
  content.innerHTML = '<div class="meta">' + esc(t("op_history_help")) + '</div>' + loadingHtml();
  document.getElementById("main").scrollTop = 0;
  api("/api/undo-history", {}).then(h => {
    if (otherListSeq !== seq) return;
    content.innerHTML = '<div class="meta">' + esc(t("op_history_help")) + "</div>" +
      OtherLists.opHistoryHtml(h.entries, {t: t, esc: esc});
  }).catch(e => {
    if (otherListSeq !== seq) return;
    content.innerHTML = '<div class="hint">' + esc(t("error") + e.message) + "</div>";
  });
};

// ---- メッセージ一覧 (その他メニュー)。トーストで出た通知のログ (common/message_log.js。グラフと共通) ----
window.showOtherMessageLog = function () {
  if (!beginOtherListView()) return;
  ++otherListSeq;
  title.textContent = t("message_log_title");
  setDocumentTitle(t("message_log_title"));
  content.className = "";
  content.innerHTML = '<div class="meta">' + esc(t("message_log_help")) + "</div>" + MessageLog.html();
  document.getElementById("main").scrollTop = 0;
};

// ---- コマンド実行 (その他メニュー)。入力したコマンドをバックグラウンドで動かし、出力の「パス:行」から飛べる (common/console_view.js。グラフと共通) ----
window.showOtherConsole = function (opts) {
  if (!beginOtherListView()) return;
  ++otherListSeq;
  if (!opts || !opts.noHistory) {
    // 履歴に目印を残して、戻る / 進むや、出力のリンクから飛んで戻ってきたときもこの画面に戻れるようにする
    const st = Object.assign({}, history.state, {path: current, consoleRun: true});
    if (history.state && history.state.consoleRun) history.replaceState(st, "", location.href);
    else history.pushState(st, "", location.href);
  }
  title.textContent = t("console_run_title");
  setDocumentTitle(t("console_run_title"));
  content.className = "";
  content.innerHTML = '<div class="meta">' + esc(t("console_help")) + "</div>" + ConsoleView.html();
  document.getElementById("main").scrollTop = 0;
  ConsoleView.bind(content);
};

// ---- submodule 一覧 (その他メニュー)。行 HTML・バー・認証は OtherLists 共通 ----
function filesSubmoduleAuthDeps() {
  return {
    post: postJson,
    t: t,
    askAuth: origin => openDialog((t("http_auth") || "HTTP auth") + " — " + origin, form => {
      field(form, t("auth_username") || "Username", input("text", "username"), false);
      form.querySelector('[name="username"]').autocomplete = "username";
      form.querySelector('[name="username"]').autofocus = true;
      field(form, t("auth_password") || "Password", input("password", "password"), false);
      form.querySelector('[name="password"]').autocomplete = "current-password";
    }, t("authenticate") || "OK"),
  };
}
window.showOtherSubmoduleList = function () {
  if (!beginOtherListView()) return;
  const seq = ++otherListSeq;
  title.textContent = t("submodule_list_title");
  setDocumentTitle(t("submodule_list_title"));
  const writable = !!(typeof CAN_COPY !== "undefined" && CAN_COPY);
  content.className = "";
  content.innerHTML = '<div class="meta">' + esc(t("submodule_list_help")) + "</div>" +
    OtherLists.submoduleBarHtml({writable: writable, t: t, esc: esc}) +
    '<div class="log-head"><span class="meta" id="logCount">' + loadingInlineHtml() + "</span></div>" +
    '<table class="log"><tbody id="smRows"></tbody></table>';
  document.getElementById("main").scrollTop = 0;
  OtherLists.bindAddPathHint(content);
  let submoduleBusy = false;
  function syncSel() { OtherLists.syncSel(content, submoduleBusy); }
  function smMsg(html) {
    const el = document.getElementById("submoduleMsg");
    if (el) el.innerHTML = html;
  }
  function runBatch(url, extra, confirmKey, workingKey, doneKey) {
    const paths = OtherLists.selectedPaths(content);
    if (!paths.length || submoduleBusy) return;
    if (confirmKey && !confirm(t(confirmKey, {n: paths.length}))) return;
    submoduleBusy = true; syncSel();
    smMsg(esc(t(workingKey, {n: paths.length})));
    OtherLists.postWithAuth(url, Object.assign({paths: paths, recursive: OtherLists.recursiveOn(content)}, extra || {}), doneKey, filesSubmoduleAuthDeps())
      .then(async r => {
        const failed = (r.results || []).filter(x => !x.ok).map(x => "<div>" + esc(x.path) + ": " + esc(x.error) + "</div>").join("");
        await reloadRows().catch(() => {});
        // 更新で親の gitlink が変わると差分になる。一覧・変更ファイルを読み直す (手動の画面更新なしで出す)
        if (url === "/api/submodule-update" && typeof window.refreshFilesState === "function") {
          await window.refreshFilesState().catch(() => {});
          // 開いているのが更新した submodule の差分なら、差分も作り直す
          if (currentFile && paths.includes(currentFile) && currentView === "diff" && typeof loadFileDiff === "function") {
            loadFileDiff(currentFile);
          } else if (currentFile && paths.includes(currentFile)) {
            updateDiffBtn();
          }
        }
        smMsg('<span style="color:' + (r.ok ? "#080" : "#b00") + '">' + esc(r.message || "") + "</span>" + failed);
      }).catch(e => smMsg('<span style="color:#b00">' + esc(t("error") + e.message) + "</span>"))
      .finally(() => { submoduleBusy = false; syncSel(); });
  }
  async function reloadRows() {
    const r = await api("/api/submodules", {});
    if (otherListSeq !== seq) return;
    const tbody = document.getElementById("smRows");
    if (!tbody) return;
    tbody.innerHTML = (r.commits || []).map((c, i) => OtherLists.submoduleRowHtml(c, r.submodules[i], {writable: writable, t: t, esc: esc})).join("");
    const count = document.getElementById("logCount");
    if (count) count.textContent = t("n_changes", {n: r.total != null ? r.total : (r.commits || []).length});
    syncSel();
  }
  api("/api/submodules", {}).then(r => {
    if (otherListSeq !== seq) return;
    const tbody = document.getElementById("smRows");
    tbody.innerHTML = (r.commits || []).map((c, i) => OtherLists.submoduleRowHtml(c, r.submodules[i], {writable: writable, t: t, esc: esc})).join("");
    const count = document.getElementById("logCount");
    if (count) count.textContent = t("n_changes", {n: r.total != null ? r.total : (r.commits || []).length});
    syncSel();
  }).catch(e => {
    if (otherListSeq !== seq) return;
    content.innerHTML = '<div class="hint">' + esc(t("error") + e.message) + "</div>";
  });
  let opening = false;
  content.onclick = ev => {
    if (otherListSeq !== seq) return;
    if (ev.target.closest("#submoduleUpdateBtn")) { runBatch("/api/submodule-update", {remote: false}, "submodule_confirm_update", "submodule_updating", "submodule_update_done"); return; }
    if (ev.target.closest("#submoduleUpdateRemoteBtn")) { runBatch("/api/submodule-update", {remote: true}, "submodule_confirm_update_remote", "submodule_updating", "submodule_update_done"); return; }
    if (ev.target.closest("#submoduleFetchBtn")) { runBatch("/api/submodule-fetch", {}, "", "submodule_fetching", "submodule_fetch_done"); return; }
    if (ev.target.closest("#submoduleAddToggle")) {
      const f = document.getElementById("submoduleAddForm");
      if (f) { f.hidden = !f.hidden; if (!f.hidden) document.getElementById("smAddUrl").focus(); }
      return;
    }
    if (ev.target.closest("#submoduleAddGo")) {
      const val = id => (document.getElementById(id) || {}).value || "";
      const url = val("smAddUrl").trim(), path = val("smAddPath").trim(), branch = val("smAddBranch").trim();
      if (!url || !path) { smMsg(esc(t("submodule_url_and_path_required"))); return; }
      if (submoduleBusy) return;
      submoduleBusy = true; syncSel();
      const go = document.getElementById("submoduleAddGo");
      if (go) go.disabled = true;
      smMsg(esc(t("submodule_adding", {path: path})));
      OtherLists.postWithAuth("/api/submodule-add", {url: url, path: path, branch: branch, recursive: OtherLists.recursiveOn(content)}, "", filesSubmoduleAuthDeps())
        .then(async r => {
          for (const id of ["smAddUrl", "smAddPath", "smAddBranch"]) {
            const el = document.getElementById(id); if (el) { el.value = ""; delete el.dataset.touched; }
          }
          await reloadRows().catch(() => {});
          smMsg('<span style="color:#080">' + esc(r.message || "").replace(/\n/g, "<br>") + "</span>");
        }).catch(e => smMsg('<span style="color:#b00">' + esc(t("error") + e.message) + "</span>"))
        .finally(() => { submoduleBusy = false; syncSel(); if (go) go.disabled = false; });
      return;
    }
    if (ev.target.id === "submoduleAll") {
      for (const el of content.querySelectorAll("input.submodule-sel")) el.checked = ev.target.checked;
      syncSel(); return;
    }
    if (ev.target.classList && ev.target.classList.contains("submodule-sel")) { syncSel(); return; }
    const tr = ev.target.closest("tr.submodule-row");
    if (!tr || ev.target.closest("td.sel")) return;
    if (!tr.dataset.init) { smMsg(esc(t("submodule_uninit_tip"))); return; }
    if (opening) return;
    opening = true;
    const path = tr.dataset.path;
    smMsg(esc(t("submodule_opening", {path: path})));
    postJson("/api/submodule-open", {path: path, start_path: "/files"}).then(r => {
      let link = "";
      if (r.port) {
        const url = location.protocol + "//" + location.hostname + ":" + r.port + (r.start_path || "/files");
        window.open(url, "_blank");
        link = ' <a href="' + esc(url) + '" target="_blank" rel="noopener">' + esc(url) + "</a>";
      }
      smMsg(esc(r.message || "") + link);
    }).catch(e => smMsg('<span style="color:#b00">' + esc(t("error") + e.message) + "</span>"))
      .finally(() => { opening = false; });
  };
};


// ---- リポジトリ内検索 (git grep)。ファイル内検索は CodeMirror (Ctrl+F) のまま ----
const REPO_SEARCH_HISTORY_KEY = "gitGraph.repoSearchHistory.v1";
let repoSearchHistory = (() => {
  try {
    const saved = JSON.parse(sessionStorage.getItem(REPO_SEARCH_HISTORY_KEY) || "[]");
    return Array.isArray(saved) ? saved.filter(item => item && typeof item.id === "string" &&
      typeof item.hash === "string" && typeof item.query === "string" && Array.isArray(item.hits)).slice(0, 20) : [];
  } catch (e) { return []; }
})();
let repoSearchHistoryId = Date.now();
let pendingRepoSearchText = "";
function selectedRepoSearchText() {
  const active = document.activeElement;
  if (active && typeof active.selectionStart === "number" && active.selectionEnd > active.selectionStart) {
    return active.value.slice(active.selectionStart, active.selectionEnd).trim();
  }
  if (typeof textEditor !== "undefined" && textEditor && textEditor.view) {
    const view = textEditor.view, selection = view.state.selection.main;
    if (!selection.empty) return view.state.sliceDoc(selection.from, selection.to).trim();
  }
  const selection = window.getSelection && window.getSelection();
  return selection && !selection.isCollapsed ? selection.toString().trim() : "";
}
const repoSearchButton = document.getElementById("repoSearchBtn");
if (repoSearchButton) repoSearchButton.addEventListener("mousedown", () => {
  pendingRepoSearchText = selectedRepoSearchText();
});
window.showRepoSearch = function showRepoSearch(savedSearch, replaceCurrent) {
  const selectedText = savedSearch ? "" : (pendingRepoSearchText || selectedRepoSearchText());
  pendingRepoSearchText = "";
  if (!beginOtherListView()) return;
  const latestSearch = repoSearchHistory.find(item => item.hash === hash);
  let searchState = savedSearch || (latestSearch
    ? {pathDefault: latestSearch.pathDefault, query: latestSearch.query, path: latestSearch.path, ignoreCase: latestSearch.ignoreCase, historyId: latestSearch.id}
    : {pathDefault: current, query: "", path: current, ignoreCase: false});
  if (selectedText) searchState = Object.assign({}, searchState, {query: selectedText, historyId: null});
  const state = Object.assign({}, history.state, {path: current, repoSearch: searchState});
  if (savedSearch || replaceCurrent || (history.state && history.state.repoSearch)) history.replaceState(state, "", location.href);
  else history.pushState(state, "", location.href);
  const seq = ++otherListSeq;
  title.textContent = t("repo_search_title");
  setDocumentTitle(t("repo_search_title"));
  content.className = "";
  const pathDefault = searchState.pathDefault || "";
  content.innerHTML =
    '<div class="meta">' + esc(t("repo_search_help")) + "</div>" +
    '<form class="repo-search-form" id="repoSearchForm">' +
    '<label class="repo-search-q">' + esc(t("repo_search_query")) +
    '<input type="search" id="repoSearchQ" autocomplete="off" spellcheck="false" placeholder="' + esc(t("repo_search_query_ph")) + '"></label>' +
    '<label class="repo-search-path">' + esc(t("repo_search_path")) +
    '<input type="text" id="repoSearchPath" autocomplete="off" spellcheck="false" value="' + esc(pathDefault) +
    '" placeholder="' + esc(t("repo_search_path_ph")) + '"></label>' +
    '<label class="repo-search-ic"><input type="checkbox" id="repoSearchIC"> ' + esc(t("repo_search_ignore_case")) + "</label>" +
    '<span class="repo-search-actions">' +
    '<button type="submit" class="sbtn primary" id="repoSearchGo">' + esc(t("repo_search_go")) + "</button>" +
    '<button type="button" class="sbtn" id="repoSearchByName" title="' + esc(t("tip_repo_search_by_name")) + '">' +
    esc(t("repo_search_by_name")) + "</button></span>" +
    "</form>" +
    '<section class="repo-search-history" id="repoSearchHistorySection"><h3>' + esc(t("repo_search_history")) + "</h3>" +
    '<div id="repoSearchHistory"></div></section>' +
    '<div class="log-head"><span class="meta" id="repoSearchCount"></span></div>' +
    '<div id="repoSearchResults" class="repo-search-results"></div>';
  document.getElementById("main").scrollTop = 0;
  const qEl = document.getElementById("repoSearchQ");
  const pathEl = document.getElementById("repoSearchPath");
  const icEl = document.getElementById("repoSearchIC");
  const countEl = document.getElementById("repoSearchCount");
  const resultsEl = document.getElementById("repoSearchResults");
  const historySection = document.getElementById("repoSearchHistorySection");
  const historyEl = document.getElementById("repoSearchHistory");
  qEl.value = searchState.query || "";
  pathEl.value = searchState.path === undefined ? pathDefault : searchState.path;
  icEl.checked = !!searchState.ignoreCase;
  if (qEl) qEl.focus();

  function saveSearchState() {
    if (!history.state || !history.state.repoSearch) return;
    const updated = Object.assign({}, history.state.repoSearch, {
      query: qEl.value, path: pathEl.value, ignoreCase: icEl.checked, historyId: null,
    });
    history.replaceState(Object.assign({}, history.state, {repoSearch: updated}), "", location.href);
  }

  function renderHits(hits, truncated, mode) {
    const modeLabel = mode === "path" ? t("repo_search_mode_path") : t("repo_search_mode_content");
    countEl.textContent = t("repo_search_hits", {n: hits.length}) +
      " (" + modeLabel + ")" +
      (truncated ? " — " + t("repo_search_truncated") : "");
    if (!hits.length) {
      resultsEl.innerHTML = '<p class="hint">' + esc(t("repo_search_no_hits")) + "</p>";
      return;
    }
    if (mode === "path") {
      resultsEl.innerHTML = '<table class="repo-search-table"><tbody>' + hits.map(h =>
        '<tr class="repo-hit" data-path="' + esc(h.path) + '" data-line="1">' +
        '<td class="repo-hit-loc"><span class="repo-hit-path">' + esc(h.path) + "</span></td></tr>"
      ).join("") + "</tbody></table>";
      return;
    }
    resultsEl.innerHTML = '<table class="repo-search-table"><tbody>' + hits.map(h =>
      '<tr class="repo-hit" data-path="' + esc(h.path) + '" data-line="' + h.line + '">' +
      '<td class="repo-hit-loc"><span class="repo-hit-path">' + esc(h.path) + "</span>" +
      '<span class="repo-hit-line">:' + h.line + "</span></td>" +
      '<td class="repo-hit-text"><code>' + esc(h.text) + "</code></td></tr>"
    ).join("") + "</tbody></table>";
  }

  function renderSearchHistory(selectedId) {
    const entries = repoSearchHistory.filter(item => item.hash === hash);
    historySection.hidden = !entries.length;
    historyEl.innerHTML = entries.map(item =>
      '<button type="button" class="sbtn repo-search-history-item" data-search-history-id="' + item.id + '"' +
      (item.id === selectedId ? ' aria-current="true"' : "") + ">" +
      esc(item.query) + " · " +
      esc(item.mode === "path" ? t("repo_search_mode_path") : t("repo_search_mode_content")) + " · " +
      esc(item.path || t("repo_search_all_path")) + " · " +
      esc(t("repo_search_hits", {n: item.hits.length})) + "</button>"
    ).join("");
  }

  function openHit(path, line) {
    if (otherListSeq !== seq) return;
    if (!leaveEdit()) return;
    ++otherListSeq;
    const dir = parentDir(path);
    const go = () => {
      // #L は showCode 完了時の jumpToHashLine が読む
      const url = pageUrl(dir, path) + "#L" + line;
      history.pushState({path: dir, file: path}, "", url);
      current = dir;
      loadFile(path, false);
    };
    if (dir !== current) loadTree(dir, false).then(go);
    else go();
  }

  function runSearch(ev, mode) {
    if (ev) ev.preventDefault();
    if (otherListSeq !== seq) return;
    mode = mode === "path" ? "path" : "content";
    saveSearchState();
    const q = (qEl && qEl.value || "").trim();
    if (!q) {
      countEl.textContent = t("repo_search_empty");
      resultsEl.innerHTML = "";
      return;
    }
    const path = (pathEl && pathEl.value || "").trim();
    countEl.textContent = t("repo_search_searching");
    resultsEl.innerHTML = "";
    const params = {hash: hash, q: q};
    if (path) params.path = path;
    if (icEl && icEl.checked) params.i = "1";
    const endpoint = mode === "path" ? "/api/repo-find" : "/api/repo-grep";
    api(endpoint, params).then(r => {
      if (otherListSeq !== seq) return;
      const hits = r.hits || [];
      const ignoreCase = !!(icEl && icEl.checked);
      const resultMode = r.mode === "path" || mode === "path" ? "path" : "content";
      const previous = repoSearchHistory.find(item => item.hash === hash && item.query === q &&
        item.path === path && item.ignoreCase === ignoreCase && (item.mode || "content") === resultMode);
      const result = {
        id: previous ? previous.id : String(++repoSearchHistoryId),
        hash: hash, pathDefault: searchState.pathDefault, query: q, path: path,
        ignoreCase: ignoreCase, mode: resultMode, hits: hits, truncated: !!r.truncated, createdAt: Date.now(),
      };
      repoSearchHistory = [result, ...repoSearchHistory.filter(item => item.id !== result.id)].slice(0, 20);
      try { sessionStorage.setItem(REPO_SEARCH_HISTORY_KEY, JSON.stringify(repoSearchHistory)); } catch (e) { /* 保存できなくても画面内の履歴は使う */ }
      searchState.historyId = result.id;
      searchState.mode = resultMode;
      if (history.state && history.state.repoSearch) {
        const updated = Object.assign({}, history.state.repoSearch, {
          query: q, path: path, ignoreCase: result.ignoreCase, mode: resultMode, historyId: result.id,
        });
        history.replaceState(Object.assign({}, history.state, {repoSearch: updated}), "", location.href);
      }
      renderSearchHistory(result.id);
      renderHits(hits, r.truncated, resultMode);
    }).catch(e => {
      if (otherListSeq !== seq) return;
      countEl.textContent = "";
      resultsEl.innerHTML = '<p class="hint">' + esc(t("error") + e.message) + "</p>";
    });
  }

  const form = document.getElementById("repoSearchForm");
  if (form) form.onsubmit = function (ev) { runSearch(ev, "content"); };
  const byNameBtn = document.getElementById("repoSearchByName");
  if (byNameBtn) byNameBtn.onclick = function (ev) { runSearch(ev, "path"); };
  qEl.oninput = pathEl.oninput = icEl.onchange = saveSearchState;
  content.onclick = ev => {
    if (otherListSeq !== seq) return;
    const previous = ev.target.closest("[data-search-history-id]");
    if (previous) {
      const item = repoSearchHistory.find(entry => entry.id === previous.dataset.searchHistoryId);
      if (item) window.showRepoSearch({
        hash: item.hash, pathDefault: item.pathDefault, query: item.query, path: item.path,
        ignoreCase: item.ignoreCase, mode: item.mode || "content", historyId: item.id,
      });
      return;
    }
    const tr = ev.target.closest("tr.repo-hit");
    if (!tr) return;
    openHit(tr.dataset.path, parseInt(tr.dataset.line, 10) || 1);
  };
  renderSearchHistory(searchState.historyId);
  if (searchState.query) {
    const query = searchState.query.trim(), path = (searchState.path || "").trim();
    const mode = searchState.mode === "path" ? "path" : "content";
    const cached = repoSearchHistory.find(item => item.hash === hash && item.id === searchState.historyId) ||
      repoSearchHistory.find(item => item.hash === hash && item.query === query && item.path === path &&
        item.ignoreCase === !!searchState.ignoreCase && (item.mode || "content") === mode);
    if (cached) renderHits(cached.hits, cached.truncated, cached.mode || mode);
    else runSearch(null, mode);
  }
};

document.addEventListener("keydown", ev => {
  // Ctrl+Shift+F / Cmd+Shift+F: リポジトリ内検索 (CodeMirror の Ctrl+F はファイル内のまま)
  if (!(ev.ctrlKey || ev.metaKey) || !ev.shiftKey) return;
  if (ev.key !== "f" && ev.key !== "F") return;
  if (ev.target && (ev.target.closest && ev.target.closest("input, textarea, select, [contenteditable]"))) {
    // 入力中でもリポジトリ検索は開いてよい (エディタ内は CodeMirror が Ctrl+F を使う。Shift 付きなので被らない)
  }
  if (document.querySelector('[id$="Modal"]:not([hidden]), #dlgBg')) return;
  ev.preventDefault();
  if (window.showRepoSearch) window.showRepoSearch();
});
