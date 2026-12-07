# ファイルツリー・内容・blame の読み取り。
# HTTP や画面文言は知らない。path の検証と git / 作業ツリーからの取得を行う。
import hashlib
import os
import queue
import shutil
import subprocess
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from .. import app_state as state
from .. import tmpdir
from ..gitrun import git, git_bytes, resolve_commit
from .. import libgit
from .. import plain
from ..gitstate import CONFLICT_CODES
from ..i18n import tr, UserError
from ..textcodec import decode_text, edit_info

FILE_CONTENT_LIMIT = 2_000_000
WIP_HASH = "WIP"  # /files?hash=WIP で作業ツリーのファイルを表示する


# 画像として表示できる拡張子 → MIME (内容表示用。SVG はスクリプトを含み得るので除外)
_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".avif": "image/avif",
}


def image_mime(path):
    """path が画像なら MIME タイプ、そうでなければ None。"""
    if not path:
        return None
    i = path.rfind(".")
    if i < 0:
        return None
    return _IMAGE_MIME.get(path[i:].lower())


def pdf_mime(path):
    """path が PDF なら application/pdf、そうでなければ None。"""
    if not path:
        return None
    i = path.rfind(".")
    if i < 0:
        return None
    return "application/pdf" if path[i:].lower() == ".pdf" else None


def preview_mime(path):
    """インライン表示用の MIME (画像または PDF)。"""
    return image_mime(path) or pdf_mime(path)


def attach_image_info(res, path):
    """バイナリの画像 / PDF なら image または pdf と mime を付ける (表示側が /raw で読み出す)。"""
    if not res.get("binary"):
        return res
    if pdf_mime(path):
        res["pdf"] = True
        res["mime"] = "application/pdf"
        return res
    mime = image_mime(path)
    if mime:
        res["image"] = True
        res["mime"] = mime
    return res



def validate_file_path(path, allow_empty=True):
    """リポジトリルートからの相対パスとして安全な形にする。"""
    if "\0" in path or (not allow_empty and not path) or path.startswith("/"):
        raise ValueError("bad path")
    parts = path.split("/") if path else []
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError("bad path")
    return path

def is_wip(q):
    return q.get("hash", [""])[0] == WIP_HASH

