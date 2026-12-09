# git 操作エンジン。
#
# リポジトリを変更する POST API はすべて server.py の do_POST から engine.run() を通る。
# エンジンは操作の前後で「リポジトリの状態」(ref / HEAD / stash 一覧 / ローカル config / 作業ツリーと index)
# を記録し、その差分を履歴に積む。元に戻す (undo) はこの差分を逆向きに適用するだけなので、
# 操作ごとに逆操作を書く必要がない。やり直し (redo) は同じ差分を順方向に適用する。
#
# - 競合などで途中停止した merge / rebase / am / cherry-pick / revert は、完了または中断されるまでを1つの操作として扱う。
# - push / push-tag / リモートブランチ削除などリモート側を変える操作は履歴に積まない (戻せないため)。
# - 履歴はメモリ上だけに持つ (サーバーを再起動すると消える)。
# - 作業ツリーは「追跡ファイルの内容」だけを退避する (変更のあるファイルの blob と小さなコミット1つ。サイズは変更量に比例)。
#   管理外ファイルの中身は退避しない。index は tree と競合 entries を記録して復元する。管理外ファイルは名前だけ記録し、
#   元に戻すときに消してよいファイルの判定に使う。
#   退避した blob / tree は .git/objects ではなく一時ディレクトリ (GIT_OBJECT_DIRECTORY) に書き、本物の objects は
#   GIT_ALTERNATE_OBJECT_DIRECTORIES で読み取り専用に見せる。.git には何も残さない (ref も作らない)。
#   一時ディレクトリは起動時・終了時に cleanup() で消す。
#   作業ツリーが操作後に変わっているのを確認のうえ上書きして戻すときは、上書きされる現在の状態を履歴側の
#   「反対向きの行き先」にする (元に戻す → やり直しで、上書きされた状態に戻れる)。ref も退避ファイルも作らない。
import functools
import json
import os
import shutil
import subprocess
import threading
import time
from .. import app_state as state
from .. import tmpdir
from ..gitrun import HASH_RE
from ..gitstate import is_operation_in_progress
from ..i18n import tr, UserError
from ..routing import ENGINE_ROUTES, route

HIST_LIMIT = 30                       # 残す履歴の数 (古いものから捨てる)
UNTRACKED_NAMES_LIMIT = 5000          # 管理外ファイルの名前をこれ以上記録しない (超えたら、元に戻すときに何も消さない)

# engine の操作 (operation) に移した API は、操作が自分で記録するので、ここには載せない (routing.ENGINE_ROUTES)。
# まだ移していない書き込み API ごとの扱い: パス -> (操作名, 作業ツリーに触れるか)。作業ツリーに触れるかは False / True /
# "names" (管理外ファイルが追跡対象になりうる操作。管理外ファイルの名前も記録する。コミットなど)。
# 履歴に積まない API は IGNORED に入れる。どちらにも無い POST API は、安全側に倒して「作業ツリーに触れる操作」とみなす
# (新しい書き込み API を足したらここへ登録すること。tests が登録漏れを検出する)。
WRITE_OPS = {
}
IGNORED = {
    "/api/shutdown", "/api/restart", "/api/commit-graph",
    "/api/console-run", "/api/console-stop", "/api/console-dismiss",  # バックグラウンドコマンド。何をするか分からないので、元に戻す対象にしない
    "/api/open-editor", "/api/open-diff", "/api/file-copy", "/api/submodule-open", "/api/dup-window",  # リポジトリを変更しない
    "/api/submodule-update", "/api/submodule-fetch",  # submodule の中身は別のリポジトリなので、元に戻す対象外
    "/api/find-equivalent-parents", "/api/find-equivalent-branch",  # POST だが読み取りだけ
    "/api/undo", "/api/redo",
    "/api/setup",  # 開くリポジトリを決める (リポジトリが決まる前に呼ばれるので、状態を記録する対象が無い)
    "/api/prefs",  # ワークツリー表示設定 (.git_graph.json)。git の内容は変えない
}
# 操作名 -> 履歴に出す文言の翻訳キー
LABEL_KEYS = {
    "merge": "op_label_merge", "rebase": "op_label_rebase", "rebase_i": "op_label_rebase_i",
    "cherry_pick": "op_label_cherry_pick", "revert": "op_label_revert", "abort": "op_label_abort", "continue": "op_label_continue",
    "resolve": "op_label_resolve", "stash": "op_label_stash", "stash_push": "op_label_stash_push",
    "branch": "op_label_branch", "tag": "op_label_tag", "delete_ref": "op_label_delete_ref",
    "branch_rename": "op_label_branch_rename", "checkout": "op_label_checkout", "reset": "op_label_reset", "reset_branch": "op_label_reset",
    "discard": "op_label_discard", "add": "op_label_add", "stage": "op_label_stage", "rm": "op_label_rm", "files_delete": "op_label_files_delete", "commit": "op_label_commit", "fetch": "op_label_fetch",
    "pull": "op_label_pull", "remote_add": "op_label_remote_add", "remote_remove": "op_label_remote_remove",
    "patch_apply": "op_label_patch_apply", "patch_am": "op_label_patch_am", "file_save": "op_label_file_save", "file_upload": "op_label_file_upload", "file_create": "op_label_file_create", "dir_create": "op_label_dir_create", "file_move": "op_label_file_move", "files_move": "op_label_files_move", "files_copy": "op_label_files_copy",
    "submodule_add": "op_label_submodule_add",
}


