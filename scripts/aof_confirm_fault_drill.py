#!/usr/bin/env python3
"""重启前落盘核对（WAITAOF）异常路径故障演练（只用 Python 标准库）。

与 ``scripts/aof_confirm_selftest.py``（正常路径 + 不符分支，可对任意运行中的
Compose/原生栈跑）互补，本脚本专门制造三类“本次显示未确认”的异常，需要能
控制一个 Redis 进程，因此它**自己拉起一个 ``appendfsync no`` 的 Redis 7**
（WAITAOF 永远等不到本机 fsync，可确定性产生超时），并在核对途中 SIGKILL /
重启它：

  A. 单条超时：max_wait_ms=1500 -> unconfirmed/timeout，WAITAOF 回复 [0,0]；
  B. 两个“页面”并发、不同时限（1200ms / 2600ms）-> 各自按所填时限结束；
  C. 断线：核对等待中 SIGKILL Redis 且不重启 -> unconfirmed/disconnected；
  D. 确认途中重启：SIGKILL 后立刻同端口重启 -> unconfirmed/restarted，run_id 变化；
  E. 重启后重查：重新走完整核对（appendfsync=no 下为 timeout），证明重查重新核对。

前置：先启动一个指向本脚本所管理端口（默认 6381）的 Web 实例，例如本地原生：

    REDIS_HOST=127.0.0.1 REDIS_PORT=6381 \
    DATA_DIR=/tmp/aof-fault-web/data BACKUP_DIR=/tmp/aof-fault-web/backups \
    REDIS_SERVER_BIN=$(command -v redis-server) \
    gunicorn -w 1 -k gthread --threads 16 -b 127.0.0.1:8001 --timeout 240 \
      --chdir web server:app

然后：

    FAULT_BASE_URL=http://127.0.0.1:8001 \
    FAULT_REDIS_BIN=$(command -v redis-server) \
    python3 scripts/aof_confirm_fault_drill.py

在 Docker Compose 环境验证“确认途中重启”的等价真实操作是：页面发起一次较长
等待的核对后，在另一终端执行 ``docker compose restart redis``（或
``docker kill rab-redis`` 后再 ``docker compose up -d redis``），页面本次应显示
“未确认 / Redis 在确认途中重启”，再次点击核对即重新核对。

退出码：全部通过 0，否则 1。
"""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

BASE = os.environ.get("FAULT_BASE_URL", "http://127.0.0.1:8001").rstrip("/")
REDIS_BIN = os.environ.get("FAULT_REDIS_BIN", "redis-server")
PORT = int(os.environ.get("FAULT_REDIS_PORT", "6381"))
KEEP_DIR = os.environ.get("FAULT_REDIS_DIR", "")  # 默认每次新建临时目录

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if (detail and not cond) else ""),
          flush=True)


def http(method, path, body=None, timeout=90):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def append_record(tag):
    st, data = http("POST", "/api/records",
                    {"message": f"故障演练-{tag}-{time.time():.3f}"})
    assert st == 201, (st, data)
    return data["receipt"]["seq"]


def confirm_async(seq, wait_ms, out, tag):
    t0 = time.perf_counter()
    try:
        st, data = http("POST", "/api/aof-confirm",
                        {"seq": seq, "max_wait_ms": wait_ms}, timeout=90)
        out[tag] = {"status": st, "check": data.get("check", data),
                    "elapsed_ms": (time.perf_counter() - t0) * 1000}
    except Exception as exc:  # noqa: BLE001 - 演练需要把异常变成断言信息
        out[tag] = {"status": 0, "error": f"{type(exc).__name__}: {exc}",
                    "elapsed_ms": (time.perf_counter() - t0) * 1000}


def redis_ping(port=PORT, timeout=2):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            sock.sendall(b"*1\r\n$4\r\nPING\r\n")
            return b"PONG" in sock.recv(64)
    except OSError:
        return False


def find_port_pids(port):
    """找出监听 127.0.0.1:<port> 的 redis-server（Redis 会改写进程标题）。"""
    needle = f"127.0.0.1:{port}".encode()
    pids = []
    for name in os.listdir("/proc") if os.path.isdir("/proc") else []:
        if not name.isdigit():
            continue
        try:
            cmd = open(f"/proc/{name}/cmdline", "rb").read()
        except OSError:
            continue
        if b"redis-server" in cmd and needle in cmd:
            pids.append(int(name))
    return pids


def kill_existing_redis():
    for pid in find_port_pids(PORT):
        try:
            os.kill(pid, signal.SIGKILL)
            print(f"  killed existing redis on :{PORT} pid={pid}", flush=True)
        except ProcessLookupError:
            pass
    deadline = time.time() + 8
    while time.time() < deadline and redis_ping():
        time.sleep(0.1)


