# git リポジトリではないフォルダを、ファイルマネージャとして開くとき (state.PLAIN_DIR) の処理。
# 一覧・検索は git を使わずフォルダを直接読む。ファイルの表示・編集・新規作成・移動・コピー・削除は、
# 作業ツリーのファイルと同じ経路 (query.files / engine.files) を使い、git に関わる部分だけを省く。
# git に依存する読み取り API は、履歴の無いリポジトリと同じ空の応答を返す (PLAIN_GET)。
import os
from . import app_state as state
from .i18n import UserError

WIP_HASH = "WIP"
FIND_SKIP_DIRS = (".git",)  # 検索で中に入らないフォルダ (入れ子のリポジトリの中身は大きいので)
GREP_FILE_LIMIT = 2_000_000  # 内容検索で読むファイルの大きさの上限 (バイト)
GREP_MAX_PER_FILE = 30


def _empty_list(extra=None):
    res = {"commits": [], "has_more": False, "total": 0}
    res.update(extra or {})
    return res


# git に依存する GET API の、フォルダ用の応答 (履歴の無いリポジトリの応答と同じ形)
PLAIN_GET = {
    "/api/head": lambda q: {"branch": None, "head": None, "merging": False},
    "/api/status": lambda q: {"staged": [], "unstaged": [], "untracked": [], "conflicts": [], "truncated": False,
                              "branch": "", "head": "", "merging": False, "rebasing": False, "applying": False,
                              "cherry_picking": False, "reverting": False, "stash_conflict": False},
    "/api/ref-labels": lambda q: {"labels": {}},
    "/api/branches": lambda q: _empty_list(),
    "/api/tags": lambda q: _empty_list(),
    "/api/stash-list": lambda q: _empty_list(),
    "/api/submodules": lambda q: _empty_list({"submodules": []}),
    "/api/remotes": lambda q: {"remotes": []},
    "/api/undo-history": lambda q: {"entries": [], "can_undo": False, "can_redo": False, "next_undo": "",
                                    "next_redo": "", "pending": False},
    "/api/prefs": lambda q: {"prefs": {}, "path": ""},
}
# フォルダで使える GET API (これ以外の /api/ は、git が必要なのでエラーにする)
PLAIN_GET_OK = {"/api/tree", "/api/tree-log", "/api/file", "/api/repo-grep", "/api/repo-find"}
# フォルダで使える POST API
PLAIN_POST_OK = {
    "/api/file-save", "/api/file-upload", "/api/file-create", "/api/dir-create", "/api/file-move",
    "/api/files-copy", "/api/files-delete", "/api/console-run", "/api/console-stop", "/api/console-dismiss",
    "/api/dup-window", "/api/open-editor", "/api/shutdown", "/api/restart",
}


def plain_get(path):
    """フォルダを開いているときの GET API の応答の関数。git が必要な API で、空の応答にできないものは UserError を投げる関数。"""
    stub = PLAIN_GET.get(path)
    if stub is not None:
        return stub
    if path in PLAIN_GET_OK or not path.startswith("/api/") or path in ("/api/console-output", "/api/console-jobs"):
        return None  # そのまま処理する

    def unavailable(q):
        raise UserError("plain_no_git")
    return unavailable


def check_plain_post(path):
    """フォルダを開いているとき、git が必要な書き込み API を断る。"""
    if state.PLAIN_DIR and path not in PLAIN_POST_OK:
        raise UserError("plain_no_git")


def plain_tree(path):
    """フォルダの一覧 (ファイル表示の作業ツリーと同じ形)。シンボリックリンクはファイルとして扱う (git と同じ)。"""
    from .query.files import worktree_target
    target = worktree_target(path)
    if path and (os.path.islink(target) or not os.path.isdir(target)):
        raise UserError("dir_not_found")
    entries = []
    try:
        with os.scandir(target) as it:
            for e in it:
                try:
                    is_dir = e.is_dir(follow_symlinks=False)
                    size = None if is_dir else e.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
                entries.append({"name": e.name, "type": "tree" if is_dir else "blob", "size": size, "mode": ""})
    except OSError as e:
        raise ValueError(str(e))
    entries.sort(key=lambda x: (x["type"] != "tree", x["name"].casefold(), x["name"]))
    return {"hash": WIP_HASH, "head": None, "path": path, "entries": entries}


def _walk_files(path):
    """path (ルートからの相対。"" はルート) の下のファイルの相対パスを順に返す。リンクの先へは入らない。"""
    from .query.files import worktree_target
    base = worktree_target(path)
    if not os.path.isdir(base):
        return
    for dirpath, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in FIND_SKIP_DIRS and not os.path.islink(os.path.join(dirpath, d)))
        rel = os.path.relpath(dirpath, state.REPO)
        prefix = "" if rel == "." else rel.replace(os.sep, "/") + "/"
        for name in sorted(files):
            yield prefix + name


def plain_find(pattern, path, ignore_case, max_hits):
    """ファイル名 (パス) の検索。"""
    needle = pattern.casefold() if ignore_case else pattern
    hits, truncated = [], False
    for p in _walk_files(path):
        if needle not in (p.casefold() if ignore_case else p):
            continue
        if len(hits) >= max_hits:
            truncated = True
            break
        hits.append({"path": p, "line": 1, "text": ""})
    return {"hits": hits, "truncated": truncated, "query": pattern, "path": path, "mode": "path"}


def plain_grep(pattern, path, ignore_case, max_hits):
    """ファイル内容の検索 (固定文字列)。バイナリ (NUL を含む) と大きなファイルは飛ばす。"""
    from .query.files import worktree_target
    needle = pattern.casefold() if ignore_case else pattern
    hits, truncated = [], False
    for p in _walk_files(path):
        target = worktree_target(p)
        try:
            if os.path.islink(target) or os.path.getsize(target) > GREP_FILE_LIMIT:
                continue
            with open(target, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        if b"\0" in raw:
            continue
        found = 0
        for n, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
            if needle not in (line.casefold() if ignore_case else line):
                continue
            if len(hits) >= max_hits:
                truncated = True
                break
            hits.append({"path": p, "line": n, "text": line[:500]})
            found += 1
            if found >= GREP_MAX_PER_FILE:
                break
        if truncated:
            break
    return {"hits": hits, "truncated": truncated, "query": pattern, "path": path}


__all__ = ["PLAIN_GET", "PLAIN_GET_OK", "PLAIN_POST_OK", "check_plain_post", "plain_find", "plain_get",
           "plain_grep", "plain_tree"]