PROBLEM_KEYS = {
    "snapshot_incomplete": "undo_reason_snapshot_incomplete",
    "index_snapshot_incomplete": "undo_reason_index_snapshot_incomplete",
}


def write_op_for(path, body):
    """(操作名, 作業ツリーに触れるか) を返す。履歴に積まない操作は None。"""
    if path in IGNORED:
        return None
    return WRITE_OPS.get(path, ("other", "names"))


# ---------------------------------------------------------------- git の低レベル呼び出し

_SCRATCH = {}  # リポジトリのパス -> 退避したオブジェクトを書き込む一時ディレクトリ


def _object_env():
    """エンジンが作るオブジェクトの書き込み先を一時ディレクトリにする環境変数。本物の objects は読み取り専用の代替として見せる。"""
    if state.REPO not in _SCRATCH:
        real = _git_path("objects")
        alternates = [real]
        try:  # 元のリポジトリ自身が代替 objects (--reference や --shared) を使っているときは、それも見せる
            with open(os.path.join(real, "info", "alternates"), encoding="utf-8") as f:
                alternates += [os.path.normpath(os.path.join(real, ln.strip())) for ln in f if ln.strip() and not ln.startswith("#")]
        except OSError:
            pass
        _SCRATCH[state.REPO] = (tmpdir.make_temp_dir("objects"), os.pathsep.join(alternates))
    scratch, alternates = _SCRATCH[state.REPO]
    return {"GIT_OBJECT_DIRECTORY": scratch, "GIT_ALTERNATE_OBJECT_DIRECTORIES": alternates}


def _run(args, *, env=None, input=None, check=True):
    """git を実行する。書き込まれるオブジェクトは一時ディレクトリに入り、.git/objects には入らない。"""
    env = dict(os.environ if env is None else env, **_object_env())
    r = subprocess.run(["git", "-C", state.REPO, *args], capture_output=True, input=input, env=env, check=False)
    if check and r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).decode("utf-8", errors="replace").strip() or "git failed")
    return r


def _text(args, **kw):
    return _run(args, **kw).stdout.decode("utf-8", errors="replace")


_GIT_PATHS = {}


def _git_path(name):
    key = (state.REPO, name)
    if key not in _GIT_PATHS:
        # _run を通さない: _run は _object_env を呼び、_object_env はこのパスを使うので、通すと再帰する (何も書かないので不要)
        p = subprocess.run(["git", "-C", state.REPO, "rev-parse", "--git-path", name],
                           capture_output=True, text=True, check=True).stdout.strip()
        _GIT_PATHS[key] = p if os.path.isabs(p) else os.path.join(state.REPO, p)
    return _GIT_PATHS[key]


def in_progress():
    return is_operation_in_progress()


# ---------------------------------------------------------------- 状態の記録

def _untracked_names():
    """管理外ファイルの名前 (中身は読まない)。多すぎるときは None。"""
    names = []
    for p in _run(["ls-files", "-o", "--exclude-standard", "-z"]).stdout.split(b"\0"):
        if p:
            names.append(os.fsdecode(p))
            if len(names) > UNTRACKED_NAMES_LIMIT:
                return None
    return names


def _unmerged_entries():
    """index の未解決の競合 [[mode, oid, stage, path], ...]。競合が無ければ []。数件のパスの記録だけなので小さい。"""
    from .. import libgit
    if libgit.available():
        try:
            return libgit.unmerged_entries()
        except Exception:
            pass
    out = []
    for rec in _run(["ls-files", "-u", "-z"], check=False).stdout.split(b"\0"):
        meta, _, path = rec.partition(b"\t")
        if path:
            mode, oid, stage = meta.decode().split()
            out.append([mode, oid, int(stage), os.fsdecode(path)])
    return out


