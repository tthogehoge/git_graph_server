# コマンドを入力してバックグラウンドで実行し、コンソール出力を返す API。
#
# make など、終了を待つと画面が固まる時間のかかるコマンド向け。実行するとジョブ番号を返し、
# 出力はインスタンス一時ディレクトリのファイルに貯める (/api/console-output がバイト差分で返す)。
# プロセスはサーバーと同じユーザーで、シェル経由 (パイプ・リダイレクトも使える) で動く。
# 書き込み API なので --read-only やリモートからは使えず、undo 履歴にも積まない (コマンドが
# 何をするか分からないので、元に戻す対象にしない)。
# ジョブ本体は _jobs、タブとして開いている id は _open。
# /api/console-jobs は _open だけ返すので、終了済みが溜まってもリロードのたびにタブが増えない。
import os
import signal
import subprocess
import threading
import time

from . import app_state as state, tmpdir
from .i18n import UserError
from .routing import route

KEEP_JOBS = 16  # 終了したジョブの結果を残す数 (古いものから消す。実行中は残す。タブでいくつも実行するため多め)
OUTPUT_CHUNK = 256 * 1024  # /api/console-output の 1 回の応答で返す最大バイト数
KILL_WAIT = 5.0  # 停止要求後、強制終了するまでの待ち時間 (秒)

_jobs = {}  # ジョブ番号 -> {proc, path, cmd, root}
_open = set()  # タブとして開いているジョブ番号 (閉じるまで終了後も残す)
_seq = [0]
_lock = threading.Lock()  # _jobs / _open / _seq の更新 (ThreadingHTTPServer で並列に呼ばれるため)


def _cleanup_locked():
    """古いジョブから、終了していて KEEP_JOBS を超える分を出力ファイルごと消す。"""
    done = sorted(n for n, job in _jobs.items() if job["proc"].poll() is not None)
    for n in done[:max(0, len(done) - KEEP_JOBS)]:
        job = _jobs.pop(n)
        _open.discard(n)
        try:
            os.unlink(job["path"])
        except OSError:
            pass


def _get(job_id):
    with _lock:
        job = _jobs.get(job_id)
    if job is None:
        raise UserError("console_no_job")
    return job


def _kill(job, sig):
    """プロセスグループごと止める (シェルの子も止める)。Windows ではプロセス単体。"""
    proc = job["proc"]
    if proc.poll() is not None:
        return
    if os.name == "nt":
        proc.terminate() if sig == signal.SIGTERM else proc.kill()
        return
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except OSError:  # すでに終わっている
        pass


def _watch_kill(job):
    """停止要求から KILL_WAIT 秒たっても終わらなければ強制終了する。"""
    time.sleep(KILL_WAIT)
    _kill(job, signal.SIGKILL)


@route("/api/console-run", method="POST")
def api_console_run(body):
    """コマンドをバックグラウンドで起動し、ジョブ番号を返す。root は実行ディレクトリ (出力の相対パスを絶対パスに直すのに使う)。
    replace は同じタブで前に実行したジョブ番号。終了していれば一覧から外す (残すとリロードで別タブになる)。"""
    cmd = body.get("cmd")
    if not isinstance(cmd, str) or not cmd.strip():
        raise ValueError("bad cmd")
    cmd = cmd.strip()
    try:
        replace = int(body.get("replace") or 0)
    except (TypeError, ValueError):
        raise ValueError("bad replace")
    root = os.path.realpath(state.REPO)
    with _lock:
        _cleanup_locked()
        _seq[0] += 1
        n = _seq[0]
        path = os.path.join(tmpdir.instance_dir(), f"console_{n}.out")
    out = open(path, "wb")
    try:
        proc = subprocess.Popen(
            cmd, shell=True, cwd=state.REPO, stdout=out, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, close_fds=True,
            start_new_session=(os.name != "nt"),
        )
    except OSError as e:
        out.close()
        raise UserError("console_start_failed", error=str(e))
    out.close()  # 書くのは子プロセスだけ
    with _lock:
        _jobs[n] = {"proc": proc, "path": path, "cmd": cmd, "root": root}
        _open.add(n)  # タブ一覧に出す (閉じるまで終了後も残る)
        old = _jobs.get(replace)
        if old is not None and old["proc"].poll() is not None:  # 起動できてから外す。実行中は残す
            del _jobs[replace]
            _open.discard(replace)
            try:
                os.unlink(old["path"])
            except OSError:
                pass
    return {"id": n, "root": root}