def wip_head():
    """作業ツリー表示でファイルのログに使う HEAD のハッシュ。コミットがまだなければ None。"""
    r = subprocess.run(["git", "-C", state.REPO, "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
                       capture_output=True, text=True, check=False)
    return r.stdout.strip() or None

def worktree_target(path):
    """作業ツリー内のパスを絶対パスにする。シンボリックリンクなどでリポジトリの外に出るものは拒否する。"""
    if not (state.HAS_WORKTREE or state.PLAIN_DIR):
        raise UserError("wip_files_no_worktree")
    if "\\" in path or path.split("/")[0].lower() == ".git":
        raise ValueError("bad path")
    root = os.path.realpath(state.REPO)
    target = os.path.join(root, *path.split("/")) if path else root
    parent = os.path.realpath(os.path.dirname(target)) if path else root
    try:
        inside = os.path.commonpath([root, parent]) == root
    except ValueError:  # 別ドライブなど
        inside = False
    if not inside:
        raise ValueError("bad path")
    return target

def status_mark(xy):
    """git status の XY を、一覧に出す1文字の印にする (競合 U / 未追跡 ? / 追加 A / 削除 D / リネーム R / 変更 M)。"""
    if xy == "??":
        return "?"
    if xy in CONFLICT_CODES:
        return "U"
    for mark in "ARDC":
        if mark in xy:
            return "R" if mark == "C" else mark
    return "M"

def wip_status_marks(prefix):
    """prefix 以下の変更を {パス: (印, XY)} で返す。"""
    raw = git("status", "--porcelain=v1", "-z", "--untracked-files=all", "--", prefix or ".", literal=True)
    toks, out, i = raw.split("\0"), {}, 0
    while i < len(toks):
        t = toks[i]
        i += 1
        if len(t) < 4 or t[2] != " ":
            continue
        xy, p = t[:2], t[3:]
        if "R" in xy or "C" in xy:  # リネーム/コピーは続くトークンが元のパス
            i += 1
        if xy != "!!":
            out[p] = (status_mark(xy), xy)
    return out

def wip_tree(path):
    """作業ツリーのディレクトリ一覧。git に管理されているファイルと、無視されていない未追跡ファイルを出す。"""
    target = worktree_target(path)
    if path and (os.path.islink(target) or not os.path.isdir(target)):
        raise UserError("dir_not_found")
    prefix = path + "/" if path else ""
    args = ["ls-files", "-z", "--cached", "--others", "--exclude-standard", "--full-name"]
    raw = git(*args, "--", prefix or ".", literal=True)
    names = {}
    for item in raw.split("\0"):
        if not item or not item.startswith(prefix):
            continue
        rest = item[len(prefix):]
        name, sep, _ = rest.partition("/")
        if sep:
            names[name] = "tree"
        else:
            names.setdefault(name, "blob")
    marks, dir_marks = wip_status_marks(prefix), {}
    for p, (mark, _) in marks.items():
        if not p.startswith(prefix) or "/" not in p[len(prefix):]:
            continue
        dir_marks.setdefault(p[len(prefix):].split("/", 1)[0], set()).add(mark)
    entries = []
    for name, kind in names.items():
        full = os.path.join(target, name)
        if not os.path.lexists(full):  # 削除済み (まだコミットしていない) のファイル
            continue
        size = None
        if kind == "blob":
            if os.path.isdir(full) and not os.path.islink(full):
                kind = "commit"  # サブモジュール
            else:
                size = os.lstat(full).st_size
        entry = {"name": name, "type": kind, "size": size, "mode": ""}
        if kind == "tree" and name in dir_marks:  # 中に変更があるディレクトリ: 競合 > 未追跡のみ > 変更 の順
            m = dir_marks[name]
            entry["st"] = "U" if "U" in m else "?" if m == {"?"} else "M"
        elif (prefix + name) in marks:
            entry["st"], entry["xy"] = marks[prefix + name]
        entries.append(entry)
    return {"hash": WIP_HASH, "head": wip_head(), "path": path,
            "entries": sorted(entries, key=lambda x: (x["type"] != "tree", x["name"]))}

def wip_file(path):
    target = worktree_target(path)
    if os.path.islink(target):  # git と同じく、リンク先のパスを内容として扱う
        raw = os.fsencode(os.readlink(target))
    elif os.path.isfile(target):
        with open(target, "rb") as f:
            raw = f.read(FILE_CONTENT_LIMIT + 1)
    else:
        raise not_a_file(None, path)
    truncated = len(raw) > FILE_CONTENT_LIMIT
    data = raw[:FILE_CONTENT_LIMIT]
    text, encoding = decode_text(data, truncated)
    size = len(raw) if os.path.islink(target) else os.path.getsize(target)
    res = {"hash": WIP_HASH, "path": path, "content": text or "", "encoding": encoding,
           "binary": text is None, "truncated": truncated, "size": size,
           "sha": hashlib.sha256(raw).hexdigest()}
    if os.path.islink(target):
        res.update(editable=False, edit_reason="edit_symlink")
    else:
        res.update(edit_info(raw, text, encoding, truncated))
    return attach_image_info(res, path)


def not_a_file(commit, path):
    """path がファイルでないときの UserError。submodule (gitlink) なら、そう分かる文言にする。
    commit が None のときは、インデックスで調べる (作業ツリーの表示)。"""
    try:
        if commit:
            out = git("ls-tree", "-z", commit, "--", path, literal=True)
        else:
            out = git("ls-files", "-s", "-z", "--", path, literal=True)
    except subprocess.CalledProcessError:
        return UserError("not_a_file")
    return UserError("is_submodule" if out.startswith("160000 ") else "not_a_file")


def tree(hash_, path=""):
    """コミットまたは WIP のディレクトリ一覧。"""
    path = validate_file_path(path)
    if state.PLAIN_DIR:
        if hash_ != WIP_HASH:
            raise UserError("plain_no_git")
        return plain.plain_tree(path)
    if hash_ == WIP_HASH:
        return wip_tree(path)
    h = resolve_commit(hash_)
    # pygit2 の Blob.size はオブジェクト全体を読み込むため、大きいファイルがあるディレクトリで遅い。
    # ls-tree -l はヘッダだけでサイズを返すので、ここは 1 回だけ git を起動する方が速い。
    treeish = h if not path else h + ":" + path
    try:
        raw = git("ls-tree", "-z", "-l", treeish)
    except subprocess.CalledProcessError:
        raise UserError("dir_not_found")
    entries = []
    for item in raw.split("\0"):
        if not item:
            continue
        head, name = item.split("\t", 1)
        mode, kind, obj, size = (head.split() + [""])[:4]
        entry = {"name": name, "type": kind, "size": None if size == "-" else int(size), "mode": mode}
        if kind == "commit":  # submodule: 記録されているコミット (画面が、submodule のファイル表示をそのコミットで開く)
            entry["sha"] = obj
        entries.append(entry)
    return {"hash": h, "path": path, "entries": sorted(entries, key=lambda x: (x["type"] != "tree", x["name"]))}



TREE_LOG_MAX_COMMITS = 20000  # 各項目の最終コミットを探すために、新しい方から調べるコミット数の上限
TREE_LOG_MAX_SECONDS = 10     # 同、かかる時間の上限 (大きなリポジトリで、変更のない古い項目があっても画面を待たせすぎない)
TREE_LOG_EVENT_INTERVAL = 0.05  # 見つかった項目を、画面へまとめて知らせる間隔 (秒)
TREE_LOG_READ_SIZE = 65536      # git log の出力を 1 回に読む量 (読むたびに、見つかった項目を知らせるか判断する)
TREE_LOG_HEARTBEAT = 0.5        # git log が何も出さないまま調べている間も、この間隔で合図 ({}) を返す (受け取る側が切れていたら、気づいて調べるのをやめられる)
TREE_LOG_CACHE_SIZE = 64        # 調べ終えた結果を覚えておく数 (ディレクトリ × コミット)
_TREE_LOG_CACHE = OrderedDict()  # (リポジトリ, コミット, パス) -> {項目名: コミットの情報}。調べ終えた結果だけ。コミットのハッシュは不変なので、古くなって無効にする必要はない
_TREE_LOG_LOCK = threading.Lock()


def clear_tree_log_cache():
    with _TREE_LOG_LOCK:
        _TREE_LOG_CACHE.clear()


def _tree_log_untracked(entry):
    """作業ツリー表示で、まだコミットに入っていない項目 (最終コミットを探しても見つからない)。"""
    return entry.get("st") == "?" or entry.get("xy", "")[:1] in ("?", "A")


def tree_log_events(hash_, path=""):
    """ディレクトリの各項目を最後に変更したコミットを、見つかった分から順に返す (画面が、全部が揃うのを待たずに出せる)。
    {"commits": {項目名: [ハッシュ, 短縮ハッシュ, 作者, 日付, 件名]}} を何度か返し、最後に {"hash", "path", "complete"} を返す
    (complete: 上限に達せず調べ終えたか)。
    項目ごとに git log を起動せず、git log --name-only を 1 回だけ新しい方から読み、全項目が見つかった時点で止める。
    新しい項目はすぐ見つかるので、大きなリポジトリで古い項目が残っていても、ほとんどの項目は最初の数十ミリ秒で出せる。
    WIP (作業ツリー) は HEAD までの履歴で調べる。調べ終えた結果は覚えておき、同じコミットの同じディレクトリはすぐ返す。
    何も見つからないまま調べている間も、TREE_LOG_HEARTBEAT ごとに {} を返す (受け取る側が切れたことに、すぐ気づいて止められる)。
    受け取る側が途中でやめたら (close)、git log もそこで止める。"""
    path = validate_file_path(path)
    if state.PLAIN_DIR:  # git が無いので、最終コミットは無い
        yield {"hash": WIP_HASH, "path": path, "complete": True}
        return
    listing = tree(hash_, path)
    rev = wip_head() if listing["hash"] == WIP_HASH else listing["hash"]
    wanted = {e["name"] for e in listing["entries"] if not _tree_log_untracked(e)}
    done = {"hash": listing["hash"], "path": path, "complete": True}
    if not rev or not wanted:
        yield done
        return
    key = (state.REPO, rev, path)
    with _TREE_LOG_LOCK:
        cached = _TREE_LOG_CACHE.get(key)
        if cached is not None and wanted <= cached.keys():
            _TREE_LOG_CACHE.move_to_end(key)
        else:
            cached = None
    if cached is not None:
        yield {"commits": {name: cached[name] for name in wanted}}
        yield done
        return
    prefix = path + "/" if path else ""
    args = ["git", "-C", state.REPO, "log", "-z", "--cc", "--no-renames", "--name-only", "--date=short",
            "--format=%x01%H%x1f%h%x1f%an%x1f%ad%x1f%s", rev, "--"]
    if path:
        args.append(path)
    found, pending, cur, scanned, started = {}, {}, None, 0, time.monotonic()
    last_event = started
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env=dict(os.environ, GIT_LITERAL_PATHSPECS="1"))
    chunks = queue.Queue()  # git log の出力。別のスレッドで読み、出力が止まっている間も合図を返せるようにする

    def read_output():
        try:
            while True:
                data = proc.stdout.read(TREE_LOG_READ_SIZE)
                chunks.put(data)
                if not data:
                    return
        except (OSError, ValueError):  # こちらが kill / close した
            chunks.put(b"")
    threading.Thread(target=read_output, daemon=True).start()
    stopped = limited = False  # stopped: 読むのをやめた / limited: 全項目が見つからないまま上限でやめた
    try:
        buf, first_name = b"", False
        while not stopped:
            try:
                chunk = chunks.get(timeout=TREE_LOG_HEARTBEAT)
            except queue.Empty:  # 出力が止まっている (パスで絞った探索で、変更のないコミットが続くときなど)
                if time.monotonic() - started > TREE_LOG_MAX_SECONDS:
                    stopped = limited = True
                    break
                yield {}  # 合図。受け取る側が切れていれば、ここで書き込みに失敗して止まる
                continue
            buf += chunk
            tokens = buf.split(b"\0")
            buf = b"" if not chunk else tokens.pop()  # 最後は途中で切れているかもしれない (終端ならすべて処理する)
            for tok in tokens:
                if tok.startswith(b"\x01"):  # コミットの見出し
                    scanned += 1
                    if scanned > TREE_LOG_MAX_COMMITS or time.monotonic() - started > TREE_LOG_MAX_SECONDS:
                        stopped = limited = True
                        break
                    parts = tok[1:].decode("utf-8", errors="replace").split("\x1f", 4)
                    cur = parts if len(parts) == 5 else None
                    first_name = True
                    continue
                if first_name and tok.startswith(b"\n"):  # 見出しと最初のファイル名の間の改行
                    tok = tok[1:]
                first_name = False
                if not tok or cur is None:
                    continue
                name = tok.decode("utf-8", errors="replace")
                if not name.startswith(prefix):
                    continue
                entry = name[len(prefix):].split("/", 1)[0]
                if entry in wanted and entry not in found:
                    found[entry] = pending[entry] = cur
                    if len(found) == len(wanted):
                        stopped = True
                        break
            now = time.monotonic()
            if pending and (stopped or not chunk or now - last_event >= TREE_LOG_EVENT_INTERVAL):
                batch, pending, last_event = pending, {}, now
                yield {"commits": batch}
            if not chunk:
                break
    finally:
        proc.kill()
        proc.stdout.close()
        proc.wait()
    if pending:
        yield {"commits": pending}
    if not limited:  # 上限でやめた結果は覚えない (時間の上限は、そのときの負荷で変わる)
        with _TREE_LOG_LOCK:
            _TREE_LOG_CACHE[key] = found
            _TREE_LOG_CACHE.move_to_end(key)
            while len(_TREE_LOG_CACHE) > TREE_LOG_CACHE_SIZE:
                _TREE_LOG_CACHE.popitem(last=False)
    done["complete"] = not limited
    yield done