def _index_snapshot():
    """index の tree と競合 entries を記録する。競合中も、競合以外の staged 内容は tree に含める。"""
    unmerged = _unmerged_entries()
    tmp = tmpdir.make_temp_dir("index-snapshot")
    try:
        index = os.path.join(tmp, "index")
        real_index = _git_path("index")
        env = dict(os.environ, GIT_INDEX_FILE=index)
        if os.path.exists(real_index):
            shutil.copyfile(real_index, index)
        else:
            _run(["read-tree", "--empty"], env=env)
        if unmerged:
            zero = "0" * len(unmerged[0][1])
            records = [f"0 {zero} 0\t{path}" for path in dict.fromkeys(item[3] for item in unmerged)]
            _run(["update-index", "-z", "--index-info"], env=env,
                 input="\0".join(records).encode("utf-8", errors="surrogateescape") + b"\0")
        result = _run(["write-tree"], env=env, check=False)
        if result.returncode:
            return {"tree": None, "unmerged": unmerged, "problem": "index_snapshot_incomplete"}
        return {"tree": result.stdout.decode().strip(), "unmerged": unmerged, "problem": None}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _worktree_snapshot(names=False):
    """作業ツリー上の追跡ファイルの内容を木 (tree) にして退避する。gc されないよう、記録するときに ref で守る。
    names が真なら管理外ファイルの名前も記録する (偽なら「管理外ファイルは追跡対象にならない」とみなして空)。
    本物の index は触らず、コピーした一時 index に add -u して木を作る (書き込まれるのは変更のあるファイルだけ)。"""
    tmp = tmpdir.make_temp_dir("snap")
    try:
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, "index"))
        real_index = _git_path("index")
        if os.path.exists(real_index):
            shutil.copyfile(real_index, env["GIT_INDEX_FILE"])
        else:
            _run(["read-tree", "--empty"], env=env)
        incomplete = _run(["add", "-u"], env=env, check=False).returncode != 0
        tree = _text(["write-tree"], env=env).strip()
        return {"tree": tree, "untracked": _untracked_names() if names else [], "unmerged": _unmerged_entries(),
                "problem": "snapshot_incomplete" if incomplete else None}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def take(with_worktree):  # with_worktree: False / True / "names"
    """現在の状態を辞書にする。with_worktree が偽、または作業ツリーが無い / 操作の途中なら wt は None。"""
    snap = {"refs": {}, "head": None, "stash": [], "config": {}, "wt": None, "index": _index_snapshot()}
    for line in _text(["for-each-ref", "--format=%(objectname) %(refname)"]).splitlines():
        sha, _, ref = line.partition(" ")
        if ref == "refs/stash":  # stash は一覧 (reflog) で扱う
            continue
        snap["refs"][ref] = sha
    r = _run(["symbolic-ref", "-q", "HEAD"], check=False)
    if r.returncode == 0:
        snap["head"] = {"ref": r.stdout.decode("utf-8", errors="replace").strip()}
    else:
        r = _run(["rev-parse", "-q", "--verify", "HEAD"], check=False)
        if r.returncode == 0:
            snap["head"] = {"sha": r.stdout.decode().strip()}
    if _run(["rev-parse", "-q", "--verify", "refs/stash"], check=False).returncode == 0:
        for line in _text(["reflog", "show", "--format=%H%x1f%gs", "refs/stash"]).splitlines():
            sha, _, subject = line.partition("\x1f")
            snap["stash"].append([sha, subject])
    for item in _run(["config", "--local", "--list", "-z"], check=False).stdout.decode("utf-8", errors="replace").split("\0"):
        if item:
            key, _, value = item.partition("\n")
            snap["config"].setdefault(key, []).append(value)
    if with_worktree and state.HAS_WORKTREE:
        snap["wt"] = _worktree_snapshot(with_worktree == "names")
    return snap


def _slim_worktree(bw, aw):
    """履歴に残す退避情報。管理外ファイルの名前は、操作で追跡対象になった / 追跡対象から外れたものだけ残す
    (元に戻すときに、それらを消さないための印。記録が多すぎて取れなかったときは None = 何も消さない)。"""
    added, removed = set(), set()
    out = _run(["diff-tree", "-r", "-z", "--no-renames", "--name-status", bw["tree"], aw["tree"]]).stdout.split(b"\0")
    for i in range(0, len(out) - 1, 2):
        (removed if out[i] == b"D" else added).add(os.fsdecode(out[i + 1]))

    def protect(untracked, paths):
        return None if untracked is None else sorted(paths & set(untracked))
    sides = [{"tree": bw["tree"], "protect": protect(bw["untracked"], added)},
             {"tree": aw["tree"], "protect": protect(aw["untracked"], removed)}]
    for side, snap in zip(sides, (bw, aw)):
        if snap.get("unmerged"):  # stash の適用が競合した状態など。元に戻す / やり直すときに、競合のまま戻すための記録
            side["unmerged"] = snap["unmerged"]
    return sides


