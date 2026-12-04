/* ---- files/04_selection.js ---- */
// ---- 左ペインの multi 選択 (Ctrl / Shift + クリック) に対するステージ / rm / 移動 / コミット ----
// ステージ用チェックボックスは廃止。ステージ状態はバッジで分かる。選択はこの multi に統一する。
function setSelMsg(text, ok) { setStatus(text || "", ok === false ? "error" : (ok === true ? "success" : "info"), ok === false); }

/** 操作対象のパス。sideMulti があればそれ、無ければキーボードで選んでいる行 (ルート以外) */
function selectedActionPaths() {
  const paths = new Set(sideMulti);
  if (!paths.size && selectedEntry && selectedEntry.isConnected && !selectedEntry.classList.contains("root")) {
    const p = selectedEntry.dataset.path;
    if (p !== undefined && p !== null) paths.add(p);
  }
  return [...paths].filter(p => p !== "").sort();
}

/** 差分に使える 2 ファイルのパス (選択順)。ディレクトリや 2 件以外は null */
function selectedDiffPaths() {
  const ordered = [];
  const seen = new Set();
  sideMulti.forEach(p => {
    if (p && !seen.has(p)) { seen.add(p); ordered.push(p); }
  });
  if (ordered.length !== 2 && selectedEntry && selectedEntry.isConnected && !selectedEntry.classList.contains("root")) {
    const p = selectedEntry.dataset.path;
    if (p && !seen.has(p)) { seen.add(p); ordered.push(p); }
  }
  if (ordered.length !== 2) return null;
  for (const path of ordered) {
    const e = entryInfo[path];
    const row = (typeof sideRow === "function" && sideRow(path))
      || content.querySelector('tr.dir-log-row[data-path="' + CSS.escape(path) + '"]')
      || list.querySelector('.entry[data-path="' + CSS.escape(path) + '"]');
    const type = (e && e.type) || (row && row.dataset.type) || "";
    if (type === "tree" || type === "commit") return null;
  }
  return ordered;
}

function stagePlan() {
  // 選んだパスについて: 未ステージ / 未追跡 → git add、ステージ済み → git reset (unstage)
  const paths = selectedActionPaths();
  const stage = new Set(), unstage = new Set();
  paths.forEach(path => {
    const matches = wipStatusFiles.filter(f => f.path === path || f.path.startsWith(path + "/"));
    if (matches.length) {
      matches.forEach(f => {
        if (f.wip === "conflict") return;
        if (f.wip === "staged") unstage.add(f.path);
        else if (f.wip === "unstaged" || f.wip === "untracked") stage.add(f.path);
      });
    } else {
      // 変更のない追跡中のファイル / ディレクトリ: 選んだらステージ対象にしない (add する物が無い)
      // ディレクトリ配下に変更がある場合は上で matches に入る
    }
  });
  // ステージ済みと未ステージの両方の変更があるファイル (MM) は、git add も git reset も、どちらも対象にする (別々のメニュー項目なので)
  return {stage_paths: [...stage].sort(), unstage_paths: [...unstage].sort()};
}

function checkedStagePaths() {
  // rm / rm --cached の対象 = 選んだパス (未追跡は別途弾く)
  return selectedActionPaths();
}

function updateSelBar() {
  updateFileTreeMenu();
}

function discardablePaths() {
  // /api/discard は変更のあるパスだけ受け付ける
  const paths = selectedActionPaths();
  const known = new Set(wipStatusFiles.map(f => f.path));
  const out = new Set();
  paths.forEach(path => {
    if (known.has(path)) out.add(path);
    wipStatusFiles.forEach(f => {
      if (f.path === path || f.path.startsWith(path + "/")) out.add(f.path);
    });
  });
  return [...out].sort();
}