def tree_log(hash_, path=""):
    """ディレクトリの各項目を最後に変更したコミットを、全部まとめて返す。
    {"hash", "path", "commits": {項目名: [ハッシュ, 短縮ハッシュ, 作者, 日付, 件名]}, "complete": 上限に達せず調べ終えたか}。"""
    res = {"commits": {}}
    for event in tree_log_events(hash_, path):
        res["commits"].update(event.get("commits", {}))
        res.update({k: v for k, v in event.items() if k != "commits"})
    return {"hash": res["hash"], "path": res["path"], "commits": res["commits"], "complete": res["complete"]}


def file_content(hash_, path):
    """コミットまたは WIP のファイル内容。"""
    path = validate_file_path(path, allow_empty=False)
    if hash_ == WIP_HASH:
        return wip_file(path)
    h = resolve_commit(hash_)
    spec = h + ":" + path
    if libgit.available():
        kind, raw = libgit.blob_at(spec)
    else:
        try:
            kind = git("cat-file", "-t", spec).strip()
        except subprocess.CalledProcessError:  # submodule のコミットは、このリポジトリには無い
            kind = ""
        raw = subprocess.check_output(["git", "-C", state.REPO, "cat-file", "blob", spec]) if kind == "blob" else None
    if kind != "blob" or raw is None:
        raise not_a_file(h, path)
    truncated = len(raw) > FILE_CONTENT_LIMIT
    data = raw[:FILE_CONTENT_LIMIT]
    text, encoding = decode_text(data, truncated)
    res = {"hash": h, "path": path, "content": text or "", "encoding": encoding,
           "binary": text is None, "truncated": truncated, "size": len(raw)}
    return attach_image_info(res, path)