def _make_entry(before, after, meta):
    """前後の状態の差分を履歴1件にする。何も変わっていなければ None。"""
    refs = {r: [before["refs"].get(r), after["refs"].get(r)]
            for r in set(before["refs"]) | set(after["refs"])
            if before["refs"].get(r) != after["refs"].get(r)}
    config = {k: [before["config"].get(k), after["config"].get(k)]
              for k in set(before["config"]) | set(after["config"])
              if before["config"].get(k) != after["config"].get(k)}
    head = [before["head"], after["head"]] if before["head"] != after["head"] else None
    stash = [before["stash"], after["stash"]] if before["stash"] != after["stash"] else None
    index = [before["index"], after["index"]]
    wt = None
    bw, aw = before["wt"], after["wt"]
    if bw and aw and bw["tree"] != aw["tree"]:
        wt = _slim_worktree(bw, aw)
    if not (refs or config or head or stash or wt or before["index"] != after["index"]):
        return None
    problem = next((w["problem"] for w in (bw, aw) if w and w["problem"]), None)
    if problem is None:
        problem = next((s["problem"] for s in (before["index"], after["index"]) if s["problem"]), None)
    return {"id": f"{int(time.time() * 1000):x}", "ts": int(time.time()), "op": meta["op"], "detail": meta["detail"],
            "refs": refs, "config": config, "head": head, "stash": stash, "wt": wt, "index": index,
            "undoable": problem is None, "problem": problem, **({"replay": meta["replay"]} if meta.get("replay") else {})}


# ---------------------------------------------------------------- 履歴の保存

_HISTORY = {}  # リポジトリのパス -> 履歴 (メモリ上だけ)


def _load():
    return _HISTORY.setdefault(state.REPO, {"cursor": 0, "entries": [], "pending": None})


def cleanup():
    """履歴と、退避したオブジェクトの一時ディレクトリを消す。起動時と終了時に呼ぶ。"""
    _HISTORY.pop(state.REPO, None)
    scratch = _SCRATCH.pop(state.REPO, None)
    if scratch:
        shutil.rmtree(scratch[0], ignore_errors=True)


def _push(h, entry):
    del h["entries"][h["cursor"]:]  # undo 済みの先 (redo できたもの) は捨てる
    h["entries"].append(entry)
    del h["entries"][:-HIST_LIMIT]
    h["cursor"] = len(h["entries"])


def _short_label(text):
    text = str(text or "")
    return text[:7] if HASH_RE.fullmatch(text) else text[:60]


def _detail(body):
    if isinstance(body, dict):
        for k in ("name", "branch", "tag", "remote", "new_name", "hash"):
            v = body.get(k)
            if isinstance(v, str) and v:
                return _short_label(v)
    return ""


# ---------------------------------------------------------------- 実行

_local = threading.local()  # 操作の入れ子の深さ。入れ子の内側の操作は記録せず、いちばん外側の操作でまとめて1つに記録する


def _recorded(op, touches_wt, detail, call, replay=None):
    """call() を実行し、その前後の状態の変化を履歴に積む。履歴の記録に失敗しても操作そのものは妨げない。"""
    if state.PLAIN_DIR or getattr(state.OPTS, "no_undo", False) or getattr(_local, "depth", 0) > 0:  # git の無いフォルダは、履歴 (undo) を記録しない
        return call()
    try:
        hist = _load()
        _settle_pending(hist)  # 前の操作がアプリの外で完了 / 中断されていたら、先に片付ける
        busy_before = in_progress()
        before = take(False if busy_before else touches_wt)  # 途中状態では index が競合を含むので、作業ツリーは退避しない
        if busy_before and state.HAS_WORKTREE:  # 途中の続き (競合解決のコミットなど) で追跡対象になる管理外ファイルを、元に戻すときに消さないための記録
            try:
                before["untracked_names"] = _untracked_names()
            except Exception:
                before["untracked_names"] = None  # 取れなかったときは、何も消さない側に倒す
    except Exception:
        return call()
    error = None
    _local.depth = 1
    try:
        result = call()
    except BaseException as e:  # 途中まで変更された状態も履歴に積むため、いったん受ける
        error = e
    finally:
        _local.depth = 0
    try:
        _finish(hist, {"op": op, "detail": detail, "touches_wt": touches_wt, "replay": replay}, busy_before, before)
    except Exception:
        pass
    if error is not None:
        raise error
    return result


