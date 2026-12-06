// 左ペイン (/diff は #side、/files は #tree) の幅をドラッグで変える。メニューバーの #sidePaneBtn で開閉もできる。
// 幅は localStorage に残し、別のページへ移っても (差分 <-> ファイル表示 など) 保つ。
// ダブルクリックで初期の幅に戻す。ハンドルにフォーカスして ←/→ キーでも変えられる。
// 閉じているかどうかも localStorage に残し、別のページへ移っても保つ (CSS は menubar.css の body.side-collapsed)。
(function () {
  const pane = document.getElementById("side") || document.getElementById("tree");
  const bar = document.getElementById("sideSplitter");
  if (!pane || !bar) return;
  const KEY = "git-graph-side-width";
  const MIN_PANE = 160;  // 左ペインの最小幅
  const MIN_MAIN = 240;  // 右側 (本文) に最低限残す幅
  const STEP = 16;       // キー操作 1 回の変化量
  let dragging = false;

  function clamp(width) {
    return Math.max(MIN_PANE, Math.min(Math.max(MIN_PANE, window.innerWidth - MIN_MAIN), width));
  }
  function apply(width) { pane.style.width = clamp(width) + "px"; }
  function save() {
    try { localStorage.setItem(KEY, String(Math.round(pane.getBoundingClientRect().width))); } catch (e) { /* 保存できなくても動作には影響しない */ }
  }
  function reset() {
    pane.style.width = "";
    try { localStorage.removeItem(KEY); } catch (e) { /* 同上 */ }
  }

  try {
    const saved = parseInt(localStorage.getItem(KEY), 10);
    if (saved > 0) apply(saved);
  } catch (e) { /* 保存済みの幅が読めなければ初期の幅のまま */ }

  bar.addEventListener("pointerdown", ev => {
    dragging = true;
    bar.setPointerCapture(ev.pointerId);
    document.body.classList.add("resizing");
    ev.preventDefault();
  });
  bar.addEventListener("pointermove", ev => {
    if (!dragging) return;
    apply(ev.clientX - pane.getBoundingClientRect().left);
  });
  function stop() {
    if (dragging) save();
    dragging = false;
    document.body.classList.remove("resizing");
  }
  bar.addEventListener("pointerup", stop);
  bar.addEventListener("pointercancel", stop);
  bar.addEventListener("dblclick", reset);
  bar.addEventListener("keydown", ev => {
    if (ev.key !== "ArrowLeft" && ev.key !== "ArrowRight") return;
    ev.preventDefault();
    apply(pane.getBoundingClientRect().width + (ev.key === "ArrowRight" ? STEP : -STEP));
    save();
  });
  // ---- 左ペインの開閉 (メニューバーのボタン)。畳んだ幅は保ち、開き直すと元の幅で出る ----
  // 狭い画面ではオーバーレイの引き出しにし、既定は閉じる。背景タップ / Esc / 項目選択で閉じる。
  const COLLAPSE_KEY = "git-graph-side-collapsed";
  const COLLAPSE_KEY_NARROW = "git-graph-side-collapsed-narrow";
  const NARROW = "(max-width: 700px)";
  const toggle = document.getElementById("sidePaneBtn");
  function narrow() {
    return window.matchMedia(NARROW).matches;
  }
  function collapseKey() {
    return narrow() ? COLLAPSE_KEY_NARROW : COLLAPSE_KEY;
  }
  // 背景 (狭い画面用)。menubar.css で表示を切り替える
  let backdrop = document.getElementById("sideBackdrop");
  if (!backdrop) {
    backdrop = document.createElement("button");
    backdrop.id = "sideBackdrop";
    backdrop.type = "button";
    backdrop.setAttribute("aria-label", toggle ? (toggle.getAttribute("aria-label") || "side") : "side");
    backdrop.tabIndex = -1;
    document.body.appendChild(backdrop);
  }
  function setCollapsed(on, remember) {
    document.body.classList.toggle("side-collapsed", on);
    if (toggle) toggle.setAttribute("aria-pressed", on ? "false" : "true");  // pressed = 左ペインが開いている
    if (on) {  // 畳むペインの中にフォーカスがあると、キー操作の行き先が無くなる。本文へ移す
      const main = document.getElementById("main");
      if (main && pane.contains(document.activeElement)) { main.setAttribute("tabindex", "-1"); main.focus({preventScroll: true}); }
    } else if (pane.style.width && !narrow()) {
      apply(parseFloat(pane.style.width));  // 閉じている間にウィンドウが狭くなっていても、本文が潰れないようにする
    }
    if (!remember) return;
    try {
      const key = collapseKey();
      if (on) localStorage.setItem(key, "1");
      else localStorage.setItem(key, "0");
    } catch (e) { /* 保存できなくても動作には影響しない */ }
  }
  function loadCollapsed() {
    try {
      if (narrow()) {
        // 狭い画面: 未設定または "1" なら閉じる (本文を優先)
        const v = localStorage.getItem(COLLAPSE_KEY_NARROW);
        setCollapsed(v === null || v === "1", false);
      } else {
        setCollapsed(localStorage.getItem(COLLAPSE_KEY) === "1", false);
      }
    } catch (e) {
      if (narrow()) setCollapsed(true, false);
    }
  }
  loadCollapsed();
  if (toggle) toggle.addEventListener("click", () => setCollapsed(!document.body.classList.contains("side-collapsed"), true));
  backdrop.addEventListener("click", () => setCollapsed(true, true));
  document.addEventListener("keydown", ev => {
    if (ev.key !== "Escape") return;
    if (!narrow() || document.body.classList.contains("side-collapsed")) return;
    setCollapsed(true, true);
    ev.preventDefault();
  });
  // 狭い画面: ファイルや差分の項目を選んだら引き出しを閉じる (twisty だけのクリックは除く)
  pane.addEventListener("click", ev => {
    if (!narrow() || document.body.classList.contains("side-collapsed")) return;
    if (ev.target.closest(".twisty")) return;
    if (ev.target.closest("a[href], .entry, #side > a, tr.frow, tr.dir-log-row")) {
      setCollapsed(true, true);
    }
  });
  window.addEventListener("resize", () => {  // ウィンドウが狭くなったとき、本文が潰れないようにする
    if (pane.style.width && !narrow()) apply(parseFloat(pane.style.width));
  });
  // 幅の境をまたいだとき、その画面向けの開閉状態を読み直す
  try {
    window.matchMedia(NARROW).addEventListener("change", () => loadCollapsed());
  } catch (e) { /* 古い環境では resize に任せる */ }
})();