function updateFileTreeMenu() {
  const menu = document.getElementById("fileTreeMenu");
  if (!menu) return;
  const plan = stagePlan();
  const paths = selectedActionPaths();
  const canEdit = isWip && CAN_EDIT;
  const ftmAdd = document.getElementById("ftmAdd");
  const ftmReset = document.getElementById("ftmReset");
  const ftmCheckout = document.getElementById("ftmCheckout");
  const ftmDelete = document.getElementById("ftmDelete");
  const ftmMove = document.getElementById("ftmMove");
  const ftmNewFile = document.getElementById("ftmNewFile");
  const ftmNewDir = document.getElementById("ftmNewDir");
  const ftmLog = document.getElementById("ftmLog");
  const ftmDiff = document.getElementById("ftmDiff");
  if (ftmAdd) ftmAdd.disabled = !(canEdit && plan.stage_paths.length);
  if (ftmReset) ftmReset.disabled = !(canEdit && plan.unstage_paths.length);
  if (ftmCheckout) ftmCheckout.disabled = !(canEdit && discardablePaths().length);
  if (ftmDelete) ftmDelete.disabled = !(canEdit && paths.length);
  if (ftmMove) ftmMove.disabled = !moveEnabled() || !paths.length;
  // 新規は、いまの右ペインのディレクトリ (または選んだフォルダ) に作る。ログは単一パスのとき
  if (ftmNewFile) ftmNewFile.disabled = !(canEdit && isWip);
  if (ftmNewDir) ftmNewDir.disabled = !(canEdit && isWip);
  // ログは単一パス、またはルート選択時 (リポジトリ全体)
  const onRoot = !!(selectedEntry && selectedEntry.isConnected && selectedEntry.classList.contains("root"));
  if (ftmLog) ftmLog.disabled = paths.length !== 1 && !onRoot;
  if (ftmDiff) ftmDiff.disabled = !selectedDiffPaths();
}

function isUntrackedEntry(p) {  // 未追跡のファイル / 中がすべて未追跡のディレクトリ (git rm できない)
  const e = entryInfo[p] || {};
  return e.xy === "??" || (e.type === "tree" && e.st === "?") || wipStatusFiles.some(f => f.path === p && f.wip === "untracked");
}
function runSel(url, body, onDone) {
  if (!wipSelectionEnabled()) return;
  const wasEditing = editing;
  if (!leaveEdit()) return;
  setSelMsg(t("wip_execute"), true);
  fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)})
    .then(r => r.ok ? r.json() : r.text().then(m => { throw new Error(m || r.status); }))
    .then(r => {
      stageOverrides.clear(); stageDirty = false; setSelMsg(r.message, true);
      refreshUndoButtonsSafe();
      return onDone(r, wasEditing);
    })
    .catch(e => setSelMsg(e.message, false))
    .finally(() => { updateSelBar(); if (typeof updateRmBtns === "function") updateRmBtns(); });
}
function reloadAfterSel(dir, fileGone, wasEditing) {  // 一覧を読み直し、変更の印・差分ボタン・開いているファイルを合わせる
  entryInfo = {};
  if (fileGone) clearFile();
  return loadTree(dir, dir !== current).then(() => {
    if (!currentFile) showDir();
    else if (wasEditing) return loadFile(currentFile, false);  // 編集欄を閉じたので内容を出し直す
    else updateDiffBtn();
  }).then(refreshWipCommitPanel);
}
function refreshWipCommitPanel() {
  if (!wipCommitPanel) return;
  return wipCommitPanel.render(document.getElementById("wipCommitPanel"), {});
}
function underAny(path, dirs) { return dirs.some(d => path === d || path.startsWith(d + "/")); }
/** パス一覧を削除。ダイアログで --cached を選べる (右クリックメニュー・ファイル表示バー共通) */
async function doDeletePaths(paths) {
  paths = [...new Set(paths)].filter(p => p).sort();
  const n = paths.length;
  if (!n) return;
  if (!CAN_EDIT || typeof openDialog !== "function") return;
  const hasTracked = paths.some(p => !isUntrackedEntry(p));
  const values = await openDialog(t("files_delete_title", {n: n}), form => {
    const hint = document.createElement("p");
    hint.className = "hint";
    hint.textContent = t("files_delete_hint");
    form.appendChild(hint);
    if (hasTracked) {
      const ck = input("checkbox", "cached");
      field(form, t("rm_cached_label"), ck, true);
    }
  }, t("files_delete_button"));
  if (!values) return;
  const cached = !!(hasTracked && values.cached);
  if (fileDeleteBtn) fileDeleteBtn.disabled = true;
  runSel("/api/files-delete", {paths: paths, cached: cached}, (r, wasEditing) => {
    let dir = current;
    if (!cached) {
      while (dir && underAny(dir, paths)) dir = dir.includes("/") ? dir.slice(0, dir.lastIndexOf("/")) : "";
    }
    const fileGone = !cached && !!currentFile && underAny(currentFile, paths);
    return reloadAfterSel(dir, fileGone, wasEditing).then(() => {
      if (cached && currentFile && paths.includes(currentFile)) {
        updateDiffBtn();
        setFileMsg(r.message, true);
      } else if (!fileGone && r && r.message) {
        setFileMsg(r.message, true);
      }
    });
  });
}
function doSelDelete() {  // 右クリックメニュー: multi 選択
  return doDeletePaths(selectedActionPaths());
}
function doFileDelete() {  // ファイル表示バー: いま開いているファイル
  if (!currentFile) return;
  return doDeletePaths([currentFile]);
}
if (fileDeleteBtn) fileDeleteBtn.onclick = () => doFileDelete();