def run(path, handler, body):
    """(engine を使っていない) 書き込み API の handler を実行し、状態の変化を履歴に積む。
    engine の操作を呼ぶ route (ENGINE_ROUTES) は、操作が自分で記録するので、そのまま実行する。"""
    spec = None if path in ENGINE_ROUTES else write_op_for(path, body)
    if spec is None:
        return handler(body)
    op, touches_wt = spec
    return _recorded(op, touches_wt, _detail(body), lambda: handler(body))


OPERATIONS = {}  # 操作名 -> 作業ツリーに触れるか (登録された engine の操作)
REPLAYABLE = {}  # 操作名 -> 関数。やり直し (redo) を「同じ操作をもう一度実行する」で行う操作 (replay=True で登録)


def operation(name, *, touches_worktree, detail=None, replay=False):
    """git の操作を engine の操作として登録する。呼ぶと、状態の前後を履歴 (undo) に記録しながら実行する。
    name は LABEL_KEYS の操作名、touches_worktree は False / True / "names" (WRITE_OPS と同じ意味)。
    detail は、呼び出しと同じ引数を受け取って、履歴に出す対象 (ブランチ名やハッシュなど) を文字列で返す関数。
    操作の関数は、HTTP の body も画面用の文言も知らない。引数を受け取って git を実行し、結果を dict で返す。
    replay が真の操作は、引数も履歴に残し、やり直し (redo) で同じ操作をもう一度実行する (index のステージ状態や競合のように、
    作業ツリーの退避からは戻せない状態まで、git が同じように作るため)。結果が記録と違ったときは、従来の退避からの復元に切り替える。
    同じ引数・同じ状態から同じ結果になる操作 (ローカルだけで完結し、時刻や乱数に依存しないもの) にだけ使う。"""
    def register(fn):
        if name not in LABEL_KEYS:
            raise ValueError(f"operation {name!r} has no label in LABEL_KEYS")
        OPERATIONS[name] = touches_worktree
        if replay:
            REPLAYABLE[name] = fn

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            text = ""
            if detail is not None:
                try:
                    text = detail(*args, **kwargs) or ""
                except Exception:
                    text = ""
            text = _short_label(text)  # ハッシュは短くして履歴に出す
            spec = None
            if replay:
                try:
                    spec = json.loads(json.dumps({"args": list(args), "kwargs": kwargs}))
                except (TypeError, ValueError):
                    spec = None  # 記録できない引数のときは、退避からの復元になる
            return _recorded(name, touches_worktree, text, lambda: fn(*args, **kwargs), spec)
        wrapper.operation_name = name
        return wrapper
    return register


def _add_untracked_names(base, step_before):
    """途中で止まっていた操作の続きの前に見えていた管理外ファイルの名前を、最初の操作の前の状態 (base) の記録に足す。
    操作の途中で作ったファイルをマージコミットなどに入れると追跡対象になるが、最初の記録には名前が無いため、
    元に戻すときに「操作で作られたファイル」とみなされて消されてしまう。足しておけば管理外のまま残る。"""
    wt = base.get("wt")
    if not wt or wt.get("untracked") is None:
        return  # 作業ツリーを記録していない / 名前が多すぎて記録していない (元に戻すときに何も消さない)
    names = step_before.get("untracked_names")
    wt["untracked"] = None if names is None else sorted(set(wt["untracked"]) | set(names))


def _finish(hist, meta, busy_before, before):
    pending = hist["pending"]
    if busy_before:  # 競合解決などの続き: 最初の操作の前の状態を基準にする
        if pending is None:
            return  # このエンジンを通さずに始まった操作
        base, meta = pending["before"], pending["meta"]
        _add_untracked_names(base, before)
    else:
        base = before
    if in_progress():  # まだ途中 (競合で停止中): 完了か中断までは履歴に積まない
        if not busy_before:
            hist["pending"] = {"before": before, "meta": meta}
        return
    after = take(meta["touches_wt"])
    hist["pending"] = None
    entry = _make_entry(base, after, meta)
    if entry:
        _push(hist, entry)


