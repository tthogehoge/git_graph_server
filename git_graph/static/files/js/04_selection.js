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
  const plan = stagePlan(), n = new Set(plan.stage_paths.concat(plan.unstage_paths)).size;
  const rmCount = checkedStagePaths().length;
  selAddBtn.disabled = !n;
  selRmBtn.disabled = selRmCachedBtn.disabled = !rmCount;
  selMoveBtn.disabled = !moveEnabled();  // 対象が無いときは、押すと案内を出す
  selCommitBtn.disabled = !wipSelectionEnabled();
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
selCommitBtn.onclick = () => {  // 選択を反映してコミット画面 (WIP のコミットフォーム) を開く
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
  selAddBtn.disabled = selRmBtn.disabled = selRmCachedBtn.disabled = true;
  setSelMsg(t("wip_execute"), true);
  fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)})
    .then(r => r.ok ? r.json() : r.text().then(m => { throw new Error(m || r.status); }))
    .then(r => { stageOverrides.clear(); stageDirty = false; setSelMsg(r.message, true); return onDone(r, wasEditing); })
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
selAddBtn.onclick = () => {
  const plan = stagePlan();
  if (plan.stage_paths.length || plan.unstage_paths.length)
    runSel("/api/stage", plan, (r, wasEditing) => reloadAfterSel(current, false, wasEditing));
};
function underAny(path, dirs) { return dirs.some(d => path === d || path.startsWith(d + "/")); }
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
selRmBtn.onclick = () => doSelRm(false);
selRmCachedBtn.onclick = () => doSelRm(true);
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
