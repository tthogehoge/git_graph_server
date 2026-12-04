# リポジトリの状態を調べる低レベルの関数 (マージ中か、HEAD があるか、status / numstat の解析など)。
# 他の機能モジュールから共通で使われる。gitrun / i18n より上、機能モジュール (rebase, refops, wip ...) より下の層。
import os
import re
import subprocess
from . import app_state as state
from .gitrun import git, git_bytes, HASH_RE, resolve_commit

CONFLICT_CODES = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}

# git-dir の解決結果を REPO ごとにキャッシュし、MERGE_HEAD などの存在確認を
# プロセス起動なしのファイルチェックにする (Windows で効く)。
_git_dir_cache = (None, None)  # (repo, abs path)


def git_dir():
    """現在の state.REPO の git ディレクトリ (worktree 対応)。"""
    global _git_dir_cache
    repo_path = state.REPO
    if _git_dir_cache[0] != repo_path:
        from . import libgit
        if libgit.available():
            p = libgit.git_dir_path()
        else:
            p = git("rev-parse", "--git-dir").strip()
            if not os.path.isabs(p):
                p = os.path.normpath(os.path.join(repo_path, p))
        _git_dir_cache = (repo_path, p)
    return _git_dir_cache[1]


def git_path(*parts):
    """git ディレクトリ配下のパス。"""
    return os.path.join(git_dir(), *parts)


def is_merging():
    return os.path.isfile(git_path("MERGE_HEAD"))


def is_rebasing():
    """Detect rebase state; rebase-apply/applying belongs to git am instead."""
    if os.path.isdir(git_path("rebase-merge")):
        return True
    return (os.path.isdir(git_path("rebase-apply"))
            and not is_applying())


def is_applying():
    return os.path.isfile(git_path("rebase-apply", "applying"))


def is_cherry_picking():
    return os.path.isfile(git_path("CHERRY_PICK_HEAD"))


def is_reverting():
    return os.path.isfile(git_path("REVERT_HEAD"))


def is_operation_in_progress():
    return (is_merging() or is_rebasing() or is_applying()
            or is_cherry_picking() or is_reverting())


def prepared_commit_message():
    """マージ / cherry-pick / revert / リベース中に git が用意したコミットメッセージ。
    MERGE_MSG や rebase-merge/message を読む。# で始まる行 (Conflicts 一覧など) は除く。"""
    candidates = (
        git_path("MERGE_MSG"),
        git_path("rebase-merge", "message"),
        git_path("rebase-apply", "message"),
    )
    for path in candidates:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        lines = [ln for ln in text.splitlines() if not ln.startswith("#")]
        while lines and not lines[-1].strip():
            lines.pop()
        while lines and not lines[0].strip():
            lines.pop(0)
        msg = "\n".join(lines).strip()
        if msg:
            return msg
    return ""


def read_ref(ref):
    """refs/... を解決して object id を返す。無ければ ""。git プロセスは使わない。"""
    # loose ref (シンボリック ref は再帰)
    seen = set()
    while ref and ref not in seen:
        seen.add(ref)
        path = os.path.join(git_dir(), *ref.split("/"))
        try:
            with open(path, encoding="utf-8") as f:
                val = f.read().strip()
        except OSError:
            val = None
        if val is None:
            break
        if val.startswith("ref: "):
            ref = val[5:].strip()
            continue
        return val if HASH_RE.fullmatch(val) else ""
    # packed-refs
    try:
        with open(git_path("packed-refs"), encoding="utf-8") as f:
            for line in f:
                if not line or line[0] in " #^":
                    continue
                parts = line.split()
                if len(parts) >= 2 and parts[1] == ref and HASH_RE.fullmatch(parts[0]):
                    return parts[0]
    except OSError:
        pass
    return ""


def read_head():
    """(commit_hash, branch_name_or_empty)。git プロセスは使わない。HEAD が無い / 無効なら ("", "")。"""
    from . import libgit
    if libgit.available():
        return libgit.read_head()  # linked worktree でも正しく解決できる
    try:
        with open(git_path("HEAD"), encoding="utf-8") as f:
            line = f.read().strip()
    except OSError:
        return "", ""
    if line.startswith("ref: "):
        ref = line[5:].strip()
        branch = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ""
        return read_ref(ref), branch
    if HASH_RE.fullmatch(line):
        return line, ""
    return "", ""