def _settle_pending(hist):
    """アプリで始めて途中で止まった操作が、アプリの外 (コマンドラインなど) で完了 / 中断されていたら、履歴の「途中」の記録を片付ける。
    片付けないと、実際には何も途中でないのに、undo / redo がずっと「途中は元に戻せません」で止まってしまう。
    完了していれば、最初の操作の前からいままでを履歴1件として積む (undo できる)。中断などで何も変わっていなければ、記録を解除するだけ。
    対話的リベースの reword 用メッセージファイルも、リベースが終わっているので消す。"""
    pending = hist["pending"]
    if not pending or in_progress():
        return
    hist["pending"] = None
    try:
        after = take(pending["meta"]["touches_wt"])
        entry = _make_entry(pending["before"], after, pending["meta"])
        if entry:
            _push(hist, entry)
    except Exception:
        pass
    try:
        from .dirty import clear_rebase_msgs
        clear_rebase_msgs()
    except Exception:
        pass


def settle_pending():
    """WIP の更新などから呼ぶ。アプリの外で完了 / 中断された操作の「途中」の記録を、できるだけ早く片付ける (片付ける時点が
    遅いと、その間の作業ツリーの変更も、操作の結果として履歴に入ってしまう)。失敗しても、呼び出し元の処理は妨げない。"""
    if getattr(state.OPTS, "no_undo", False):
        return
    try:
        _settle_pending(_load())
    except Exception:
        pass


# ---------------------------------------------------------------- undo / redo

def _expect(entry, cur, e, force):
    """現在の状態が、この操作が終わった直後 (undo のとき) / 始まる前 (redo のとき) のままか確認する。"""
    if in_progress():
        raise UserError("undo_in_progress")
    for ref, pair in entry["refs"].items():
        if cur["refs"].get(ref) != pair[e]:
            raise UserError("undo_state_changed", what=ref)
    if entry["head"] and cur["head"] != entry["head"][e]:
        raise UserError("undo_state_changed", what="HEAD")
    if entry["stash"] and cur["stash"] != entry["stash"][e]:
        raise UserError("undo_state_changed", what="stash")
    if entry.get("index") and cur["index"] != entry["index"][e]:
        raise UserError("undo_state_changed", what="index")
    for key, pair in entry["config"].items():
        if cur["config"].get(key) != pair[e]:
            raise UserError("undo_state_changed", what=key)
    if entry["wt"] and not force:
        now = _worktree_snapshot()
        want = entry["wt"][e]
        if now["tree"] != want["tree"]:
            raise UserError("undo_worktree_changed")


def _restore_worktree(target):
    """追跡ファイルの内容を target の退避に合わせる。管理外ファイルには触れない:
    退避に無く現在あるファイルは、退避時点で管理外だったもの (protect に載っているもの) と、記録が無いときは消さない。"""
    cur = _worktree_snapshot()
    keep = set(target["protect"]) if target.get("protect") is not None else None
    changed, removed = [], []
    out = _run(["diff-tree", "-r", "-z", "--no-renames", "--name-status", cur["tree"], target["tree"]]).stdout.split(b"\0")
    for i in range(0, len(out) - 1, 2):
        status, path = out[i].decode(), os.fsdecode(out[i + 1])
        if status == "D":
            if keep is not None and path not in keep:
                removed.append(path)
        else:
            changed.append(path)
    root = os.path.realpath(state.REPO)
    for path in removed:
        full = os.path.realpath(os.path.join(state.REPO, path))
        if not full.startswith(root + os.sep):
            continue
        try:
            os.remove(full)
            d = os.path.dirname(full)
            while d != root and not os.listdir(d):  # 空になったディレクトリも片付ける
                os.rmdir(d)
                d = os.path.dirname(d)
        except OSError:
            pass
    if changed:  # 退避した内容を一時 index 経由で書き出す (フィルターや実行権限も通常のチェックアウトと同じ)
        tmp = tmpdir.make_temp_dir("restore")
        try:
            env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, "index"))
            _run(["read-tree", target["tree"]], env=env)
            _run(["checkout-index", "-f", "-z", "--stdin"], env=env, input=b"\0".join(os.fsencode(p) for p in changed) + b"\0")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def _restore_unmerged(items):
    """退避時に index が競合 (未マージ) だったパスを、競合のまま index に戻す。ファイルの中身 (競合マーカー入り) は
    _restore_worktree で戻してあるので、ここでは index の base / ours / theirs だけを復元する (ステージ状態は戻さない)。"""
    if not items:
        return
    zero = "0" * len(items[0][1])
    lines = [f"0 {zero} 0\t{path}" for path in dict.fromkeys(item[3] for item in items)]  # 先に消してから、段階ごとに入れ直す
    lines += [f"{mode} {oid} {stage}\t{path}" for mode, oid, stage, path in items]
    _run(["update-index", "-z", "--index-info"], input="\0".join(lines).encode("utf-8", errors="surrogateescape") + b"\0")


