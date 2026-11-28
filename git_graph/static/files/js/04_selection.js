/* ---- files/04_selection.js ---- */
// ---- 左ペインの multi 選択 (Ctrl / Shift + クリック) に対するステージ / rm / 移動 / コミット ----
// ステージ用チェックボックスは廃止。ステージ状態はバッジで分かる。選択はこの multi に統一する。
selBar.hidden = !wipSelectionEnabled();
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
  stage.forEach(path => unstage.delete(path));
  return {stage_paths: [...stage].sort(), unstage_paths: [...unstage].sort()};
}

function checkedStagePaths() {
  // rm / rm --cached の対象 = 選んだパス (未追跡は別途弾く)
  return selectedActionPaths();
}

function updateSelBar() {
  const canEdit = !!wipSelectionEnabled();
  if (selCommitBtn) selCommitBtn.disabled = !canEdit;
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
  const ftmRm = document.getElementById("ftmRm");
  const ftmRmCached = document.getElementById("ftmRmCached");
  const ftmMove = document.getElementById("ftmMove");
  const ftmNewFile = document.getElementById("ftmNewFile");
  const ftmNewDir = document.getElementById("ftmNewDir");
  const ftmLog = document.getElementById("ftmLog");
  if (ftmAdd) ftmAdd.disabled = !(canEdit && plan.stage_paths.length);
  if (ftmReset) ftmReset.disabled = !(canEdit && plan.unstage_paths.length);
  if (ftmCheckout) ftmCheckout.disabled = !(canEdit && discardablePaths().length);
  if (ftmDelete) ftmDelete.disabled = !(canEdit && paths.length);
  if (ftmRm) ftmRm.disabled = !(canEdit && paths.length && paths.some(p => !isUntrackedEntry(p)));
  if (ftmRmCached) ftmRmCached.disabled = !(canEdit && paths.length && paths.some(p => !isUntrackedEntry(p)));
  if (ftmMove) ftmMove.disabled = !moveEnabled() || !paths.length;
  // 新規は、いまの右ペインのディレクトリ (または選んだフォルダ) に作る。ログは単一パスのとき
  if (ftmNewFile) ftmNewFile.disabled = !(canEdit && isWip);
  if (ftmNewDir) ftmNewDir.disabled = !(canEdit && isWip);
  // ログは単一パス、またはルート選択時 (リポジトリ全体)
  const onRoot = !!(selectedEntry && selectedEntry.isConnected && selectedEntry.classList.contains("root"));
  if (ftmLog) ftmLog.disabled = paths.length !== 1 && !onRoot;
}