def blame(hash_, path):
    """コミットまたは WIP の blame。
    行の内容はファイル表示と同じ textcodec.decode_text でデコードする
    (git blame の出力を UTF-8 前提で読むと Shift_JIS などが文字化けするため)。
    libgit 経路は libgit.blame_lines 側で同様に処理済み。
    """
    path = validate_file_path(path, allow_empty=False)
    if hash_ == WIP_HASH:  # 作業ツリーの内容を blame する。未コミットの行はハッシュが 0000000 になる
        worktree_target(path)
        h = WIP_HASH
        r = subprocess.run(["git", "-C", state.REPO, "blame", "--line-porcelain", "--", path],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env=dict(os.environ, GIT_LITERAL_PATHSPECS="1"), check=False)
        if r.returncode != 0:
            raise UserError("wip_blame_untracked", path=path)
        out = r.stdout
    else:
        h = resolve_commit(hash_)
        if libgit.available():
            lines = libgit.blame_lines(path, h)
            if lines is not None:
                return {"hash": h, "path": path, "lines": lines}
        out = git("blame", "--line-porcelain", h, "--", path, literal=True)
    # ファイル表示と同じデコードで内容を得る (blame の porcelain 本文は使わない)
    if hash_ == WIP_HASH:
        target = worktree_target(path)
        if os.path.islink(target):
            raw = os.fsencode(os.readlink(target))
        elif os.path.isfile(target):
            with open(target, "rb") as f:
                raw = f.read(FILE_CONTENT_LIMIT + 1)
        else:
            raw = b""
    else:
        try:
            raw = git_bytes("cat-file", "blob", h + ":" + path, literal=True)
        except subprocess.CalledProcessError:
            raw = b""
    truncated = len(raw) > FILE_CONTENT_LIMIT
    text, _encoding = decode_text(raw[:FILE_CONTENT_LIMIT], truncated)
    if text is None:
        content_lines = []
    else:
        # git は \n だけを行区切りにする (libgit.blame_lines と同じ)
        content_lines = text.split("\n")
        if content_lines and content_lines[-1] == "":
            content_lines.pop()
        content_lines = [ln[:-1] if ln.endswith("\r") else ln for ln in content_lines]
    raw_lines = out.splitlines()
    lines, i = [], 0
    while i < len(raw_lines):
        header = raw_lines[i].split()
        if len(header) < 3:
            raise ValueError("bad blame output")
        commit, line_no = header[0], int(header[2])
        author, author_time, author_tz, subject = "", "", "+0000", ""
        i += 1
        while i < len(raw_lines) and not raw_lines[i].startswith("\t"):
            item = raw_lines[i]
            if item.startswith("author "):
                author = item[7:]
            elif item.startswith("author-time "):
                author_time = item[12:]
            elif item.startswith("author-tz "):
                author_tz = item[10:]
            elif item.startswith("summary "):
                subject = item[8:]
            i += 1
        if i >= len(raw_lines):
            raise ValueError("bad blame output")
        offset = int(author_tz[1:3]) * 60 + int(author_tz[3:5])
        if author_tz[0] == "-":
            offset = -offset
        date = datetime.fromtimestamp(
            int(author_time), timezone(timedelta(minutes=offset))
        ).date().isoformat()
        idx = len(lines)
        content = content_lines[idx] if idx < len(content_lines) else ""
        lines.append({"hash": commit, "line": line_no, "author": author,
                      "date": date, "subject": subject, "content": content})
        i += 1
    return {"hash": h, "path": path, "lines": lines}