// ---- 左ペインの右クリックメニュー ----
const fileTreeMenu = document.getElementById("fileTreeMenu");

function closeFileTreeMenu() {
  if (!fileTreeMenu || fileTreeMenu.hidden) return;
  fileTreeMenu.hidden = true;
  fileTreeMenu.classList.remove("near-pointer");
  fileTreeMenu.style.removeProperty("--menu-left");
  fileTreeMenu.style.removeProperty("--menu-top");
}

function positionFileTreeMenu(ev) {
  if (!fileTreeMenu || !ev) return;
  const gap = 4, edge = 8;
  fileTreeMenu.classList.add("near-pointer");
  fileTreeMenu.hidden = false;
  fileTreeMenu.style.setProperty("--menu-left", (ev.clientX + gap) + "px");
  fileTreeMenu.style.setProperty("--menu-top", (ev.clientY + gap) + "px");
  const rect = fileTreeMenu.getBoundingClientRect();
  let left = ev.clientX + gap, top = ev.clientY + gap;
  if (left + rect.width > window.innerWidth - edge) left = ev.clientX - rect.width - gap;
  if (top + rect.height > window.innerHeight - edge) top = ev.clientY - rect.height - gap;
  left = Math.max(edge, Math.min(left, window.innerWidth - rect.width - edge));
  top = Math.max(edge, Math.min(top, window.innerHeight - rect.height - edge));
  fileTreeMenu.style.setProperty("--menu-left", left + "px");
  fileTreeMenu.style.setProperty("--menu-top", top + "px");
}

/** 右クリックした行を操作対象にする。既に multi に含まれていれば multi を保つ */
function ensureContextSelection(row) {
  if (!row) return;
  // ルート: multi を解除してルート行だけ選ぶ (操作対象パスは空。新規・ログ用)
  if (row.classList.contains("root") || row.dataset.path === "") {
    if (sideMulti.size) {
      sideMulti.clear();
      if (typeof applySideMulti === "function") applySideMulti();
      else updateSelBar();
    }
    selectEntry(row, true);
    syncDirLogMulti();
    return;
  }
  const path = pathOfNavRow(row);  // 左のツリー・右の一覧は data-path。「変更ファイル」の行 (tr.frow) は、行のリンクから
  if (path === undefined || path === null || path === "") return;
  selectEntry(row, true);
  if (sideMulti.has(path)) {
    // 右ペイン行の multi 見た目も合わせる
    syncDirLogMulti();
    return;
  }
  sideMulti.clear();
  sideMulti.add(path);
  if (typeof applySideMulti === "function") applySideMulti();
  else updateSelBar();
  syncDirLogMulti();
}

/** 右ペインのフォルダ一覧行に multi 印を付ける (sideMulti と同期) */
function syncDirLogMulti() {
  content.querySelectorAll("tr.dir-log-row").forEach(tr => {
    tr.classList.toggle("multi", sideMulti.has(tr.dataset.path));
  });
}

function openFileTreeMenu(ev, row) {
  if (!fileTreeMenu) return;
  if (row) ensureContextSelection(row);
  updateFileTreeMenu();
  if (typeof window.mbCloseMenus === "function") window.mbCloseMenus();
  positionFileTreeMenu(ev);
  requestAnimationFrame(() => {
    const first = [...fileTreeMenu.querySelectorAll(".abtn")].find(b => !b.disabled);
    if (first) first.focus();
  });
}

function fileTreeMenuTargetRow(ev) {
  // 左ペインの行 (ルート含む)、または右ペインのフォルダ一覧 (tr.dir-log-row)
  const row = ev.target.closest && ev.target.closest(
    "#list .entry, #changes .entry, #changes tr.frow, #content tr.dir-log-row");
  return row || null;
}