def _restore_index(target):
    """index tree と未解決競合を復元する。"""
    if target["tree"] is None:
        raise RuntimeError("index snapshot is incomplete")
    _run(["read-tree", target["tree"]])
    _restore_unmerged(target["unmerged"])


def _stash_untracked(entry):
    """stash push で stash の第3親 (管理外ファイル) に入った {パス: blob} を、push で増えた stash ごとに集める。"""
    before = {sha for sha, _ in entry["stash"][0]}
    files = {}
    for sha, _ in entry["stash"][1]:
        if sha in before:
            continue
        r = _run(["ls-tree", "-r", "-z", sha + "^3"], check=False)
        for rec in r.stdout.split(b"\0") if r.returncode == 0 else []:
            meta, _, path = rec.partition(b"\t")
            if path:
                files[os.fsdecode(path)] = meta.split()[2].decode()
    return files


def _restore_stash_untracked(entry, t):
    """stash push の元に戻す / やり直し。stash は管理外ファイルも作業ツリーから持ち去るので、
    元に戻すときは stash の中から書き戻し (既にあるファイルは上書きしない)、やり直すときは内容が同じものだけ消す。"""
    files = _stash_untracked(entry)
    if not files:
        return
    root = os.path.realpath(state.REPO)
    if t == 0:
        shas = [sha for sha, _ in entry["stash"][1] if sha not in {x for x, _ in entry["stash"][0]}]
        tmp = tmpdir.make_temp_dir("restore")
        try:
            env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, "index"))
            for sha in shas:
                if _run(["rev-parse", "-q", "--verify", sha + "^3"], check=False).returncode != 0:
                    continue
                _run(["read-tree", sha + "^3"], env=env)
                paths = [p for p in files if not os.path.lexists(os.path.join(state.REPO, p))]
                if paths:
                    _run(["checkout-index", "-z", "--stdin"], env=env, input=b"\0".join(os.fsencode(p) for p in paths) + b"\0")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return
    for path, blob in files.items():
        full = os.path.realpath(os.path.join(state.REPO, path))
        if not full.startswith(root + os.sep) or not os.path.isfile(full):
            continue
        if _text(["hash-object", "--", full]).strip() == blob:
            os.remove(full)


def _apply(entry, t, cur):
    """状態を entry の t 側 (0: 操作前 / 1: 操作後) にそろえる。"""
    if entry["head"] and entry["head"][t]:
        h = entry["head"][t]
        if "ref" in h:
            _run(["symbolic-ref", "HEAD", h["ref"]])
        else:
            _run(["update-ref", "--no-deref", "HEAD", h["sha"]])
    deletes = "".join(f"delete {r}\n" for r, pair in entry["refs"].items() if pair[t] is None)
    updates = "".join(f"update {r} {pair[t]}\n" for r, pair in entry["refs"].items() if pair[t] is not None)
    if deletes:  # ディレクトリ/ファイルの衝突を避けるため、削除を先に別のトランザクションで行う
        _run(["update-ref", "--stdin"], input=deletes.encode())
    if updates:
        _run(["update-ref", "--stdin"], input=updates.encode())
    if entry["stash"]:
        _run(["update-ref", "-d", "refs/stash"], check=False)  # reflog ごと消える
        for sha, subject in reversed(entry["stash"][t]):       # 古いものから積み直す
            _run(["stash", "store", "-m", subject, sha])
    for key, pair in entry["config"].items():
        if key.startswith("-"):
            continue
        _run(["config", "--local", "--unset-all", key], check=False)
        for v in pair[t] or []:
            _run(["config", "--local", "--add", key, v])
    if entry["op"] == "stash_push" and entry["stash"]:
        _restore_stash_untracked(entry, t)
    if entry["wt"]:
        _restore_worktree(entry["wt"][t])
    if entry.get("index"):
        _restore_index(entry["index"][t])
    elif entry["wt"]:  # 旧形式の履歴との互換
        if _run(["reset", "-q"], check=False).returncode != 0:
            _run(["read-tree", "--empty"], check=False)
        _restore_unmerged(entry["wt"][t].get("unmerged"))