def paths_in_head(paths):
    """paths のうち HEAD に存在するもの。"""
    found = set()
    if not has_head():
        return found
    from . import libgit
    if libgit.available():
        return libgit.paths_in_tree("HEAD", paths)
    for i in range(0, len(paths), 200):
        out = git_bytes("ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *paths[i:i + 200], literal=True)
        found.update(x for x in out.decode("utf-8", errors="replace").split("\0") if x)
    return found


def has_head():
    """HEAD がコミットを指しているか。.git を読むだけ (プロセス起動なし)。"""
    h, _ = read_head()
    return bool(h)


def has_parent():
    """HEAD に親があるか。ルートコミットなら False。"""
    h, _ = read_head()
    if not h:
        return False
    from . import libgit
    if libgit.available():
        return bool(libgit.commit_parents(h))
    try:
        return bool(git("log", "-1", "--format=%P", h).strip())
    except subprocess.CalledProcessError:
        return False


def branch_config(branch, key):
    return git_config(f"branch.{branch}.{key}")


def read_status_raw():
    """互換用: porcelain 文字列。可能なら status_lists() を直接使うこと。"""
    return git("status", "--porcelain=v1", "-z", "--untracked-files=all")


def status_lists(limit=5000):
    """作業ツリー状態。pygit2 があればプロセスなし、なければ porcelain を parse。"""
    from . import libgit
    if libgit.available():
        return libgit.status_lists(limit=limit)
    return parse_status(read_status_raw(), limit=limit)


def parse_status(raw, limit=5000):
    """git status --porcelain=v1 -z を ステージ済み / 未ステージ / 未追跡 / 競合 に分ける (パスはリポジトリルート基準)。"""
    res = {"staged": [], "unstaged": [], "untracked": [], "conflicts": [], "truncated": False}
    toks = raw.split("\0")
    i = n = 0
    while i < len(toks):
        t = toks[i]
        i += 1
        if len(t) < 4 or t[2] != " ":
            continue
        xy, path = t[:2], t[3:]
        old = None
        if "R" in xy or "C" in xy:  # リネーム/コピーは続くトークンが元のパス
            old = toks[i] if i < len(toks) else None
            i += 1
        if xy == "!!":
            continue
        n += 1
        if n > limit:
            res["truncated"] = True
            break
        if xy == "??":
            res["untracked"].append({"path": path, "st": "?", "label": "new_file"})  # label は翻訳キー (画面側で翻訳する)
        elif xy in CONFLICT_CODES:
            res["conflicts"].append({"path": path, "st": "U", "label": "label_conflict"})
        else:
            x, y = xy[0], xy[1]
            if x != " ":
                res["staged"].append({"path": path, "old_path": old if x in "RC" else None, "st": x})
            if y != " ":
                res["unstaged"].append({"path": path, "old_path": None, "st": y})
    return res


def commit_info(h):
    if not HASH_RE.fullmatch(h):
        raise ValueError("bad hash")
    o = git("show", "-s", "--date=iso", "--format=%H%x1f%an <%ae>%x1f%ad%x1f%P%x1f%B", h, "--")
    full, author, date, par, msg = (o.split("\x1f", 4) + [""] * 5)[:5]
    return {"hash": full, "author": author, "date": date, "parents": par.split(),
            "message": msg.strip()}


def parse_numstat(raw):
    """--numstat -z の出力を [{path, old_path, added, deleted}] にする (バイナリは None)。"""
    toks = raw.split("\0")
    files, i = [], 0
    while i < len(toks):
        t = toks[i].lstrip("\n")
        if not t:
            i += 1
            continue
        a, d, path = (t.split("\t", 2) + ["", ""])[:3]
        old = None
        if path == "":  # リネーム: 続く2トークンが 旧パス, 新パス
            old, path = toks[i + 1], toks[i + 2]
            i += 3
        else:
            i += 1
        files.append({"path": path, "old_path": old,
                      "added": None if a == "-" else int(a),
                      "deleted": None if d == "-" else int(d)})
    return files


def parse_raw_and_numstat(raw):
    """`git diff --raw --numstat -z` の出力を (name_status辞書, numstatリスト) に分ける。
    name_status: {新パス: (種類文字, 旧パス or None)} — parse_name_status と同じ形。
    1 回の git 呼び出しで status 文字と行数の両方を取るために使う。"""
    toks = raw.split("\0")
    letters, i = {}, 0
    while i < len(toks):
        t = toks[i].lstrip("\n")
        if not t:
            i += 1
            continue
        if not t.startswith(":"):  # raw 部は ':' で始まる。終わったら numstat
            break
        status = t.split()[-1]  # M / A / D / R100 / C50 ...
        st = status[0]
        if st in "RC":
            if i + 2 >= len(toks):
                break
            old_path, path = toks[i + 1], toks[i + 2]
            letters[path] = (st, old_path)
            i += 3
        else:
            if i + 1 >= len(toks):
                break
            path = toks[i + 1]
            letters[path] = (st, None)
            i += 2
    return letters, parse_numstat("\0".join(toks[i:]))


def diff_name_numstat(*rev_and_paths):
    """`git diff --raw --numstat -z -M ...` 相当。(name_status, numstat) を返す。
    pygit2 が使え、典型的な形 (base / base HEAD) ならプロセスなし。"""
    from . import libgit
    if libgit.available():
        args = list(rev_and_paths)
        if args and args[-1] == "--":
            args = args[:-1]
        if len(args) == 1:
            return libgit.diff_name_numstat_trees(args[0], None)
        if len(args) == 2:
            return libgit.diff_name_numstat_trees(args[0], args[1])
    raw = git("diff", "--raw", "--numstat", "-z", "-M", *rev_and_paths)
    return parse_raw_and_numstat(raw)



def commit_refs(h):
    """指定したコミットを指しているローカルブランチとリモート追跡ブランチ (名前順) と、いま checkout しているブランチ。
    グラフ以外の画面 (ファイル表示・差分) が、チェックアウトの選択肢を作るのに使う。"""
    full = resolve_commit(h)
    refs = git("for-each-ref", "--points-at", full, "--format=%(refname)", "refs/heads", "refs/remotes").splitlines()
    local = sorted(r.removeprefix("refs/heads/") for r in refs if r.startswith("refs/heads/"))
    remote = sorted(r.removeprefix("refs/remotes/") for r in refs if r.startswith("refs/remotes/") and not r.endswith("/HEAD"))
    return {"local": local, "remote": remote, "current": head_state()["branch"]}


def head_state():
    """現在のブランチ名 (切り離されていれば None)、HEAD のコミット (まだコミットが無ければ None)、git 操作の途中かどうか。
    ブランチ名とコミットは .git/HEAD を読むだけ (プロセス起動なし)。"""
    head, branch = read_head()
    return {"branch": branch or None, "head": head or None,
            "merging": is_operation_in_progress() if state.HAS_WORKTREE else False}


def amend_base():
    """amend 後のコミットの親 (HEAD^)。最初のコミットなら空ツリー。"""
    from . import libgit
    head, _ = read_head()
    if libgit.available():
        if not head:
            return libgit.EMPTY_TREE
        parents = libgit.commit_parents(head)
        return parents[0] if parents else libgit.EMPTY_TREE
    if not head:
        return git("hash-object", "-t", "tree", "/dev/null").strip()
    try:
        parents = git("log", "-1", "--format=%P", head).strip()
    except subprocess.CalledProcessError:
        return git("hash-object", "-t", "tree", "/dev/null").strip()
    if not parents:
        return git("hash-object", "-t", "tree", "/dev/null").strip()
    return parents.split()[0]


def parse_name_status(raw):
    """--name-status -z の出力を {新しいパス: (変更の種類(M/A/D/R...), 元のパス or None)} にする。"""
    toks = raw.split("\0")
    out, i = {}, 0
    while i < len(toks):
        t = toks[i].lstrip("\n")
        if not t:
            i += 1
            continue
        if t[0] in "RC":
            if i + 2 >= len(toks):
                break
            out[toks[i + 2]] = (t[0], toks[i + 1])
            i += 3
        else:
            if i + 1 >= len(toks):
                break
            out[toks[i + 1]] = (t[0], None)
            i += 2
    return out

def amend_head_changes(base):
    """直前のコミット (HEAD) が変更したファイル {新しいパス: 元のパス or None}。"""
    from . import libgit
    if libgit.available():
        letters, _ = libgit.diff_name_numstat_trees(base, "HEAD")
        return {path: old for path, (_, old) in letters.items()}
    names = parse_name_status(git("diff", "--name-status", "-z", "-M", base, "HEAD", "--"))
    return {path: old for path, (_, old) in names.items()}

def addable_paths(paths, step=200):
    """add -A できるパスだけにする。作業ツリーにもインデックスにも無いパス (直前のコミットで git rm 済みのファイルなど) は、
    add -A が「pathspec が見つからない」で失敗する。そのパスはインデックスの状態のままコミットに入る。"""
    paths = sorted(paths)
    from . import libgit
    if libgit.available():
        in_index = libgit.index_contains(paths)
        return [p for p in paths if p in in_index or os.path.lexists(os.path.join(state.REPO, p))]
    in_index = set()
    for i in range(0, len(paths), step):
        out = git("ls-files", "-z", "--", *paths[i:i + step], literal=True)
        in_index.update(p for p in out.split("\0") if p)
    return [p for p in paths if p in in_index or os.path.lexists(os.path.join(state.REPO, p))]

def refs_snapshot():
    from . import libgit
    if libgit.available():
        return libgit.refs_snapshot(("refs/remotes", "refs/tags"))
    r = subprocess.run(["git", "-C", state.REPO, "for-each-ref", "--format=%(objectname) %(refname)", "refs/remotes", "refs/tags"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    return {name: oid for oid, _, name in (ln.partition(" ") for ln in r.stdout.splitlines())}

def count_changed_refs(before, after):
    return sum(1 for k in set(before) | set(after) if before.get(k) != after.get(k))

def upstream_of_head():
    from . import libgit
    if libgit.available():
        return libgit.upstream_of_head()
    r = subprocess.run(["git", "-C", state.REPO, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    return r.stdout.strip() if r.returncode == 0 else None

def list_remotes():
    """登録済みのリモート [{name, url}] (url は fetch 用)。"""
    from . import libgit
    if libgit.available():
        return [{"name": n, "url": u} for n, u in libgit.remotes_list()]
    out = {}
    for line in git("remote", "-v").splitlines():
        m = re.fullmatch(r"(\S+)\t(.*) \((fetch|push)\)", line)
        if m and (m.group(3) == "fetch" or m.group(1) not in out):
            out[m.group(1)] = m.group(2)
    for name in git("remote").split():  # url が無いリモートも出す
        out.setdefault(name, "")
    return [{"name": n, "url": u} for n, u in out.items()]

def list_local_branches():
    """ローカルブランチ名 (大文字小文字を無視した名前順)。"""
    refs = git("for-each-ref", "--format=%(refname)", "refs/heads").splitlines()
    return sorted((r.removeprefix("refs/heads/") for r in refs if r.startswith("refs/heads/")), key=lambda b: (b.casefold(), b))

def git_config(key):
    from . import libgit
    if libgit.available():
        value = libgit.config_get(key)
        return value.strip() if value is not None else None
    r = subprocess.run(["git", "-C", state.REPO, "config", "--get", key],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    return r.stdout.strip() if r.returncode == 0 else None

STASH_MARKER = "git_graph_stash_apply"  # 以前の版が .git に作っていた目印のファイル名 (いまはメモリ上だけで持つ。古いものを消すためだけに残す)

_STASH_MARKERS = {}  # リポジトリのパス -> {"stash", "action"}。stash の apply / pop が競合したときの目印 (どの stash を適用したか)。メモリ上だけ


def set_stash_marker(commit, action):
    """stash の適用が競合したことを覚えておく (WIP に「中断」を出し、中断で適用前の状態に戻すために使う)。
    ファイルは作らない (.git も一時ディレクトリも汚さない)。アプリを終了すると消え、再起動後は「中断」は出ない (競合そのものは残る)。"""
    _STASH_MARKERS[state.REPO] = {"stash": commit, "action": action}


def clear_stash_marker():
    _STASH_MARKERS.pop(state.REPO, None)
    try:
        os.remove(git_path(STASH_MARKER))  # 以前の版が .git に残したものも片付ける
    except OSError:
        pass


def stash_conflict_state():
    """stash の apply / pop が競合したまま残っているときの {"stash": 適用した stash のコミット, "action"}。
    競合が解決済み (未解決の競合ファイルがない) なら None (目印が古いだけなので無視する)。"""
    marker = _STASH_MARKERS.get(state.REPO)
    if not marker or not HASH_RE.fullmatch(str(marker.get("stash", ""))):
        return None
    marker = dict(marker)
    from . import libgit
    if libgit.available():
        return marker if libgit.has_conflicts() else None
    unmerged = subprocess.run(["git", "-C", state.REPO, "diff", "--name-only", "--diff-filter=U"],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", check=False).stdout.strip()
    return marker if unmerged else None


__all__ = [
    "CONFLICT_CODES",
    "addable_paths",
    "count_changed_refs",
    "git_config",
    "git_dir",
    "git_path",
    "list_local_branches",
    "list_remotes",
    "refs_snapshot",
    "STASH_MARKER",
    "stash_conflict_state",
    "set_stash_marker",
    "clear_stash_marker",
    "upstream_of_head",
    "amend_base",
    "amend_head_changes",
    "commit_refs",
    "head_state",
    "parse_name_status",
    "prepared_commit_message",
    "branch_config",
    "commit_info",
    "has_head",
    "read_ref",
    "read_head",
    "has_parent",
    "is_cherry_picking",
    "is_merging",
    "is_applying",
    "is_operation_in_progress",
    "is_rebasing",
    "is_reverting",
    "parse_numstat",
    "parse_raw_and_numstat",
    "diff_name_numstat",
    "parse_status",
    "paths_in_head",
    "read_status_raw",
    "status_lists",
]