/** 右ペインのフォルダ一覧を表示中か (ファイル・ログ・blame などではない) */
function isDirListingView() {
  return !currentFile && !dirLogOn && !!content.querySelector("table.dir-log tr.dir-log-row, table.dir-log");
}

document.addEventListener("contextmenu", ev => {
  if (!ev.target.closest) return;
  if (ev.target.closest("input, textarea, select, button.open-right, a.commit-graph")) return;
  const inTree = !!ev.target.closest("#tree");
  const inContent = !!ev.target.closest("#content");
  if (!inTree && !inContent) return;

  const row = fileTreeMenuTargetRow(ev);
  if (row) {
    ev.preventDefault();
    ev.stopPropagation();
    openFileTreeMenu(ev, row);
    return;
  }
  // 右ペインのフォルダ一覧の空き (表の外・空ディレクトリ): いまのディレクトリ向けにメニューを開く
  if (inContent && isDirListingView() && isWip) {
    ev.preventDefault();
    ev.stopPropagation();
    // 行を選んでいない扱い (新規作成は current、add/rm は無効)
    if (sideMulti.size) {
      sideMulti.clear();
      if (typeof applySideMulti === "function") applySideMulti();
    }
    if (selectedEntry && selectedEntry.isConnected && content.contains(selectedEntry)) selectEntry(null, true);
    openFileTreeMenu(ev, null);
  }
});

document.addEventListener("keydown", ev => {
  const isCtx = ev.key === "ContextMenu" || (ev.key === "F10" && ev.shiftKey);
  if (!isCtx) return;
  if (!ev.target.closest) return;
  if (ev.target.closest("input, textarea, select")) return;
  const inTree = !!ev.target.closest("#tree");
  const inMain = !!ev.target.closest("#main");
  if (!inTree && !inMain) return;
  let row = (selectedEntry && selectedEntry.isConnected) ? selectedEntry : null;
  // 右ペインのフォルダ行が multi のとき、その先頭行をメニュー位置の基準にする
  if (!row && sideMulti.size && content.querySelector("table.dir-log")) {
    const p = [...sideMulti][0];
    row = content.querySelector('tr.dir-log-row[data-path="' + CSS.escape(p) + '"]');
  }
  if (!row) return;
  // 右ペインの行ならフォルダ一覧表示中だけ
  if (row.closest && row.closest("#content") && !isDirListingView()) return;
  ev.preventDefault();
  const rect = row.getBoundingClientRect();
  const fake = {type: "contextmenu", clientX: rect.left + Math.min(120, rect.width / 2), clientY: rect.top + rect.height / 2, detail: 1};
  openFileTreeMenu(fake, row);
});

document.addEventListener("click", ev => {
  if (!fileTreeMenu || fileTreeMenu.hidden) return;
  if (ev.target.closest && ev.target.closest("#fileTreeMenu")) return;
  closeFileTreeMenu();
}, true);
document.addEventListener("keydown", ev => {
  if (ev.key === "Escape" && fileTreeMenu && !fileTreeMenu.hidden) {
    closeFileTreeMenu();
    ev.preventDefault();
  }
});

