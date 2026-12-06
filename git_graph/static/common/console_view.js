// コマンドを入力してバックグラウンドで実行し、出力を表示する (その他メニューの「コマンド実行」)。
// 出力に現れた「パス:行番号」(コンパイラや make のエラー行) をリンクにして、クリックで
// ファイル表示 (作業ツリー = WIP) のその行へ飛べる。
// グラフ画面 (06_git_ops.js の showConsoleRun) とファイル表示 (07_boot.js の showOtherConsole) から、
// 各自のコンテナに入れて使う: container.innerHTML = ConsoleView.html(); ConsoleView.bind(container);
// 実行中のコマンドはサーバー側にあり、ジョブ番号をタブの sessionStorage に残すので、
// 画面を切り替えたり再読み込みしたりしても、開き直せばその続き (最後の実行の出力) を表示する。
const ConsoleView = (function () {
  const JOB_KEY = "gitGraphConsoleJob";
  let cur = null;         // {id, offset, root}: 表示しているジョブ・受け取ったまでのバイト数・実行ディレクトリ
  let pendingTail = "";   // 改行をまたいで受けた、まだ出していない末尾 (行の途中でリンクが切れないようにする)
  let seq = 0;            // 表示を作り直したら古いポーリングを止める
  let timer = null;

  function esc(s) {
    return String(s).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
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

  // 1 行を HTML にする。パスと行番号のところだけリンクにする
  function lineHtml(line) {
    let out = "", last = 0, m;
    FILELINE.lastIndex = 0;
    while ((m = FILELINE.exec(line))) {
      if (!isFileRef(m[1], line.slice(0, m.index))) continue;
      out += esc(line.slice(last, m.index)) +
        '<a href="#" class="console-file" data-path="' + esc(m[1]) + '" data-line="' + m[2] + '">' + esc(m[0]) + "</a>";
      last = m.index + m[0].length;
    }
    return out + esc(line.slice(last));
  }

  function outHtml(text) {
    return text.split("\n").map(lineHtml).join("\n");
  }

  function html() {
    return '<div id="consoleRun">' +
      '<form id="consoleForm" class="console-form">' +
      '<input type="text" id="consoleCmd" autocomplete="off" spellcheck="false" placeholder="' + esc(t("console_placeholder")) + '">' +
      '<button type="submit" class="sbtn" id="consoleStartBtn">' + esc(t("console_start")) + "</button>" +
      '<button type="button" class="sbtn" id="consoleStopBtn" hidden>' + esc(t("console_stop")) + "</button>" +
      "</form>" +
      '<div class="meta" id="consoleStatus"></div>' +
      '<pre id="consoleOut" class="console-out"></pre>' +
      "</div>";
  }

  function $(sel, root) { return root.querySelector(sel); }
  function setStatus(root, text) { $("#consoleStatus", root).textContent = text; }
  function outEl(root) { return $("#consoleOut", root); }

  function save() {
    try { sessionStorage.setItem(JOB_KEY, JSON.stringify(cur)); } catch (e) { /* 残らなくても動く */ }
  }

  // ファイル表示の URL。絶対パスなら実行ディレクトリ (root) から相対パスに直し、リポジトリの外なら null
  function fileUrl(path, line) {
    const rootDir = cur && cur.root;
    let p = path;
    if (rootDir && p.startsWith(rootDir + "/")) p = p.slice(rootDir.length + 1);
    if (!p || p.startsWith("/")) return null;
    const dir = p.includes("/") ? p.slice(0, p.lastIndexOf("/")) : "";
    return "/files?" + new URLSearchParams({hash: "WIP", path: dir, file: p}).toString() + "#L" + line;
  }

  // 受け取った分を出す。行の途中で終わった分は、続きが来てから出す (flush: 終了時で、残りも出す)
  function append(root, text, flush) {
    let buf = pendingTail + text;
    pendingTail = "";
    if (!flush) {
      const nl = buf.lastIndexOf("\n");
      if (nl < 0) { pendingTail = buf; return; }
      pendingTail = buf.slice(nl + 1);
      buf = buf.slice(0, nl + 1);
    }
    if (!buf) return;
    const out = outEl(root);
    const atBottom = out.scrollTop + out.clientHeight >= out.scrollHeight - 20;
    out.insertAdjacentHTML("beforeend", outHtml(buf));
    if (atBottom) out.scrollTop = out.scrollHeight;
  }

  function setRunning(root, running, r) {
    $("#consoleStopBtn", root).hidden = !running;
    $("#consoleStartBtn", root).disabled = running;
    if (running) {
      setStatus(root, t("console_running"));
    } else if (r) {
      const code = r.exit === null ? "?" : r.exit;
      setStatus(root, t(code === 0 ? "console_exit_ok" : "console_exit", {code: String(code)}));
    }
  }

  // 出力を追いかける。実行中のあいだ 0.4 秒ごとに取りに来る (サーバーは出力を溜めるだけ)
  function poll(root, mySeq) {
    if (seq !== mySeq || !root.isConnected || !outEl(root) || !cur) return;
    fetch("/api/console-output?" + new URLSearchParams({id: String(cur.id), offset: String(cur.offset)}))
      .then(r => r.ok ? r.json() : r.text().then(x => { throw new Error(x || r.status); }))
      .then(r => {
        if (seq !== mySeq || !root.isConnected || !outEl(root)) return;
        cur.offset = r.offset;
        save();
        if (r.text) append(root, r.text, !r.running);
        setRunning(root, r.running, r);
        if (r.running) timer = setTimeout(() => poll(root, mySeq), 400);
      })
      .catch(e => {
        if (seq !== mySeq || !root.isConnected) return;
        cur = null;
        save();
        setRunning(root, false, null);
        setStatus(root, t("console_follow_error") + e.message);
      });
  }

  function startPolling(root) {
    clearTimeout(timer);
    poll(root, ++seq);
  }

  // 表示を結び付ける。前回の実行 (実行中ならその続き、終わっていれば出力全体) を表示する
  function bind(root) {
    if (!cur) {
      try { cur = JSON.parse(sessionStorage.getItem(JOB_KEY) || "null"); } catch (e) { cur = null; }
    }
    pendingTail = "";
    if (cur) {
      cur.offset = 0;  // 開き直したら、前回の出力を先頭から出す (実行中でも重複は出ない)
      save();
    }
    const form = $("#consoleForm", root), cmd = $("#consoleCmd", root);
    form.addEventListener("submit", ev => {
      ev.preventDefault();
      if ($("#consoleStartBtn", root).disabled) return;
      const text = cmd.value.trim();
      if (!text) return;
      postJson("/api/console-run", {cmd: text}).then(r => {
        cur = {id: r.id, offset: 0, root: r.root};
        save();
        pendingTail = "";
        outEl(root).innerHTML = "";
        startPolling(root);
      }).catch(e => setStatus(root, t("console_start_error") + e.message));
    });
    $("#consoleStopBtn", root).addEventListener("click", () => {
      if (!cur) return;
      postJson("/api/console-stop", {id: cur.id}).catch(() => {});
    });
    root.addEventListener("click", ev => {
      const a = ev.target.closest("a.console-file");
      if (!a || !root.contains(a)) return;
      ev.preventDefault();
      const url = fileUrl(a.dataset.path, a.dataset.line);
      if (url) location.href = url;
    });
    if (cur) startPolling(root);  // 古いジョブは掃除済みかもしれない。そのときはエラーを出して止まる
  }

  return {html: html, bind: bind};
})();