@route("/api/console-jobs")
def api_console_jobs(q):
    """開いているタブ用のジョブ一覧。実行開始で入り、タブを閉じるまで残る。終了済みの履歴は出さない。"""
    with _lock:
        _cleanup_locked()
        # 実行中は必ずタブに出す (パッチ適用前から動いている分も含む)
        for n, job in _jobs.items():
            if job["proc"].poll() is None:
                _open.add(n)
        _open.intersection_update(_jobs.keys())
        items = []
        for n in sorted(_open):
            job = _jobs.get(n)
            if job is None:
                continue
            running = job["proc"].poll() is None
            items.append({
                "id": n,
                "cmd": job["cmd"],
                "running": running,
                "exit": None if running else job["proc"].returncode,
                "root": job.get("root") or os.path.realpath(state.REPO),
            })
    return {"jobs": items}


@route("/api/console-output")
def api_console_output(q):
    """新しい出力を返す。offset は前回の応答の offset (バイト) をそのまま渡す。"""
    job = _get(int(q.get("id", ["0"])[0]))
    try:
        offset = max(0, int(q.get("offset", ["0"])[0]))
    except ValueError:
        raise ValueError("bad offset")
    running = job["proc"].poll() is None
    data = b""
    try:
        with open(job["path"], "rb") as f:
            f.seek(offset)
            data = f.read(OUTPUT_CHUNK)
    except FileNotFoundError:  # 掃除済みの古いジョブ
        raise UserError("console_no_job")
    return {
        "running": running,
        "exit": None if running else job["proc"].returncode,
        "offset": offset + len(data),
        "text": data.decode("utf-8", "replace"),
        "cmd": job["cmd"],
        # チャンク上限いっぱいなら続きがあるかもしれない (終了済みジョブの再表示で最後まで読む)
        "more": len(data) >= OUTPUT_CHUNK,
    }


@route("/api/console-stop", method="POST")
def api_console_stop(body):
    """実行中のコマンドを止める (まず終了要求、KILL_WAIT 秒たっても終わらなければ強制終了)。一覧には残す。"""
    job = _get(int(body.get("id") or 0))
    if job["proc"].poll() is None:
        _kill(job, signal.SIGTERM)
        threading.Thread(target=_watch_kill, args=(job,), daemon=True).start()
    return {"ok": True}


@route("/api/console-dismiss", method="POST")
def api_console_dismiss(body):
    """タブを閉じたとき。実行中なら止め、タブ一覧とジョブから外す (リロードや他ブラウザでも復活しない)。"""
    try:
        job_id = int(body.get("id") or 0)
    except (TypeError, ValueError):
        raise ValueError("bad id")
    with _lock:
        _open.discard(job_id)
        job = _jobs.pop(job_id, None)
    if job is None:
        return {"ok": True}
    if job["proc"].poll() is None:
        _kill(job, signal.SIGTERM)

        def finish():
            time.sleep(KILL_WAIT)
            _kill(job, signal.SIGKILL)
            try:
                os.unlink(job["path"])
            except OSError:
                pass

        threading.Thread(target=finish, daemon=True).start()
    else:
        try:
            os.unlink(job["path"])
        except OSError:
            pass
    return {"ok": True}


__all__ = ["api_console_dismiss", "api_console_jobs", "api_console_output", "api_console_run", "api_console_stop"]