def _git_raw(*args, env=None):
    r = subprocess.run(["git", "-C", state.REPO, *args], capture_output=True, env=env, check=False)
    if r.returncode != 0:
        raise ValueError(r.stderr.decode("utf-8", "replace").strip() or tr("git_command_failed"))
    return r.stdout


def file_bytes(hash_, path):
    """ダウンロードするファイルを (ファイル名, バイト列) で返す。コミットのファイルは変換せず、そのままの blob を返す。"""
    path = validate_file_path(path, allow_empty=False)
    if hash_ == WIP_HASH:
        target = worktree_target(path)
        if os.path.islink(target):  # 表示と同じく、リンク先のパスを内容として扱う
            raw = os.fsencode(os.readlink(target))
        elif os.path.isfile(target):
            with open(target, "rb") as f:
                raw = f.read()
        else:
            raise not_a_file(None, path)
    else:
        h = resolve_commit(hash_)
        spec = h + ":" + path
        if libgit.available():
            kind, raw = libgit.blob_at(spec)
            if kind != "blob" or raw is None:
                raise not_a_file(h, path)
        else:
            try:
                kind = git("cat-file", "-t", spec).strip()
            except subprocess.CalledProcessError:  # submodule のコミットは、このリポジトリには無い
                kind = ""
            if kind != "blob":
                raise not_a_file(h, path)
            raw = subprocess.check_output(["git", "-C", state.REPO, "cat-file", "blob", spec])
    return path.rsplit("/", 1)[-1], raw