function wipPanelChecks() {
  // 選んだパスをコミット画面のチェックとして渡す (選んだ staged/unstaged/untracked をオン)
  const out = {};
  const paths = new Set(selectedActionPaths());
  wipStatusFiles.forEach(f => {
    if (f.wip === "conflict") return;
    const on = paths.has(f.path) || [...paths].some(p => f.path.startsWith(p + "/"));
    out[f.wip + "\0" + f.path] = on;
  });
  return out;
}
if (selCommitBtn) selCommitBtn.onclick = () => {  // 選択を反映してコミット画面 (WIP のコミットフォーム) を開く
  if (!isWip || !wipSelectionEnabled() || !wipCommitPanel) return;
  wipCommitPanel.setChecks(wipPanelChecks());
  if (wipCommitView.hidden) openWipCommit();
  if (!wipCommitView.hidden) window.refreshFilesState({skipWipChanges: true});
};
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
    .finally(updateSelBar);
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
function doSelDelete() {  // 選択を削除。追跡中は git rm -f -r (undo 可)、未追跡はディスクから
  const paths = selectedActionPaths().sort(), n = paths.length;
  if (!n) return;
  const changed = paths.some(p => {
    if (isUntrackedEntry(p)) return false;
    const e = entryInfo[p] || {};
    return !!(e.xy || e.st) || wipFiles.some(f => f.path === p);
  });
  if (!confirm(t(changed ? "confirm_files_delete_changed" : "confirm_files_delete", {n: n}))) return;
  runSel("/api/files-delete", {paths: paths}, (r, wasEditing) => {
    let dir = current;
    while (dir && underAny(dir, paths)) dir = dir.includes("/") ? dir.slice(0, dir.lastIndexOf("/")) : "";
    return reloadAfterSel(dir, !!currentFile && underAny(currentFile, paths), wasEditing);
  });
}
function doSelRm(cached) {  // チェックしたものを git rm / git rm --cached。変更があるものは -f で実行する (確認文で変更が失われることを伝える)
  const paths = checkedStagePaths().sort(), n = paths.length;
  if (!n) return;
  const bad = paths.filter(isUntrackedEntry);
  if (bad.length) { setSelMsg(t("rm_untracked", {files: bad.slice(0, 3).join(", ")}), false); return; }
  const changed = paths.some(p => { const e = entryInfo[p] || {}; return !!(e.xy || e.st) || wipFiles.some(f => f.path === p); });
  if (!confirm(t(cached ? "confirm_rm_cached_selected" : changed ? "confirm_rm_selected_changed" : "confirm_rm_selected", {n: n}))) return;
  runSel("/api/rm", {paths: paths, cached: cached, force: changed, recursive: true}, (r, wasEditing) => {
    let dir = current;  // 表示中のディレクトリごと削除したときは、残っている親に移る
    while (!cached && dir && underAny(dir, paths)) dir = dir.includes("/") ? dir.slice(0, dir.lastIndexOf("/")) : "";
    return reloadAfterSel(dir, !cached && !!currentFile && underAny(currentFile, paths), wasEditing);
  });
}
function doRm(cached) {  // git rm / git rm --cached。変更のあるファイルは -f で実行する (確認文で変更が失われることを伝える)
  if (!currentFile || !CAN_EDIT) return;
  const path = currentFile, changed = !!(entryInfo[path] || {}).xy;
  const text = cached ? t("confirm_rm_cached_file", {path: path})
    : changed ? t("confirm_rm_file_changed", {path: path}) : t("confirm_rm_file", {path: path});
  if (!confirm(text)) return;
  fileRmBtn.disabled = fileRmCachedBtn.disabled = true;
  fetch("/api/rm", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({paths: [path], cached: cached, force: changed})})
    .then(r => r.ok ? r.json() : r.text().then(m => { throw new Error(m || r.status); }))
    .then(r => {
      entryInfo = {};  // 一覧を読み直す (ステージされた削除や、未追跡になったことを反映する)
      refreshUndoButtonsSafe();
      return loadTree(current, false).then(() => {
        if (cached) { updateDiffBtn(); setFileMsg(r.message, true); }
        else { clearFile(); showDir(); setFileMsg(r.message, true); }
      }).then(refreshWipCommitPanel);
    })
    .catch(e => setFileMsg(e.message, false))
    .finally(() => { fileRmBtn.disabled = fileRmCachedBtn.disabled = false; });
}
fileRmBtn.onclick = () => doRm(false);
fileRmCachedBtn.onclick = () => doRm(true);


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
  const path = row.dataset.path;
  if (path === undefined || path === null) return;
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
    if (current === path) { showLog(); return; }
    loadTree(path, true, {navOnly: true}).then(showLog);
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

(function bindFileTreeMenu() {
  const tips = {
    ftmAdd: "tip_git_add", ftmReset: "tip_git_reset", ftmCheckout: "tip_git_checkout_files",
    ftmDelete: "tip_files_delete", ftmRm: "tip_rm_selected", ftmRmCached: "tip_rm_cached_selected", ftmMove: "tip_sel_move",
    ftmNewFile: "tip_create_file", ftmNewDir: "tip_create_dir", ftmLog: "log"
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
  on("ftmRm", () => doSelRm(false));
  on("ftmRmCached", () => doSelRm(true));
  on("ftmMove", () => { if (typeof promptMoveSelection === "function") promptMoveSelection(); });
  on("ftmNewFile", contextCreateFile);
  on("ftmNewDir", contextCreateDir);
  on("ftmLog", doSelLog);
})();