def _replay(entry):
    """やり直し (redo): 記録した操作を同じ引数でもう一度実行する。記録と同じ結果になったら True。
    競合などで操作が例外で終わるのは、最初の実行と同じ (状態は残る)。結果が違うときは False (呼び出し側が退避から合わせ直す)。"""
    fn, spec = REPLAYABLE.get(entry["op"]), entry.get("replay")
    if fn is None or not spec:
        return False
    _local.depth = 1  # この再実行は、新しい履歴としては記録しない
    try:
        try:
            fn(*spec.get("args", []), **spec.get("kwargs", {}))
        except ValueError:  # UserError を含む。競合で止まる操作は、最初も例外で終わっている
            pass
    except Exception:
        return False
    finally:
        _local.depth = 0
    try:
        now = take(False)
        for ref, pair in entry["refs"].items():
            if now["refs"].get(ref) != pair[1]:
                return False
        if (entry["head"] and now["head"] != entry["head"][1]) or (entry["stash"] and now["stash"] != entry["stash"][1]):
            return False
        if entry.get("index") and now["index"] != entry["index"][1]:
            return False
        return not entry["wt"] or _worktree_snapshot()["tree"] == entry["wt"][1]["tree"]
    except Exception:
        return False


def _move(direction, force):
    h = _load()
    _settle_pending(h)
    if h["pending"]:
        raise UserError("undo_in_progress")
    if direction < 0:
        if h["cursor"] == 0:
            raise UserError("undo_nothing")
        entry, t, e = h["entries"][h["cursor"] - 1], 0, 1
        if not entry["undoable"]:
            raise UserError("undo_irreversible", reason=_problem_text(entry.get("problem")))
    else:
        if h["cursor"] >= len(h["entries"]):
            raise UserError("redo_nothing")
        entry, t, e = h["entries"][h["cursor"]], 1, 0
    cur = take(False)
    _expect(entry, cur, e, force)
    overwritten = False
    if force and entry["wt"]:  # 上書きされる作業ツリーは、反対向き (やり直し / 元に戻す) の行き先にして、あとから戻せるようにする
        now = _worktree_snapshot()
        overwritten = now["tree"] != entry["wt"][e]["tree"]
    if not (t == 1 and not force and _replay(entry)):  # redo は同じ操作の再実行を先に試す。違う結果になったときは退避から合わせる
        _apply(entry, t, cur)
    if overwritten:
        entry["wt"][e] = {"tree": now["tree"], "protect": entry["wt"][e]["protect"]}
    h["cursor"] += direction
    return entry, overwritten


def _problem_text(problem):
    return tr(PROBLEM_KEYS[problem]) if problem in PROBLEM_KEYS else ""


def _label(entry):
    label = tr(LABEL_KEYS.get(entry["op"], "op_label_other"))
    return f"{label} {entry['detail']}".strip()


@route("/api/undo-history")
def api_undo_history(query):
    if getattr(state.OPTS, "no_undo", False):  # 記録していないので、履歴も元に戻す先も無い
        return {"entries": [], "can_undo": False, "can_redo": False, "next_undo": "", "next_redo": "", "pending": False}
    h = _load()
    _settle_pending(h)
    busy = bool(h["pending"]) or in_progress()  # アプリで始めた途中の操作と、コマンドラインで始めた途中の操作のどちらも、元に戻せない
    writable = bool(getattr(state, "WRITABLE", True))  # 読み取り専用のときは実行できない
    items = []
    for i, e in enumerate(h["entries"]):
        items.append({"id": e["id"], "label": _label(e), "time": e["ts"], "done": i < h["cursor"],
                      "undoable": e["undoable"], "problem": _problem_text(e.get("problem"))})
    cur = h["cursor"]
    return {
        "entries": list(reversed(items)),
        "can_undo": writable and cur > 0 and h["entries"][cur - 1]["undoable"] and not busy,
        "can_redo": writable and cur < len(h["entries"]) and not busy,
        "next_undo": _label(h["entries"][cur - 1]) if cur > 0 else "",
        "next_redo": _label(h["entries"][cur]) if cur < len(h["entries"]) else "",
        "pending": busy,
    }


def _move_api(direction, body, done_key, rescued_key):
    try:
        entry, overwritten = _move(direction, body.get("force") is True)
    except UserError as e:
        if e.key == "undo_worktree_changed":
            return {"worktree_changed": True, "message": str(e)}
        raise
    message = tr(done_key, op=_label(entry))
    if overwritten:
        message += " " + tr(rescued_key)
    return {"ok": True, "message": message}


@route("/api/undo", method="POST")
def api_undo(body):
    """直前の操作を元に戻す。作業ツリーが操作後から変わっているときは {worktree_changed: true} を返し、
    force=true で再実行すると上書きして戻す (上書きされる状態は「やり直し」で戻せる)。"""
    return _move_api(-1, body, "undo_done", "undo_rescued")


@route("/api/redo", method="POST")
def api_redo(body):
    return _move_api(1, body, "redo_done", "redo_rescued")


__all__ = ["cleanup", "IGNORED", "WRITE_OPS", "api_redo", "api_undo", "api_undo_history", "in_progress", "run", "settle_pending", "take", "write_op_for"]