def archive_bytes(hash_, fmt):
    """git archive でコミットのツリーを tar / zip にする。(ファイル名, バイト列)。
    hash_ が WIP または空なら HEAD。作業ツリーの未コミット変更は含まない。"""
    if state.PLAIN_DIR:
        raise UserError("plain_no_git")
    fmt = (fmt or "zip").lower()
    if fmt in ("tgz", "tar.gz"):
        fmt = "tar.gz"
    if fmt not in ("zip", "tar.gz"):
        raise UserError("archive_bad_format")
    h = (hash_ or "").strip() or "HEAD"
    if h == WIP_HASH:
        h = "HEAD"
    # HEAD やブランチ名も許す (resolve_commit はフルハッシュ専用)
    try:
        if len(h) >= 7 and all(c in "0123456789abcdef" for c in h.lower()):
            commit = resolve_commit(h)
        else:
            commit = git("rev-parse", "--verify", "--quiet", h + "^{commit}").strip()
    except Exception as e:
        raise UserError("archive_failed", error=str(e))
    if not commit:
        raise UserError("commit_not_found")
    # リポジトリ名をプレフィックスに (展開時に 1 ディレクトリになる)
    root = os.path.basename(os.path.abspath(state.REPO.rstrip(os.sep))) or "project"
    prefix = root + "-" + commit[:7] + "/"
    try:
        raw = subprocess.check_output(
            ["git", "-C", state.REPO, "archive", "--format=" + fmt, "--prefix=" + prefix, commit],
            stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError as e:
        msg = (e.stderr or b"").decode("utf-8", "replace").strip() or tr("git_command_failed")
        raise UserError("archive_failed", error=msg)
    name = root + "-" + commit[:7] + ("." + ("tar.gz" if fmt == "tar.gz" else fmt))
    return name, raw


def wip_patch(base=None):
    """作業ツリーの変更 (ステージ済み・未ステージ・未追跡) をまとめた、base (既定は HEAD) からのパッチ。
    本物のインデックスは変えず、そのコピーに add -A して差分を取る。"""
    if base is None:
        try:
            base = git("rev-parse", "--verify", "--quiet", "HEAD^{commit}").strip()
        except subprocess.CalledProcessError:
            raise UserError("patch_no_head")
    tmp = tmpdir.make_temp_dir("patch")
    try:
        index = os.path.join(tmp, "index")
        real = os.path.join(state.REPO, git("rev-parse", "--git-path", "index").strip())
        env = dict(os.environ, GIT_INDEX_FILE=index)
        if os.path.isfile(real):
            shutil.copyfile(real, index)  # 手元のファイルの情報を再利用して速くする
        else:
            _git_raw("read-tree", base, env=env)
        _git_raw("add", "-A", env=env)
        return _git_raw("diff", "--cached", "--binary", "-M", base, env=env)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def patch_bytes(hash_="", from_hash="", to_hash="", has_from=False):
    """作成したパッチを (ファイル名, バイト列) で返す。
    hash=WIP: 作業ツリーの HEAD からの全変更 / hash=<コミット>: そのコミットの変更 (format-patch)。
    from/to: 2コミット間の差分。to=WIP のときは A から作業ツリーまでの差分。"""
    if has_from:
        a = resolve_commit(from_hash)
        if to_hash == WIP_HASH:
            if not state.WIP_ENABLED or not state.HAS_WORKTREE:
                raise UserError("wip_disabled")
            name, raw = a[:7] + "..wip.patch", wip_patch(a)
        else:
            b = resolve_commit(to_hash)
            if libgit.available():
                raw = libgit.unified_diff(a, b, binary=True)
            else:
                raw = git_bytes("diff", "--binary", "-M", a, b)
            name = f"{a[:7]}..{b[:7]}.patch"
    elif hash_ == WIP_HASH:
        name, raw = "wip.patch", wip_patch()
    else:
        h = resolve_commit(hash_)
        parents = git("rev-list", "--parents", "-n", "1", h).split()[1:]
        if len(parents) > 1:  # マージは format-patch が出力しないので、最初の親との差分にする
            if libgit.available():
                raw = libgit.unified_diff(parents[0], h, binary=True)
            else:
                raw = git_bytes("diff", "--binary", "-M", parents[0], h)
        else:
            raw = git_bytes("format-patch", "-1", "--stdout", "--binary", *(["--root"] if not parents else []), h)
        name = h[:7] + ".patch"
    if not raw.strip():
        raise UserError("patch_empty")
    return name, raw


def file_exists_at(commit, path):
    """コミット (または WIP) に path の blob があるか。"""
    if commit == WIP_HASH:
        target = worktree_target(path)
        return os.path.isfile(target) or os.path.islink(target)
    r = subprocess.run(
        ["git", "-C", state.REPO, "cat-file", "-e", f"{commit}:{path}"], capture_output=True, check=False,
    )
    return r.returncode == 0


def blob_or_empty(spec):
    """git の spec (hash:path / :path / :2:path) の内容。無ければ空。"""
    if libgit.available() and not spec.startswith(":"):
        kind, data = libgit.blob_at(spec)
        return data if kind == "blob" and data is not None else b""
    try:
        return git_bytes("cat-file", "blob", spec, literal=True)
    except subprocess.CalledProcessError:
        return b""


def rev_or_none(rev):
    r = subprocess.run(
        ["git", "-C", state.REPO, "rev-parse", "--verify", "--quiet", rev + "^{commit}"],
        capture_output=True, text=True, check=False,
    )
    return r.stdout.strip() or None



def repo_grep(hash_, pattern, path="", ignore_case=False, max_hits=200):
    """リポジトリ内のファイル内容を検索する (git grep)。
    hash_ が WIP なら作業ツリー、それ以外は指定コミットのツリー。
    戻り値: {hits: [{path, line, text}], truncated, query, path}。
    """
    import re as _re
    if not isinstance(pattern, str):
        raise ValueError("bad pattern")
    pattern = pattern.strip()
    if not pattern:
        raise UserError("repo_search_empty")
    if len(pattern) > 400:
        raise UserError("repo_search_too_long")
    if not isinstance(max_hits, int) or max_hits < 1:
        max_hits = 200
    max_hits = min(max_hits, 1000)
    path = validate_file_path(path) if path else ""
    if state.PLAIN_DIR:
        return plain.plain_grep(pattern, path, ignore_case, max_hits)

    # -n 行番号 / -I バイナリ除外 / -F 固定文字列 / --max-count ファイルあたり上限
    args = ["grep", "-n", "-I", "-F", "--max-count=30"]
    if ignore_case:
        args.append("-i")
    args.extend(["-e", pattern])

    treeish = None
    if hash_ == WIP_HASH:
        if not state.WIP_ENABLED or not state.HAS_WORKTREE:
            raise UserError("wip_disabled")
        if path:
            args.extend(["--", path])
        else:
            args.append("--")
    else:
        treeish = commit_of(hash_)
        args.append(treeish)
        if path:
            args.extend(["--", path])
        else:
            args.append("--")

    r = subprocess.run(
        ["git", "-C", state.REPO, *args],
        capture_output=True, check=False,
    )
    # 0 = ヒットあり, 1 = ヒットなし
    if r.returncode not in (0, 1):
        err = (r.stderr or b"").decode("utf-8", errors="replace").strip()
        raise UserError("repo_search_failed", error=err or tr("git_command_failed"))

    hits = []
    lines = (r.stdout or b"").splitlines()
    prefix = (treeish + ":") if treeish else None
    for raw in lines:
        if len(hits) >= max_hits:
            break
        line = raw.decode("utf-8", errors="replace")
        m = _re.match(r"^(.*?):(\d+):(.*)$", line)
        if not m:
            continue
        fpath, lineno, text_line = m.group(1), int(m.group(2)), m.group(3)
        if prefix and fpath.startswith(prefix):
            fpath = fpath[len(prefix):]
        elif prefix and ":" in fpath and fpath.split(":", 1)[0] == treeish:
            fpath = fpath.split(":", 1)[1]
        hits.append({"path": fpath, "line": lineno, "text": text_line[:500]})

    truncated = len(lines) > max_hits
    return {"hits": hits, "truncated": truncated, "query": pattern, "path": path}


def repo_find(hash_, pattern, path="", ignore_case=False, max_hits=200):
    """ファイル名 (パス) で検索する。hash_ が WIP なら作業ツリー、それ以外は指定コミット。

    パス全体に検索語が含まれるものを返す。
    戻り値: {hits: [{path, line, text}], truncated, query, path, mode}。
    line は 1 (ファイル先頭)、text は空。
    """
    if not isinstance(pattern, str):
        raise ValueError("bad pattern")
    pattern = pattern.strip()
    if not pattern:
        raise UserError("repo_search_empty")
    if len(pattern) > 400:
        raise UserError("repo_search_too_long")
    if not isinstance(max_hits, int) or max_hits < 1:
        max_hits = 200
    max_hits = min(max_hits, 1000)
    path = validate_file_path(path) if path else ""
    if state.PLAIN_DIR:
        return plain.plain_find(pattern, path, ignore_case, max_hits)

    if hash_ == WIP_HASH:
        if not state.WIP_ENABLED or not state.HAS_WORKTREE:
            raise UserError("wip_disabled")
        args = ["ls-files", "-z", "-c", "-o", "--exclude-standard"]
        if path:
            args.extend(["--", path])
        else:
            args.append("--")
    else:
        treeish = commit_of(hash_)
        args = ["ls-tree", "-r", "-z", "--name-only", treeish]
        if path:
            args.extend(["--", path])

    r = subprocess.run(
        ["git", "-C", state.REPO, *args],
        capture_output=True, check=False,
    )
    if r.returncode != 0:
        err = (r.stderr or b"").decode("utf-8", errors="replace").strip()
        raise UserError("repo_search_failed", error=err or tr("git_command_failed"))

    needle = pattern.casefold() if ignore_case else pattern
    hits = []
    truncated = False
    for raw in (r.stdout or b"").split(b"\0"):
        if not raw:
            continue
        fpath = raw.decode("utf-8", errors="replace")
        if not fpath:
            continue
        hay = fpath.casefold() if ignore_case else fpath
        if needle not in hay:
            continue
        if len(hits) >= max_hits:
            truncated = True
            break
        hits.append({"path": fpath, "line": 1, "text": ""})

    return {
        "hits": hits, "truncated": truncated, "query": pattern, "path": path, "mode": "path",
    }


__all__ = [
    "FILE_CONTENT_LIMIT", "WIP_HASH", "repo_grep", "repo_find", "blame", "blob_or_empty", "archive_bytes", "file_bytes", "file_content", "image_mime", "pdf_mime", "preview_mime",
    "file_exists_at", "is_wip", "patch_bytes", "rev_or_none", "status_mark", "tree",
    "validate_file_path", "wip_file", "wip_head", "wip_patch", "wip_status_marks", "wip_tree",
    "worktree_target",
]


def commit_of(hash_):
    """リビジョン (ハッシュなど) をコミットのハッシュにする (無ければ UserError)。"""
    return resolve_commit(hash_)


def require_blob(commit, path):
    """commit の path がファイル (blob) であることを確かめる (違えば UserError)。"""
    if libgit.available():
        kind, _ = libgit.blob_at(commit + ":" + path)
        if kind != "blob":
            raise not_a_file(commit, path)
    else:
        try:
            kind = git("cat-file", "-t", commit + ":" + path).strip()
        except subprocess.CalledProcessError:  # submodule のコミットは、このリポジトリには無い
            kind = ""
        if kind != "blob":
            raise not_a_file(commit, path)


def blob_for_worktree(commit, path):
    """commit の path の内容を、作業ツリーに置くときの形 (改行コードなど。autocrlf など) で返す。--filters が使えない git では素のまま。"""
    spec = commit + ":" + path
    r = subprocess.run(["git", "-C", state.REPO, "cat-file", "--filters", spec], capture_output=True, check=False)
    if r.returncode != 0:
        r = subprocess.run(["git", "-C", state.REPO, "cat-file", "blob", spec], capture_output=True, check=False)
        if r.returncode != 0:
            raise ValueError(r.stderr.decode("utf-8", errors="replace").strip() or tr("git_command_failed"))
    return r.stdout
