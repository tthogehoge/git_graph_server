// コマンドを入力してバックグラウンドで実行し、出力を表示する (その他メニューの「コマンド実行」)。
// 出力に現れた「パス:行番号」(コンパイラや make のエラー行) をリンクにして、クリックで
// ファイル表示 (作業ツリー = WIP) のその行へ飛べる。
// タブを増やして、タブごとに別々のコマンドを実行できる (タブごとに入力・出力・実行状態を持つ)。
// グラフ画面 (06_git_ops.js の showConsoleRun) とファイル表示 (07_boot.js の showOtherConsole) から、
// 各自のコンテナに入れて使う: container.innerHTML = ConsoleView.html(); ConsoleView.bind(container);
// ジョブ本体はサーバーの _jobs (/api/console-jobs) にあり、別 PC・別ブラウザからも同じ一覧を表示・停止できる。
// localStorage には「未実行の下書き」(id なし) だけ残す。ジョブ id を local に残すと、閉じたあとも
// 他端末で復活したり、サーバー一覧と二重になったりするため。
const ConsoleView = (function () {
  const TABS_KEY = "gitGraphConsoleTabs";
  let tabs = [];     // タブごとの状態: {key, cmd, id, offset, root, running, tail}
                     //   id: サーバー側のジョブ番号 (まだ実行していないなら null)
                     //   offset: そこまで受け取った出力のバイト数、root: 実行ディレクトリ
                     //   tail: 改行をまたいで受けた、まだ出していない末尾 (行の途中でリンクが切れないようにする)
  let activeKey = 0;  // 開いているタブ
  let uid = 0;        // タブの番号 (タブを消してもずれないように)
  let seq = 0;        // 表示を作り直したら古いポーリングを止める
  let bindGen = 0;    // bind の世代 (非同期の jobs 取得が古い bind に効かないようにする)
  let timer = null;
  let rootEl = null;
  let boundRoot = null;  // 前回 bind したコンテナ (再 bind 時にリスナーを外す)
  let onSubmit = null;
  let onClick = null;
  let jobsReady = Promise.resolve();  // bind 後、サーバーのジョブ一覧を反映し終えたら解決する

  function esc(s) {
    return String(s).replace(/[&<>\"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
  }

  function postJson(url, body) {
    return fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)})
      .then(r => r.ok ? r.json() : r.text().then(x => { throw new Error(x || r.status); }));
  }

  // 「パス:行番号」(オプションで :列番号 も続く)。相対パス・絶対パス・./ 始まりを受ける
  const FILELINE = /(\/?[\w.+@-]+(?:\/[\w.+@-]+)*):(\d+)(?::\d+)?/g;

  function isFileRef(path, before) {
    if (before.endsWith("/") || before.endsWith("://")) return false;  // URL (http://...) の中は飛ばない
    if (/^[\d.]+$/.test(path)) return false;  // 時刻 (12:30) やバージョン番号
    return true;
  }

  // 1 行を HTML にする。パスと行番号のところだけリンクにする (href も入れるので中クリックでも正しい先が出る)。
  // リポジトリの外の絶対パスなど、飛べないところはリンクにしない
  function lineHtml(line, rootDir) {
    let out = "", last = 0, m;
    FILELINE.lastIndex = 0;
    while ((m = FILELINE.exec(line))) {
      if (!isFileRef(m[1], line.slice(0, m.index))) continue;
      const url = fileUrl(rootDir, m[1], m[2]);
      if (!url) continue;
      out += esc(line.slice(last, m.index)) +
        '<a href="' + esc(url) + '" class="console-file" data-path="' + esc(m[1]) + '" data-line="' + m[2] + '">' + esc(m[0]) + "</a>";
      last = m.index + m[0].length;
    }
    return out + esc(line.slice(last));
  }

  function outHtml(text, rootDir) {
    return text.split("\n").map(line => lineHtml(line, rootDir)).join("\n");
  }

  function html() {
    return '<div id="consoleRun"><div id="consoleTabs" class="console-tabs"></div><div id="consolePanels"></div></div>';
  }

  function $(sel, root) { return root.querySelector(sel); }
  function byKey(key) { return tabs.find(tb => tb.key === key); }
  function panelEl(key) { return rootEl && rootEl.querySelector('.console-panel[data-key="' + key + '"]'); }
  function setStatus(panel, text) { $(".consoleStatus", panel).textContent = text; }

  function tabLabel(tb) {
    const s = (tb.cmd || "").split("\n")[0].trim();
    return s || t("console_new_tab");
  }

  // メインのコマンド (メニューバーの実行ボタンで動かす。ワークツリー設定 .git_graph.json に保存する)
  function mainCmd() {
    try {
      return String((window.WorktreePrefs && WorktreePrefs.get("main_command")) || "").trim();
    } catch (e) { return ""; }
  }

  function updateMainBtns() {
    if (!rootEl) return;
    const main = mainCmd();
    rootEl.querySelectorAll(".console-panel").forEach(panel => {
      const btn = $(".consoleMainBtn", panel);
      const on = !!main && $(".consoleCmd", panel).value.trim() === main;
      btn.classList.toggle("on", on);
      btn.title = t(on ? "tip_console_main_unset" : "tip_console_main");
    });
  }

  // メインのコマンドを設定 / 解除して、ワークツリー設定ファイルに保存する
  function setMainCmd(cmd, panel) {
    if (!window.WorktreePrefs || typeof WorktreePrefs.save !== "function") {
      setStatus(panel, t("console_prefs_error") + "WorktreePrefs");
      return;
    }
    WorktreePrefs.set("main_command", cmd);
    WorktreePrefs.save().then(() => updateMainBtns())
      .catch(e => setStatus(panel, t("console_prefs_error") + e.message));
  }

  function save() {
    // 入力中の下書きだけ残す (空タブは残さない。残すとジョブがあるときも空タブが毎回出てくる)
    // id 付きジョブはサーバーが正
    try {
      const drafts = tabs
        .filter(tb => !tb.id && !tb.running && String(tb.cmd || "").trim())
        .map(tb => ({cmd: String(tb.cmd || "").trim()}));
      localStorage.setItem(TABS_KEY, JSON.stringify(drafts));
    } catch (e) { /* 残らなくても動く */ }
  }

  // 入力のある下書きだけ復元する (空・ジョブ id は読まない)
  function loadDrafts() {
    try {
      let raw = localStorage.getItem(TABS_KEY);
      if (!raw) {
        raw = sessionStorage.getItem(TABS_KEY);
        if (raw) {
          try { localStorage.setItem(TABS_KEY, raw); } catch (e2) { /* 移行できなくても読む */ }
        }
      }
      const arr = JSON.parse(raw || "null");
      if (Array.isArray(arr) && arr.length) {
        return arr
          .filter(x => x && typeof x === "object" && String(x.cmd || "").trim())
          .map(x => ({cmd: String(x.cmd || "").trim()}));
      }
    } catch (e) { /* 残らなくても動く */ }
    return [];
  }

  // ファイル表示の URL。絶対パスなら実行ディレクトリ (root) から相対パスに直し、リポジトリの外なら null
  function fileUrl(rootDir, path, line) {
    let p = path;
    if (rootDir && p.startsWith(rootDir + "/")) p = p.slice(rootDir.length + 1);
    if (!p || p.startsWith("/")) return null;
    const dir = p.includes("/") ? p.slice(0, p.lastIndexOf("/")) : "";
    return "/files?" + new URLSearchParams({hash: "WIP", path: dir, file: p}).toString() + "#L" + line;
  }

  // 受け取った分を出す。行の途中で終わった分は、続きが来てから出す (flush: 終了時で、残りも出す)
  function append(tb, panel, text, flush) {
    let buf = tb.tail + text;
    tb.tail = "";
    if (!flush) {
      const nl = buf.lastIndexOf("\n");
      if (nl < 0) { tb.tail = buf; return; }
      tb.tail = buf.slice(nl + 1);
      buf = buf.slice(0, nl + 1);
    }
    if (!buf) return;
    const out = $(".consoleOut", panel);
    const atBottom = out.scrollTop + out.clientHeight >= out.scrollHeight - 20;
    out.insertAdjacentHTML("beforeend", outHtml(buf, tb.root));
    if (atBottom) out.scrollTop = out.scrollHeight;
  }

  function setRunning(panel, running, r) {
    $(".consoleStopBtn", panel).hidden = !running;
    $(".consoleStartBtn", panel).disabled = running;
    if (running) {
      setStatus(panel, t("console_running"));
    } else if (r) {
      const code = r.exit === null ? "?" : r.exit;
      setStatus(panel, t(code === 0 ? "console_exit_ok" : "console_exit", {code: String(code)}));
    }
  }

  function renderTabs() {
    const bar = $("#consoleTabs", rootEl);
    bar.innerHTML = tabs.map(tb =>
      '<span class="console-tab' + (tb.key === activeKey ? " active" : "") + (tb.running ? " running" : "") +
        '" data-key="' + tb.key + '">' +
        '<span class="console-tab-label">' + esc(tabLabel(tb)) + "</span>" +
        '<button type="button" class="console-tab-close" title="' + esc(t("console_close_tab")) + '">\u00d7</button>' +
      "</span>"
    ).join("") +
      '<button type="button" class="sbtn console-tab-add" title="' + esc(t("console_new_tab")) + '">+</button>';
  }

  // タブの入力・出力のまとまり。タブバーの切り替えで見せる隠すだけにして、出力やスクロール位置は保つ
  function makePanel(tb) {
    const div = document.createElement("div");
    div.className = "console-panel";
    div.dataset.key = tb.key;
    div.hidden = tb.key !== activeKey;
    div.innerHTML =
      '<form class="console-form">' +
      '<input type="text" class="consoleCmd" autocomplete="off" spellcheck="false" placeholder="' + esc(t("console_placeholder")) + '">' +
      '<button type="submit" class="sbtn consoleStartBtn">' + esc(t("console_start")) + "</button>" +
      '<button type="button" class="sbtn consoleStopBtn" hidden>' + esc(t("console_stop")) + "</button>" +
      '<button type="button" class="sbtn consoleMainBtn">' + esc(t("console_main")) + "</button>" +
      "</form>" +
      '<div class="meta consoleStatus"></div>' +
      '<pre class="console-out consoleOut"></pre>';
    $(".consoleCmd", div).value = tb.cmd;
    $(".consoleCmd", div).addEventListener("input", updateMainBtns);
    $("#consolePanels", rootEl).appendChild(div);
    return div;
  }

  function activate(key) {
    if (!byKey(key)) return;
    activeKey = key;
    tabs.forEach(tb => { const p = panelEl(tb.key); if (p) p.hidden = tb.key !== key; });
    renderTabs();
  }

  function addTab() {
    const tb = {key: ++uid, cmd: "", id: null, offset: 0, root: "", running: false, more: false, tail: ""};
    tabs.push(tb);
    makePanel(tb);
    activate(tb.key);
    save();
    $(".consoleCmd", panelEl(tb.key)).focus();
  }

  function closeTab(key) {
    const i = tabs.findIndex(tb => tb.key === key);
    if (i < 0) return;
    const tb = tabs[i];
    tb.closed = true;  // 起動要求中なら、応答が来た時点でそのジョブも外す
    // サーバー一覧からも外す (stop だけだと他ブラウザでタブが復活する)
    if (tb.id) postJson("/api/console-dismiss", {id: tb.id}).catch(() => {});
    const panel = panelEl(key);
    if (panel) panel.remove();
    tabs.splice(i, 1);
    if (!tabs.length) {  // 全部消したら空のタブを 1 枚残す
      addTab();
      return;
    }
    if (activeKey === key) activate(tabs[Math.max(0, i - 1)].key);
    else renderTabs();
    save();
  }

  function run(key) {
    const tb = byKey(key), panel = panelEl(key);
    if (!tb || !panel || tb.running) return;
    const text = $(".consoleCmd", panel).value.trim();
    if (!text) return;
    // 応答前に running を立てて、万一リスナーが二重でも二重起動しないようにする
    const oldId = tb.id;
    tb.id = null;  // 前のジョブの追跡をやめる
    tb.cmd = text;
    tb.running = true;
    tb.more = true;
    tb.tail = "";
    save();
    renderTabs();
    setRunning(panel, true, null);
    $(".consoleOut", panel).innerHTML = "";
    updateMainBtns();
    postJson("/api/console-run", {cmd: text, replace: oldId || 0}).then(r => {
      if (tb.closed) {  // 起動中にタブを閉じた
        postJson("/api/console-dismiss", {id: r.id}).catch(() => {});
        return;
      }
      if (!tb.running) return;
      tb.cmd = text;
      tb.id = r.id;
      tb.offset = 0;
      tb.root = r.root;
      save();
      startPolling();
    }).catch(e => {
      tb.id = oldId;  // 前のジョブはサーバーに残っているので、閉じたら外せるようにする
      if (tb.closed && oldId) postJson("/api/console-dismiss", {id: oldId}).catch(() => {});
      tb.running = false;
      tb.more = false;
      save();
      renderTabs();
      const p = panelEl(key);
      if (p) {
        setRunning(p, false, null);
        setStatus(p, t("console_start_error") + e.message);
      }
      updateMainBtns();
    });
  }

  // 実行中のタブの出力を追いかける。実行中のあいだ 0.4 秒ごとに取りに来る (サーバーは出力を溜めるだけ)。
  // 見えていないタブも同じ間隔で取りに来るので、タブを切り替えても出力は流れ続ける
  function pollOnce(mySeq) {
    // 画面を離れているときもジョブを追い、localStorage の id を保つ。
    // 戻って bind したときは offset=0 から読み直し、more が続く限り取り切る。
    if (seq !== mySeq) return;
    const jobs = tabs.filter(tb => tb.id);
    if (!jobs.length) return;
    let left = jobs.length;
    const next = () => {
      if (--left > 0) return;
      // 実行中、または出力チャンクが続いているあいだは続ける (終了後に開き直したとき途中で止まらない)
      if (seq === mySeq && tabs.some(tb => tb.id && (tb.running || tb.more))) {
        timer = setTimeout(() => pollOnce(mySeq), rootEl && rootEl.isConnected ? 400 : 800);
      }
    };
    jobs.forEach(tb => {
      const id = tb.id;
      fetch("/api/console-output?" + new URLSearchParams({id: String(id), offset: String(tb.offset)}))
        .then(r => r.ok ? r.json() : r.text().then(x => { throw new Error(x || r.status); }))
        .then(r => {
          if (seq !== mySeq) return;
          if (tb.id !== id) { next(); return; }  // 再実行した。前のジョブの応答は捨てる
          tb.offset = r.offset;
          tb.more = !!r.more;
          const wasRunning = tb.running;
          tb.running = !!r.running;
          const panel = panelEl(tb.key);
          const visible = panel && rootEl && rootEl.isConnected;
          if (visible) {
            if (r.text) append(tb, panel, r.text, !r.running && !r.more);
            setRunning(panel, r.running, r);
          }
          if (wasRunning !== tb.running) {
            renderTabs();
            save();  // 終了を残す (画面外で終わっても id を落とさない)
            if (wasRunning && !tb.running) {
              const code = r.exit === null ? "?" : String(r.exit);
              const message = t("console_completed", {cmd: tb.cmd, code: code});
              window.setStatus(message, r.exit === 0 ? "success" : "error", false, {
                persistent: true,
                actionLabel: t("console_view_result"),
                onAction: () => openJob(tb.id),
              });
            }
          }
          next();
        })
        .catch(e => {
          if (seq !== mySeq) return;
          if (tb.id !== id) { next(); return; }
          // 画面外の一時的な失敗では id を捨てない (戻ったときに再取得できるようにする)
          if (!(rootEl && rootEl.isConnected)) { next(); return; }
          tb.id = null;
          tb.more = false;
          if (tb.running) { tb.running = false; renderTabs(); }
          save();
          const panel = panelEl(tb.key);
          if (panel) { setRunning(panel, false, null); setStatus(panel, t("console_follow_error") + e.message); }
          next();
        });
    });
  }

  function startPolling() {
    clearTimeout(timer);
    pollOnce(++seq);
  }

  // パネルを作り直して描画する
  function remountTabs(preferId, preferKey) {
    const panels = $("#consolePanels", rootEl);
    if (panels) panels.innerHTML = "";
    if (preferId != null) {
      const keep = tabs.find(tb => Number(tb.id) === Number(preferId));
      if (keep) activeKey = keep.key;
    } else if (preferKey != null && byKey(preferKey)) {
      activeKey = preferKey;
    } else if (!byKey(activeKey)) {
      activeKey = tabs[tabs.length - 1].key;
    }
    tabs.forEach(tb => {
      makePanel(tb);
      if (tb.running) {
        const p = panelEl(tb.key);
        if (p) setRunning(p, true, null);
      }
    });
    renderTabs();
    updateMainBtns();
    save();
    if (tabs.some(tb => tb.id || tb.running)) startPolling();
  }

  // サーバーのジョブ一覧を正としてタブを組み直す。
  // - ジョブは id ごとに最大 1 タブ
  // - 起動直後 (id 未取得) のタブは残し、同じ cmd の新規ジョブに結びつける
  // - 下書きはサーバーに同じ cmd のジョブがある場合は捨てて二重表示を防ぐ
  function applyServerJobs(jobs) {
    if (!rootEl || !rootEl.isConnected) return;
    const list = Array.isArray(jobs) ? jobs : [];
    const prevActiveId = (byKey(activeKey) || {}).id || null;
    const prevActiveKey = activeKey;
    const byId = new Map();
    tabs.forEach(tb => { if (tb.id) byId.set(Number(tb.id), tb); });
    const pending = tabs.filter(tb => !tb.id && tb.running);  // 起動要求中
    const next = [];
    const seen = new Set();

    list.forEach(sj => {
      const id = Number(sj.id);
      if (!id || seen.has(id)) return;
      seen.add(id);
      let tb = byId.get(id);
      if (!tb) {
        // 起動直後タブに同じコマンドがあれば、それをこのジョブに昇格 (二重タブ防止)
        const cmd = String(sj.cmd || "");
        const pi = pending.findIndex(p => String(p.cmd || "") === cmd);
        if (pi >= 0) {
          tb = pending.splice(pi, 1)[0];
          tb.id = id;
        }
      }
      if (tb) {
        tb.cmd = String(sj.cmd || tb.cmd || "");
        tb.root = String(sj.root || tb.root || "");
        tb.running = !!sj.running;
        // 既存タブは offset を維持 (毎回 0 に戻すと出力の取り直しでチラつく)
        if (tb.offset == null) tb.offset = 0;
        tb.more = true;
        next.push(tb);
      } else {
        next.push({
          key: ++uid, cmd: String(sj.cmd || ""), id: id, root: String(sj.root || ""),
          offset: 0, running: !!sj.running, more: true, tail: "",
        });
      }
    });

    // まだ id が付いていない起動中タブ
    pending.forEach(p => next.push(p));

    // 下書き: 空は捨てる。サーバーに同じ cmd のジョブがあるものも捨てる
    const serverCmds = new Set(list.map(j => String(j.cmd || "").trim()).filter(Boolean));
    const drafts = tabs.filter(tb => !tb.id && !tb.running);
    drafts.forEach(d => {
      const c = String(d.cmd || "").trim();
      if (!c || serverCmds.has(c)) return;
      next.push(d);
    });

    // 空タブは「何も無いとき」だけ 1 枚。ジョブや下書きがあるのに足さない
    if (!next.length) {
      next.push({key: ++uid, cmd: "", id: null, offset: 0, root: "", running: false, more: false, tail: ""});
    }
    tabs = next;
    remountTabs(prevActiveId, prevActiveKey);
  }

  // 表示を結び付ける。下書きを先に出し、サーバーのジョブ一覧で組み直す
  function bind(root) {
    // root はページの本文コンテナ (画面を切り替えても本体は残る)。コンソール自身のルートを使って、
    // 別の画面を出しているあいだは「離れている」と判定できるようにする
    // 同じコンテナに何度も bind されると submit/click が積み重なり、1回の実行で二重起動するので外す
    if (boundRoot && onSubmit) {
      boundRoot.removeEventListener("submit", onSubmit);
      boundRoot.removeEventListener("click", onClick);
    }
    const myGen = ++bindGen;
    rootEl = $("#consoleRun", root) || root;
    const bar = $("#consoleTabs", root), panels = $("#consolePanels", root);
    bar.innerHTML = "";
    panels.innerHTML = "";
    // 下書きのみ (ジョブ id は local から復元しない)
    const draftSrc = loadDrafts();
    tabs = (draftSrc.length ? draftSrc : [{cmd: ""}]).map(x => ({
      key: ++uid, cmd: String(x.cmd || ""), id: null, root: "",
      offset: 0, running: false, more: false, tail: "",
    }));
    activeKey = tabs[tabs.length - 1].key;
    tabs.forEach(makePanel);
    renderTabs();
    updateMainBtns();
    onSubmit = function (ev) {
      const form = ev.target.closest("form.console-form");
      if (!form || !root.contains(form)) return;
      ev.preventDefault();
      run(Number(form.closest(".console-panel").dataset.key));
    };
    onClick = function (ev) {
      const tab = ev.target.closest(".console-tab");
      if (tab && root.contains(tab)) {
        if (ev.target.closest(".console-tab-close")) closeTab(Number(tab.dataset.key));
        else activate(Number(tab.dataset.key));
        return;
      }
      if (ev.target.closest(".console-tab-add")) addTab();
      const stopBtn = ev.target.closest(".consoleStopBtn");
      if (stopBtn && root.contains(stopBtn)) {
        const panel = stopBtn.closest(".console-panel");
        const tb = byKey(Number(panel.dataset.key));
        if (tb && tb.id) {
          postJson("/api/console-stop", {id: tb.id}).catch(() => {});
        }
        return;
      }
      const mainBtn = ev.target.closest(".consoleMainBtn");
      if (mainBtn && root.contains(mainBtn)) {
        const panel = mainBtn.closest(".console-panel");
        const cmd = $(".consoleCmd", panel).value.trim();
        if (cmd) setMainCmd(mainCmd() === cmd ? "" : cmd, panel);
      }
    };
    root.addEventListener("submit", onSubmit);
    root.addEventListener("click", onClick);
    boundRoot = root;
    jobsReady = fetch("/api/console-jobs")
      .then(r => r.ok ? r.json() : r.text().then(x => { throw new Error(x || r.status); }))
      .then(data => {
        if (myGen !== bindGen) return;
        applyServerJobs(data.jobs || []);
      })
      .catch(() => { /* 取れなければ下書きのまま */ });
  }

  // メインのコマンドを実行する (メニューバーの実行ボタン)。同じコマンドのタブがあればそこでやり直し、
  // 無ければ新しいタブで動かす。実行中ならそのタブを出すだけ。メインが未設定なら何もしない
  function runMain() {
    const main = mainCmd();
    if (!main || !rootEl || !rootEl.isConnected) return false;
    // 一覧の反映前に探すと同じコマンドのタブが見つからず、実行のたびにタブが増えるので待つ
    const gen = bindGen;
    jobsReady.then(() => { if (gen === bindGen && rootEl.isConnected) runInTab(main); });
    return true;
  }

  function runInTab(main) {
    const tb = tabs.find(t2 => t2.cmd === main);
    if (tb) {
      activate(tb.key);
      if (!tb.running) run(tb.key);
      return;
    }
    addTab();
    const added = tabs[tabs.length - 1];
    $(".consoleCmd", panelEl(added.key)).value = main;
    updateMainBtns();
    run(added.key);
  }

  function openJob(id) {
    if (typeof window.showOtherConsole === "function") window.showOtherConsole();
    else if (typeof window.showConsoleRun === "function") window.showConsoleRun();
    const tb = tabs.find(item => Number(item.id) === Number(id));
    if (!tb) return;
    activate(tb.key);
    const panel = panelEl(tb.key);
    if (panel) {
      const out = $(".consoleOut", panel);
      out.scrollTop = out.scrollHeight;
    }
  }

  return {html: html, bind: bind, runMain: runMain, openJob: openJob};
})();