function doSelAddOnly() {
  const plan = stagePlan();
  if (!plan.stage_paths.length) return;
  runSel("/api/stage", {stage_paths: plan.stage_paths, unstage_paths: []}, (r, wasEditing) => reloadAfterSel(current, false, wasEditing));
}
function doSelResetOnly() {
  const plan = stagePlan();
  if (!plan.unstage_paths.length) return;
  runSel("/api/stage", {stage_paths: [], unstage_paths: plan.unstage_paths}, (r, wasEditing) => reloadAfterSel(current, false, wasEditing));
}
function doSelDiscard() {
  const paths = discardablePaths();
  if (!paths.length) return;
  if (!confirm(t("confirm_discard", {n: paths.length}))) return;
  runSel("/api/discard", {paths: paths}, (r, wasEditing) => reloadAfterSel(current, false, wasEditing));
}
function doSelLog() {
  const paths = selectedActionPaths();
  const onRoot = !!(selectedEntry && selectedEntry.isConnected && selectedEntry.classList.contains("root"));
  if (paths.length !== 1 && !onRoot) return;
  const path = (onRoot && paths.length !== 1) ? "" : paths[0];
  const e = entryInfo[path] || {};
  const side = typeof sideRow === "function" ? sideRow(path) : null;
  const dirRow = path ? content.querySelector('tr.dir-log-row[data-path="' + CSS.escape(path) + '"]') : null;
  const isTree = onRoot || path === "" || e.type === "tree" || (side && side.dataset.type === "tree") || (dirRow && dirRow.dataset.type === "tree");
  closeFileTreeMenu();
  if (isTree) {
    // openDir は loadTree(...).then(showDir) なので、直後に openDirLog すると showDir がログを上書きする。
    // ディレクトリを合わせてからログだけ出す (showDir は呼ばない)。
    if (!leaveEdit()) return;
    showFilePane();
    if (currentFile) clearFile();
    const showLog = () => {
      if (typeof openDirLog === "function") openDirLog();
      else if (dirLogBtn) dirLogBtn.click();
    };
    const intent = ++viewSeq;  // 続けて別の表示 (一覧など) を頼まれたら、この続きは捨てる
    if (current === path) { showLog(); return; }
    loadTree(path, true, {navOnly: true}).then(() => { if (intent === viewSeq) showLog(); });
    return;
  }
  if (typeof loadFile === "function") loadFile(path, true);
  if (fileLogBtn) fileLogBtn.click();
}
function contextCreateDir() {
  const paths = selectedActionPaths();
  let dest = current || "";
  if (selectedEntry && selectedEntry.isConnected && selectedEntry.classList.contains("root") && !paths.length) {
    dest = "";
  } else if (paths.length === 1) {
    const p = paths[0], e = entryInfo[p] || {};
    const row = sideRow(p);
    if ((e.type === "tree") || (row && row.dataset.type === "tree")) dest = p;
    else dest = parentDir(p);
  }
  closeFileTreeMenu();
  if (dest !== current && typeof openDir === "function") {
    openDir(dest);
    setTimeout(() => { if (typeof promptCreateEntry === "function") promptCreateEntry("dir"); }, 0);
  } else if (typeof promptCreateEntry === "function") {
    promptCreateEntry("dir");
  }
}
function contextCreateFile() {
  const paths = selectedActionPaths();
  let dest = current || "";
  if (selectedEntry && selectedEntry.isConnected && selectedEntry.classList.contains("root") && !paths.length) {
    dest = "";
  } else if (paths.length === 1) {
    const p = paths[0], e = entryInfo[p] || {};
    const row = sideRow(p);
    if ((e.type === "tree") || (row && row.dataset.type === "tree")) dest = p;
    else dest = parentDir(p);
  }
  closeFileTreeMenu();
  if (dest !== current && typeof openDir === "function") {
    openDir(dest);
    setTimeout(() => { if (typeof promptCreateEntry === "function") promptCreateEntry("file"); }, 0);
  } else if (typeof promptCreateEntry === "function") {
    promptCreateEntry("file");
  }
}

function doSelDiff() {
  const pair = selectedDiffPaths();
  if (!pair) return;
  const [a, b] = pair;
  closeFileTreeMenu();
  if (typeof openTwoFileDiff === "function") openTwoFileDiff(a, b, {push: true});
}
(function bindFileTreeMenu() {
  const tips = {
    ftmAdd: "tip_git_add", ftmReset: "tip_git_reset", ftmCheckout: "tip_git_checkout_files",
    ftmDelete: "tip_files_delete", ftmMove: "tip_sel_move",
    ftmNewFile: "tip_create_file", ftmNewDir: "tip_create_dir", ftmLog: "log",
    ftmDiff: "tip_files_diff"
  };
  Object.keys(tips).forEach(id => {
    const el = document.getElementById(id);
    if (el) el.title = t(tips[id]);
  });
  const on = (id, fn) => {
    const el = document.getElementById(id);
    if (el) el.onclick = () => { fn(); closeFileTreeMenu(); };
  };
  on("ftmAdd", doSelAddOnly);
  on("ftmReset", doSelResetOnly);
  on("ftmCheckout", doSelDiscard);
  on("ftmDelete", doSelDelete);
  on("ftmMove", () => { if (typeof promptMoveSelection === "function") promptMoveSelection(); });
  on("ftmNewFile", contextCreateFile);
  on("ftmNewDir", contextCreateDir);
  on("ftmLog", doSelLog);
  on("ftmDiff", doSelDiff);
})();