def write_conf(conf_path, data_dir):
    # appendfsync no：Redis 自身不做 fsync，WAITAOF 本机条件永不满足，
    # 从而确定性地走到服务端 timeout 回复 [0,0]。
    with open(conf_path, "w", encoding="utf-8") as handle:
        handle.write(
            f"bind 127.0.0.1\nprotected-mode no\nport {PORT}\n"
            f"daemonize no\nloglevel notice\nappendonly yes\n"
            f"appenddirname appendonlydir\nappendfsync no\n"
            f"aof-use-rdb-preamble yes\nsave \"\"\ndir {data_dir}\n"
        )


def start_redis(work_dir, log_handle):
    conf_path = os.path.join(work_dir, "fault-redis.conf")
    data_dir = os.path.join(work_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    write_conf(conf_path, data_dir)
    proc = subprocess.Popen(
        [REDIS_BIN, conf_path],
        stdout=log_handle, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.time() + 15
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"演练 Redis 提前退出 code={proc.returncode}，见演练日志")
        if redis_ping():
            return proc
        time.sleep(0.15)
    raise RuntimeError("演练 Redis 启动超时")


def main():
    print(f"== AOF 确认异常路径演练  BASE={BASE} PORT={PORT} BIN={REDIS_BIN}  "
          f"time={time.strftime('%Y-%m-%d %H:%M:%S')} ==", flush=True)

    ok = False
    for _ in range(30):
        st, h = http("GET", "/api/health", timeout=5)
        if st == 200 and h.get("ok"):
            ok = True
            break
        time.sleep(0.5)
    check("被测 Web 健康", ok)
    if not ok:
        print("请先按脚本头部说明启动指向该 Redis 端口的 Web 实例", flush=True)
        sys.exit(2)

    work_dir = KEEP_DIR or tempfile.mkdtemp(prefix="aof-fault-drill-")
    os.makedirs(work_dir, exist_ok=True)
    log_path = os.path.join(work_dir, "fault-redis.log")
    log_handle = open(log_path, "ab")
    procs = []
    try:
        kill_existing_redis()
        redis_proc = start_redis(work_dir, log_handle)
        procs.append(redis_proc)
        check("appendfsync=no 的演练 Redis 已启动并 PING", redis_ping())
        st, status = http("GET", "/api/status")
        print(f"  web 视角 redis: version={status.get('redis', {}).get('redis_version')} "
              f"waitaof={status.get('redis', {}).get('waitaof_supported')} "
              f"reachable={status.get('redis', {}).get('reachable')}", flush=True)

        # A. 单条超时
        seq_a = append_record("timeout")
        out_a = {}
        confirm_async(seq_a, 1500, out_a, "a")
        ca = out_a["a"]
        chk_a = ca.get("check", {})
        print(f"  A 超时: verdict={chk_a.get('verdict')}/{chk_a.get('reason')} "
              f"waited={chk_a.get('waited_ms')} waitaof={chk_a.get('waitaof')} "
              f"http={ca.get('elapsed_ms'):.0f}ms", flush=True)
        check("A 超时 → 200 unconfirmed/timeout",
              ca.get("status") == 200 and chk_a.get("verdict") == "unconfirmed"
              and chk_a.get("reason") == "timeout", json.dumps(ca, ensure_ascii=False)[:500])
        check("A WAITAOF 回复 [0,0] 且等待贴近 1500ms 时限",
              (chk_a.get("waitaof") or {}).get("reply") == [0, 0]
              and 1300 <= (chk_a.get("waited_ms") or 0) <= 4000,
              f"waitaof={chk_a.get('waitaof')}")

        # B. 并发两个不同时限
        seq_b1 = append_record("concurrent-short")
        seq_b2 = append_record("concurrent-long")
        out_b = {}
        t1 = threading.Thread(target=confirm_async, args=(seq_b1, 1200, out_b, "short"))
        t2 = threading.Thread(target=confirm_async, args=(seq_b2, 2600, out_b, "long"))
        t1.start(); t2.start(); t1.join(); t2.join()
        cs, cl = out_b.get("short", {}), out_b.get("long", {})
        chs, chl = cs.get("check", {}), cl.get("check", {})
        print(f"  B 短(1200): {chs.get('reason')} waited={chs.get('waited_ms')} | "
              f"长(2600): {chl.get('reason')} waited={chl.get('waited_ms')}", flush=True)
        check("B 两个并发核对均 timeout 且回复 [0,0]",
              chs.get("reason") == "timeout" and chl.get("reason") == "timeout"
              and (chs.get("waitaof") or {}).get("reply") == [0, 0]
              and (chl.get("waitaof") or {}).get("reply") == [0, 0],
              f"short={chs.get('reason')} long={chl.get('reason')}")
        check("B 各自按所填时限结束（短≈1.2s 先于长≈2.6s）",
              1000 <= (chs.get("waited_ms") or 0) <= 2600
              and 2400 <= (chl.get("waited_ms") or 0) <= 4500
              and (cs.get("elapsed_ms") or 0) < (cl.get("elapsed_ms") or 0),
              f"short={chs.get('waited_ms')} long={chl.get('waited_ms')}")

        # C. 断线（等待中 SIGKILL，不重启）
        seq_c = append_record("disconnect")
        out_c = {}
        th_c = threading.Thread(target=confirm_async, args=(seq_c, 20000, out_c, "c"))
        th_c.start()
        time.sleep(1.5)
        print(f"  C：SIGKILL redis pid={redis_proc.pid}（不重启）", flush=True)
        redis_proc.kill(); redis_proc.wait(timeout=10)
        procs.remove(redis_proc)
        th_c.join(timeout=90)
        cc = out_c.get("c", {})
        chc = cc.get("check", {})
        print(f"  C 断线: {chc.get('verdict')}/{chc.get('reason')} "
              f"http={cc.get('elapsed_ms'):.0f}ms msg={chc.get('message')}", flush=True)
        check("C 断线 → unconfirmed/disconnected（不等满 20s）",
              cc.get("status") == 200 and chc.get("verdict") == "unconfirmed"
              and chc.get("reason") == "disconnected" and (cc.get("elapsed_ms") or 0) < 20000,
              json.dumps(cc, ensure_ascii=False)[:600])

        # D. 确认途中重启（SIGKILL 后立刻同端口重启）
        redis_proc2 = start_redis(work_dir, log_handle)
        procs.append(redis_proc2)
        check("D 重启后的演练 Redis 恢复 PING", redis_ping())
        seq_d = append_record("restart")
        out_d = {}
        th_d = threading.Thread(target=confirm_async, args=(seq_d, 20000, out_d, "d"))
        th_d.start()
        time.sleep(1.5)
        print(f"  D：SIGKILL redis pid={redis_proc2.pid} 并立即重启", flush=True)
        redis_proc2.kill(); redis_proc2.wait(timeout=10)
        procs.remove(redis_proc2)
        redis_proc3 = start_redis(work_dir, log_handle)
        procs.append(redis_proc3)
        th_d.join(timeout=90)
        cd = out_d.get("d", {})
        chd = cd.get("check", {})
        print(f"  D 重启: {chd.get('verdict')}/{chd.get('reason')} "
              f"run_id {str(chd.get('run_id_before'))[:12]}→{str(chd.get('run_id_after'))[:12]} "
              f"http={cd.get('elapsed_ms'):.0f}ms", flush=True)
        check("D 确认途中重启 → unconfirmed/restarted",
              cd.get("status") == 200 and chd.get("verdict") == "unconfirmed"
              and chd.get("reason") == "restarted", json.dumps(cd, ensure_ascii=False)[:600])
        check("D run_id 前后不同（确证进程换代）",
              bool(chd.get("run_id_before")) and bool(chd.get("run_id_after"))
              and chd["run_id_before"] != chd["run_id_after"],
              f"before={chd.get('run_id_before')} after={chd.get('run_id_after')}")

        # E. 重启后重查
        seq_e = append_record("requery")
        out_e = {}
        confirm_async(seq_e, 1200, out_e, "e")
        che = out_e.get("e", {}).get("check", {})
        check("E 重启后重查走完整流程（timeout 而非连接错误），即重查重新核对",
              out_e.get("e", {}).get("status") == 200 and che.get("reason") == "timeout"
              and (che.get("waitaof") or {}).get("reply") == [0, 0],
              json.dumps(out_e, ensure_ascii=False)[:400])
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
        try:
            log_handle.close()
        except Exception:
            pass

    passed = sum(1 for _, ok, _ in results if ok)
    failed = sum(1 for _, ok, _ in results if not ok)
    print("\n== 故障演练汇总 ==", flush=True)
    print(f"通过 {passed} / {len(results)}，失败 {failed}", flush=True)
    print(f"演练 Redis 工作目录（含日志）：{work_dir}", flush=True)
    if failed:
        print("AOF_FAULT_DRILL_FAILED", flush=True)
        sys.exit(1)
    print("AOF_FAULT_DRILL_OK ✅", flush=True)
    sys.exit(0)


if __name__ == "__main__":
    main()
