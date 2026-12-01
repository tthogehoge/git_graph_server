// 左ペイン / 右ペインの右クリックメニュー (git add / git reset / git checkout / 削除 / 移動 / 新規ファイル / 新規フォルダ / ログ) を、
// 実サーバーと実際の /files ページのスクリプト (jsdom で実行) で、いろいろなステージの状態のファイルに対して通しで確かめる。
// 実行: GG_BASE=http://127.0.0.1:ポート GG_REPO=リポジトリ node tests/file_menu_ui_behavior.js (jsdom が require できること。サーバーは --lang en --allow-write で起動済み)。
// tests/test_file_menu_ui.py から呼ぶ (リポジトリの状態も、そちらで作る)。失敗は終了コード 1 と標準エラーへ。
const {JSDOM} = require("jsdom");
const {execFileSync} = require("child_process");
const fs = require("fs"), path = require("path");
const BASE = process.env.GG_BASE, REPO = process.env.GG_REPO;
const sh = (...a) => execFileSync("git", ["-C", REPO, ...a], {encoding: "utf8"});
const ex = p => fs.existsSync(path.join(REPO, p));
const read = p => fs.readFileSync(path.join(REPO, p), "utf8");
const sleep = ms => new Promise(r => setTimeout(r, ms));
const failures = [];
const check = (cond, msg) => { if (!cond) failures.push(msg); };

(async () => {
  const dom = await JSDOM.fromURL(BASE + "/files?hash=WIP", {
    runScripts: "dangerously", resources: "usable", pretendToBeVisual: true,
    beforeParse(w) {
      w.netErrors = [];
      w.fetch = (u, o = {}) => {
        // jsdom の AbortSignal は Node fetch が受け取れないので、abort を Node 側へ橋渡しする。
        let options = o;
        if (o.signal && !(o.signal instanceof AbortSignal)) {
          const controller = new AbortController();
          if (o.signal.aborted) controller.abort(o.signal.reason);
          else o.signal.addEventListener("abort", () => controller.abort(o.signal.reason), {once: true});
          options = Object.assign({}, o, {signal: controller.signal});
        }
        return fetch(new URL(u, BASE), options).then(r => { if (!r.ok) r.clone().text().then(m => w.netErrors.push(r.status + " " + String(u).slice(0, 60) + " " + m.slice(0, 120))); return r; },
                                                     e => { w.netErrors.push("fetch failed " + String(u).slice(0, 60) + " " + e); throw e; });
      };
      const rect = {left: 0, right: 0, top: 0, bottom: 0, width: 0, height: 0, x: 0, y: 0};  // jsdom に無い、レイアウトの API を空の値で補う
      w.Range.prototype.getClientRects = () => []; w.Range.prototype.getBoundingClientRect = () => rect;
      w.Element.prototype.getClientRects = () => []; w.document.elementFromPoint = () => null; w.Element.prototype.scrollIntoView = () => {};
      w.scrollTo = () => {};
    },
  });
  const w = dom.window, d = w.document, $ = id => d.getElementById(id);
  const g = expr => w.eval(expr);  // ページの let の変数は window に出ないので、ページの中で評価して読む
  const confirms = [];
  let confirmAnswer = true;
  w.confirm = m => { confirms.push(m); return confirmAnswer; };
  const realFetch = w.fetch;
  w.delayRules = [];  // {test: URL -> 真偽, ms, once}: 当たる通信の応答を遅らせる (応答の順番が入れ替わる競合を、決定的に起こす)。once なら、1 回だけ
  w.fetch = (u, o) => {
    const i = w.delayRules.findIndex(r => r.test(String(u)));
    if (i < 0) return realFetch(u, o);
    const rule = w.delayRules[i];
    if (rule.once) w.delayRules.splice(i, 1);
    return sleep(rule.ms).then(() => realFetch(u, o));
  };
  const toasts = () => [...d.querySelectorAll("#statusToasts .status-toast")].map(e => e.className.replace("status-toast", "").trim() + ":" + e.dataset.message).join(" | ");
  async function until(cond, what) {
    for (let i = 0; i < 400; i++) { try { if (cond()) return true; } catch (e) { /* まだ準備中 */ } await sleep(20); }
    let state = "";
    try { state = JSON.stringify({current: g("current"), currentFile: g("currentFile"), dirLogOn: g("dirLogOn"), sideMode: g("sideMode"), selected: g("selectedActionPaths()"), content: $("content").textContent.replace(/\s+/g, " ").slice(0, 110), netErrors: w.netErrors}); } catch (e) { /* 状態は取れなくてもよい */ }
    failures.push("待ちきれませんでした: " + what + " " + state);
    return false;
  }
  const side = p => [...d.querySelectorAll("#list .entry")].find(e => e.dataset.path === p) || null;
  const right = p => d.querySelector('#content tr.dir-log-row[data-path="' + p + '"]');
  const click = (el, init) => el.dispatchEvent(new w.MouseEvent("click", Object.assign({bubbles: true, cancelable: true}, init)));
  const rightClick = el => { const ev = new w.MouseEvent("contextmenu", {bubbles: true, cancelable: true, clientX: 20, clientY: 20}); el.dispatchEvent(ev); return ev; };
  const menuOpen = () => !$("fileTreeMenu").hidden;
  const KEYS = {add: "ftmAdd", reset: "ftmReset", checkout: "ftmCheckout", delete: "ftmDelete", move: "ftmMove", newFile: "ftmNewFile", newDir: "ftmNewDir", log: "ftmLog"};
  const menu = () => Object.keys(KEYS).filter(k => !$(KEYS[k]).disabled).join(",");  // 押せる項目
  const pick = k => $(KEYS[k]).click();
  const closeMenu = () => { if (menuOpen()) d.dispatchEvent(new w.KeyboardEvent("keydown", {key: "Escape", bubbles: true})); };
  const status = () => sh("status", "--porcelain").split("\n").filter(Boolean).sort().join(" | ");
  const wipHas = (p, kind) => g("wipStatusFiles.some(f => f.path === " + JSON.stringify(p) + " && f.wip === " + JSON.stringify(kind) + ")");
  const selected = () => g("selectedActionPaths()").join();
  async function dialogSubmit(values) {  // 開いたダイアログの入力欄 (チェックボックスも) に入れて送信する。ダイアログを開いた直後の入力を返す
    if (!await until(() => $("dlg"), "ダイアログが開く")) throw new Error("no dialog");
    const initial = {title: $("dlg").textContent.replace(/\s+/g, " ").slice(0, 400)};
    Object.keys(values).forEach(name => {
      const el = $("dlg").querySelector("input[name=" + name + "]");
      initial[name] = el ? (el.type === "checkbox" ? el.checked : el.value) : null;
      if (el) { if (el.type === "checkbox") el.checked = !!values[name]; else el.value = values[name]; }
    });
    $("dlg").dispatchEvent(new w.Event("submit", {cancelable: true}));
    return initial;
  }
  // 右クリックして、押せる項目を返す。選択はそのまま (ctrl は渡さない)
  const menuOn = el => { closeMenu(); rightClick(el); return menu(); };
  const settle = async () => { await sleep(350); };  // 読み直し (左のツリー・変更の一覧) が終わるのを待つ

  await until(() => typeof w.loadFile === "function" && g("dirEntries") && side("a.txt") && $("content").textContent.includes("a.txt") && g("wipStatusFiles.length") > 0, "最初の左のツリーと右ペインの一覧");
  await sleep(300);

  // ---- 1. ステージの状態ごとの、押せる項目 ----
  check(menuOn(side("a.txt")) === "add,checkout,delete,move,newFile,newDir,log", "未ステージ (a.txt): add / checkout が押せて、reset は押せない: " + menu());
  check(selected() === "a.txt", "右クリックした行が、操作の対象になる");
  check(menuOn(side("b.txt")) === "reset,checkout,delete,move,newFile,newDir,log", "ステージ済み (b.txt): reset / checkout が押せて、add は押せない: " + menu());
  check(menuOn(side("c.txt")) === "add,reset,checkout,delete,move,newFile,newDir,log", "ステージ済みと未ステージの両方 (c.txt): add も reset も押せる: " + menu());
  check(menuOn(side("d.txt")) === "delete,move,newFile,newDir,log", "変更なし (d.txt): add / reset / checkout は押せない: " + menu());
  check(menuOn(side("new.txt")) === "add,checkout,delete,move,newFile,newDir,log", "未追跡 (new.txt): add が押せる: " + menu());
  check(menuOn(side("")) === "newFile,newDir,log", "ルートの行: 新規ファイル / 新規フォルダ / ログだけ: " + menu());
  closeMenu();
  check(!menuOpen(), "Esc でメニューが閉じる");
  rightClick(side("a.txt"));
  click(d.body);
  check(!menuOpen(), "ほかの所をクリックすると、メニューが閉じる");

  // ---- 2. git add → git reset (1 つ) ----
  menuOn(side("a.txt"));
  pick("add");
  await until(() => wipHas("a.txt", "staged"), "a.txt がステージされる");
  check(status().includes("M  a.txt") && !menuOpen(), "git add: a.txt がステージされ、メニューは閉じる: " + status());
  await settle();
  check(menuOn(side("a.txt")) === "reset,checkout,delete,move,newFile,newDir,log", "ステージしたあとは、reset が押せて add は押せない: " + menu());
  pick("reset");
  await until(() => !wipHas("a.txt", "staged") && wipHas("a.txt", "unstaged"), "a.txt のステージが外れる");
  check(status().includes(" M a.txt") && read("a.txt").includes("a mod"), "git reset: ステージだけ外れ、作業ツリーの変更は残る: " + status());
  await settle();

  // ---- 3. ステージ済みと未ステージの両方 (MM) の reset: ステージ済みの分だけ外れる ----
  menuOn(side("c.txt"));
  pick("reset");
  await until(() => !wipHas("c.txt", "staged"), "c.txt のステージが外れる");
  check(sh("diff", "--cached", "--name-only").indexOf("c.txt") < 0 && read("c.txt") === "c base\nc mod1\nc mod2\n", "MM のファイルの reset: ステージを外し、作業ツリーの編集は両方残る");
  await settle();

  // ---- 4. 複数選択の git add / git reset ----
  click(side("a.txt")); await until(() => g("currentFile") === "a.txt", "a.txt を開く");
  click(side("new.txt"), {ctrlKey: true});
  click(side("b.txt"), {ctrlKey: true});
  check(selected() === "a.txt,b.txt,new.txt", "(a.txt / new.txt / b.txt を選ぶ): " + selected());
  check(menuOn(side("b.txt")) === "add,reset,checkout,delete,move,newFile,newDir" && selected() === "a.txt,b.txt,new.txt",
        "選んだ行の右クリックでは、選択を保つ。未ステージ・未追跡・ステージ済みが混ざれば add も reset も押せ、複数なので「ログ」は押せない: " + menu() + " / " + selected());
  pick("add");
  await until(() => wipHas("a.txt", "staged") && wipHas("new.txt", "staged"), "a.txt と new.txt がステージされる");
  check(status().includes("M  a.txt") && status().includes("A  new.txt") && status().includes("M  b.txt"), "選んだ未ステージ・未追跡だけが add される (b.txt は、もうステージ済みのまま): " + status());
  await settle();
  menuOn(side("b.txt"));
  pick("reset");
  await until(() => !wipHas("a.txt", "staged") && !wipHas("b.txt", "staged") && !wipHas("new.txt", "staged"), "3 つともステージが外れる");
  check(status().includes(" M a.txt") && status().includes(" M b.txt") && status().includes("?? new.txt"), "選んだステージ済みが、まとめて reset される: " + status());
  await settle();

  // ---- 5. フォルダの add: 中の変更をまとめて ----
  check(menuOn(side("dir")) === "add,checkout,delete,move,newFile,newDir,log", "変更を含むフォルダ (dir): add が押せる: " + menu());
  pick("add");
  await until(() => wipHas("dir/e.txt", "staged"), "dir の中の変更がステージされる");
  check(status().includes("M  dir/e.txt"), "フォルダの git add: 中の変更をステージ: " + status());
  await settle();
  menuOn(side("dir")); pick("reset");
  await until(() => !wipHas("dir/e.txt", "staged"), "dir の中のステージが外れる");
  await settle();

  // ---- 6. git checkout (変更の破棄): 確認して、取り消せないことを伝える。キャンセルなら何もしない ----
  confirms.length = 0; confirmAnswer = false;
  menuOn(side("a.txt")); pick("checkout");
  await sleep(200);
  check(confirms.length === 1 && /cannot be undone/i.test(confirms[0]) && read("a.txt").includes("a mod"), "git checkout: 確認を出し、キャンセルなら何も変えない: " + confirms.join("|").slice(0, 120));
  confirmAnswer = true;
  menuOn(side("a.txt")); pick("checkout");
  await until(() => read("a.txt") === "a base\n", "a.txt が元に戻る");
  await settle();
  check(!status().includes("a.txt"), "git checkout: 変更が破棄される: " + status());

  // ---- 7. 削除: ダイアログで --cached を選べる ----
  menuOn(side("d.txt")); pick("delete");
  let init = await dialogSubmit({cached: false});
  check(/1/.test(init.title) && init.cached === false, "削除のダイアログ (追跡中のファイルには --cached の選択がある): " + JSON.stringify(init));
  await until(() => !ex("d.txt"), "d.txt が削除される");
  check(status().includes("D  d.txt"), "git rm: 作業ツリーから消え、削除がステージされる: " + status());
  await settle();
  // 未追跡: --cached の選択は出ない。ディスクから消える (元に戻せない)
  menuOn(side("gone.txt")); pick("delete");
  init = await dialogSubmit({cached: true});
  check(init.cached === null, "未追跡のファイルの削除には、--cached の選択を出さない: " + JSON.stringify(init));
  await until(() => !ex("gone.txt"), "未追跡の gone.txt が削除される");
  await settle();
  // 追跡中と未追跡が混ざったフォルダ: 未追跡のものも含めて、フォルダごと消える。ダイアログは、その旨を伝える
  menuOn(side("mixdir")); pick("delete");
  init = await dialogSubmit({cached: false});
  check(/entirely/i.test(init.title) && /cannot be restored/i.test(init.title), "削除のダイアログは、フォルダごと消えることと、未追跡のものは戻せないことを伝える: " + init.title);
  await until(() => !ex("mixdir"), "混ざったフォルダが、フォルダごと削除される");
  check(status().includes("D  mixdir/t.txt"), "追跡中の分は git rm される: " + status());
  await settle();
  // --cached: 作業ツリーのファイルは残す
  click(side("sub")); await until(() => side("sub/g.txt"), "sub を展開する");
  menuOn(side("sub/g.txt")); pick("delete");
  await dialogSubmit({cached: true});
  await until(() => status().includes("D  sub/g.txt"), "sub/g.txt がインデックスから外れる");
  check(ex("sub/g.txt") && status().includes("?? sub/"), "git rm --cached: 作業ツリーのファイルは残り、未追跡になる: " + status());
  await settle();

  // ---- 8. 新規ファイル / 新規フォルダ: 右クリックしたフォルダ (ファイルなら、その親) に作る ----
  menuOn(side("dir")); pick("newFile");
  init = await dialogSubmit({name: "x.txt"});
  await until(() => ex("dir/x.txt"), "dir/x.txt が作られる");
  check(!ex("x.txt") && g("current") === "dir", "右クリックしたフォルダ (dir) の中に作る: current=" + g("current"));
  await settle();
  click(side("dir")); // dir を展開
  await until(() => side("dir/e.txt"), "dir を展開する");
  menuOn(side("dir/e.txt")); pick("newDir");
  await dialogSubmit({name: "made"});
  await until(() => ex("dir/made"), "ファイルの行の右クリック: その親 (dir) に、フォルダが作られる");
  await settle();
  menuOn(side("")); pick("newFile");
  await dialogSubmit({name: "top.txt"});
  await until(() => ex("top.txt"), "ルートの行の右クリック: ルートに作る");
  await settle();

  // ---- 9. ログ: ファイル・フォルダ・ルート ----
  menuOn(side("b.txt")); pick("log");
  await until(() => g("currentFile") === "b.txt" && g("currentView") === "log", "ファイルのログが出る");
  menuOn(side("dir")); pick("log");
  await until(() => g("dirLogOn") === true && g("current") === "dir" && !g("currentFile"), "フォルダのログが出る");
  menuOn(side("")); pick("log");
  await until(() => g("dirLogOn") === true && g("current") === "" && !g("currentFile") && !g("title.textContent").includes("dir") && $("content").textContent.includes("Hash"), "ルートのログ (リポジトリ全体) が出る");
  await settle();

  // ---- 10. 「変更ファイル」のタブの行の右クリック ----
  $("sideChangesBtn").click();
  await until(() => d.querySelectorAll("#changes tr.frow").length > 0, "変更ファイルの一覧が出る");
  const frow = [...d.querySelectorAll("#changes tr.frow")].find(r => /b\.txt/.test(r.textContent));
  closeMenu(); rightClick(frow);
  check(menuOpen() && selected() === "b.txt", "変更ファイルの行の右クリック: その行のファイルが対象になる: " + selected());
  check(menu().split(",").includes("add") || menu().split(",").includes("reset"), "変更ファイルの行の右クリック: ステージの項目が押せる: " + menu());
  closeMenu();
  $("sideTreeBtn").click();

  // ---- 11. 右ペインのフォルダ一覧: 複数選択して右クリック ----
  d.querySelector('#list .entry.root button.open-right').click();
  await until(() => g("current") === "" && !g("currentFile") && !g("dirLogOn") && right("a.txt"), "ルートの一覧を右ペインに出す");
  click(right("a.txt")); // 開く
  await until(() => g("currentFile") === "a.txt", "(a.txt を開く)");
  d.querySelector('#list .entry.root button.open-right').click();
  await until(() => !g("currentFile") && right("b.txt") && right("c.txt"), "ルートの一覧に戻る");
  click(right("b.txt"), {ctrlKey: true});
  click(right("c.txt"), {ctrlKey: true});
  check(d.querySelectorAll("#content tr.dir-log-row.multi").length === 2, "右ペインの一覧でも、Ctrl + クリックで複数選択できる");
  closeMenu(); rightClick(right("c.txt"));
  check(menuOpen() && selected() === "b.txt,c.txt", "右ペインの一覧の行の右クリック: 選択を保ったままメニューが開く: " + selected());
  pick("add");
  await until(() => wipHas("b.txt", "staged") && wipHas("c.txt", "staged"), "右ペインで選んだ 2 つがステージされる");
  await settle();

  // ---- 12. 続けて頼んだとき、あとから頼んだほうが勝つ (遅れて届く古い応答・その続きは捨てる) ----
  d.querySelector('#list .entry.root button.open-right').click();
  await until(() => g("current") === "" && !g("currentFile") && !g("dirLogOn") && right("a.txt"), "ルートの一覧に戻る");
  await settle();
  w.delayRules.push({test: u => /\/api\/tree\?.*path=dir$/.test(u), ms: 700});  // dir の読み込みを遅らせる
  menuOn(side("dir")); pick("log");  // dir のログを頼む (dir の読み込みが遅れる)
  d.querySelector('#list .entry.root button.open-right').click();  // すぐ、ルートを右ペインに開く (こちらは、あとから頼んだ)
  await sleep(1300);  // 遅れた dir の応答が届いたあと
  w.delayRules.length = 0;
  check(g("current") === "" && !g("dirLogOn") && !!right("a.txt") && g("dirEntries.some(e => e.name === 'a.txt')"),
        "あとから頼んだルートの一覧が残る (遅れて届いた dir の応答とログは、上書きしない): " + JSON.stringify({current: g("current"), dirLogOn: g("dirLogOn"), entries: g("dirEntries.map(e => e.name)")}));

  // ---- 13. 読み込みが重なっても、右ペインの一覧は出る ----
  // 起動時の復元 (loadTree の続きに showDir) と、WIP パネルなどの更新 (loadTree だけ) が重なり、先に終わった古い読み込みの続きが、
  // 何も描かずに終わると、右ペインが「ファイルを選択してください」のまま残る
  w.eval("clearFile()");
  $("content").textContent = "";
  const treeRoot = u => /\/api\/tree\?.*path=$/.test(u);
  w.delayRules.push({test: treeRoot, ms: 300, once: true}, {test: treeRoot, ms: 900, once: true});  // 1 つ目は先に、2 つ目はあとに終わる
  w.eval('loadTree("", false).then(showDir)');  // 復元と同じ呼び方
  await sleep(60);
  w.eval('loadTree("", false)');  // 更新 (一覧は描かない呼び方)
  await sleep(1600);
  check(!!right("a.txt") && g("dirEntries.length") > 3, "読み込みが重なっても、右ペインの一覧が出る (起動直後の案内文のまま残らない): " + $("content").textContent.replace(/\s+/g, " ").slice(0, 60));

  if (failures.length) { console.error(failures.join("\n")); process.exit(1); }
  console.log("ok");
  process.exit(0);
})().catch(e => { console.error(failures.concat(["ERR " + (e && e.stack || e)]).join("\n")); process.exit(2); });
