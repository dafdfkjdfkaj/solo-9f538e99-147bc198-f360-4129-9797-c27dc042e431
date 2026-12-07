#!/usr/bin/env python3
"""重启前“回执落盘核对（WAITAOF）”端到端自测（只用 Python 标准库）。

覆盖本次新增需求：
  1. 页面新卡片所需静态资源与 DOM id 存在；/api/status 报告 WAITAOF 能力；
  2. 追加回执 → POST /api/aof-confirm 正常路径：按原序号+载荷比对一致，
     WAITAOF 本机确认 [1,0] 后 verdict=confirmed（已落盘），结论落台账；
  3. 两张页面并发核对（线程模拟两个标签页），各按各的时限返回；等待期间
     照常追加样例且序号连续；
  4. 缺失分支：直接用 RESP 删除线上 sample:rec:<seq> → verdict=mismatch/reason=missing；
     按台账原载荷恢复后重查 → confirmed（重查重新核对）；
  5. 同号异值分支：把线上同序号键改成不同载荷 → mismatch/payload_mismatch，
     响应带回 expected/live 载荷；恢复后重查 → confirmed；
  6. 参数与回执不存在的 400/404；历史接口与 /api/receipts 的 latest_check。

异常路径（超时 / 断线 / 确认途中重启）由 scripts/aof_confirm_fault_drill.py
或 docs/evidence 记录的手工故障演练覆盖——它们需要控制 Redis 进程或
appendfsync=no 的实例。

用法：
  BASE_URL=http://127.0.0.1:8000 LIVE_REDIS_HOST=127.0.0.1 LIVE_REDIS_PORT=6379 \
    python3 scripts/aof_confirm_selftest.py
退出码：全部通过 0，否则 1。
"""
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
LIVE_HOST = os.environ.get("LIVE_REDIS_HOST", "127.0.0.1")
LIVE_PORT = int(os.environ.get("LIVE_REDIS_PORT", "6379"))
TIMEOUT = 120

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    flag = "PASS" if cond else "FAIL"
    print(f"[{flag}] {name}" + (f" -- {detail}" if (detail and not cond) else ""))
    return bool(cond)


def call(method, path, body=None, timeout=TIMEOUT):
    url = BASE + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload


def wait_health(timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, data = call("GET", "/api/health", timeout=10)
            if status == 200 and data.get("ok"):
                return data
        except Exception:
            pass
        time.sleep(1)
    return None


# ---------------------------------------------------------------- 极简 RESP
# 仅用于测试中直接篡改/恢复线上记录（DEL/SET），不依赖 redis-py。

def _read_line(sock):
    line = b""
    while not line.endswith(b"\r\n"):
        chunk = sock.recv(1)
        if not chunk:
            break
        line += chunk
    return line


def resp_command(*args, timeout=5):
    out = [f"*{len(args)}\r\n".encode("utf-8")]
    for arg in args:
        b = str(arg).encode("utf-8")
        out.append(f"${len(b)}\r\n".encode("utf-8"))
        out.append(b + b"\r\n")
    with socket.create_connection((LIVE_HOST, LIVE_PORT), timeout=timeout) as sock:
        sock.sendall(b"".join(out))
        first = _read_line(sock)
        if not first:
            raise RuntimeError("RESP 无响应")
        prefix, rest = first[:1], first[1:-2]
        if prefix == b"+" or prefix == b":":
            return rest.decode("utf-8", "replace")
        if prefix == b"-":
            raise RuntimeError(f"Redis 错误: {rest.decode('utf-8', 'replace')}")
        if prefix == b"$":
            length = int(rest)
            if length < 0:
                return None
            data = b""
            while len(data) < length + 2:
                data += sock.recv(length + 2 - len(data))
            return data[:length].decode("utf-8", "replace")
        raise RuntimeError(f"无法解析 RESP 回复: {first!r}")


def redis_del(key):
    return resp_command("DEL", key)


def redis_set(key, value):
    return resp_command("SET", key, value)


def append_record(message=None):
    status, data = call("POST", "/api/records", {"message": message or f"落盘核对自测 {time.time():.3f}"})
    assert status == 201, f"追加记录失败 status={status}: {data}"
    return data["receipt"]


def confirm(seq, seconds=8, ms=None):
    body = {"seq": seq}
    if ms is not None:
        body["max_wait_ms"] = ms
    else:
        body["max_wait_seconds"] = seconds
    return call("POST", "/api/aof-confirm", body, timeout=TIMEOUT)


def find_receipt_payload(seq):
    _, data = call("GET", "/api/receipts?limit=200")
    for r in data.get("receipts", []):
        if r["seq"] == seq:
            return r["payload_json"]
    raise RuntimeError(f"台账中找不到回执 #{seq}")


def main():
    print(f"== AOF 落盘核对自测  BASE={BASE}  LIVE_REDIS={LIVE_HOST}:{LIVE_PORT}  "
          f"time={time.strftime('%Y-%m-%d %H:%M:%S')} ==")
    health = wait_health()
    check("后端 /api/health 可达", health is not None, json.dumps(health or {}, ensure_ascii=False))

    # 页面与新卡片元素 / 前端逻辑
    try:
        with urllib.request.urlopen(BASE + "/", timeout=15) as resp:
            page = resp.read().decode("utf-8")
        with urllib.request.urlopen(BASE + "/static/app.js", timeout=15) as resp:
            appjs = resp.read().decode("utf-8")
        with urllib.request.urlopen(BASE + "/static/style.css", timeout=15) as resp:
            css = resp.read().decode("utf-8")
        check("页面包含落盘核对卡片与全部关键 DOM id",
              all(i in page for i in ("aofConfirmCard", "aofReceiptSelect", "aofWaitSeconds",
                                       "aofConfirmBtn", "aofResult", "aofHistoryBody")),
              "缺少新卡片 DOM id")
        check("app.js 实现 WAITAOF 核对调用与三态渲染",
              "/api/aof-confirm" in appjs and "renderAofResult" in appjs
              and "aof-banner-ok" in appjs and "data-aof-pick" in appjs)
        check("style.css 包含三态结论样式",
              all(c in css for c in ("aof-banner-ok", "aof-banner-bad", "aof-banner-warn", "aof-steps")))
    except Exception as exc:
        check("页面与静态资源可访问", False, str(exc))

    # 能力位
    _, status_data = call("GET", "/api/status")
    redis_info = status_data.get("redis", {})
    check("/api/status 报告线上 Redis 可达且支持 WAITAOF（>=7.2）",
          redis_info.get("reachable") and redis_info.get("waitaof_supported") is True,
          json.dumps({k: redis_info.get(k) for k in ("reachable", "redis_version", "waitaof_supported")},
                     ensure_ascii=False))

    # 1) 正常路径
    r1 = append_record(f"落盘核对-正常路径-{time.time():.3f}")
    seq1 = r1["seq"]
    st, resp = confirm(seq1, seconds=8)
    c1 = resp.get("check", {})
    check("正常核对 HTTP 200 且 verdict=confirmed", st == 200 and c1.get("verdict") == "confirmed",
          json.dumps(resp, ensure_ascii=False)[:400])
    check("正常核对 reason=ok 且 WAITAOF 本机确认 local=1/reply=[1,0]",
          c1.get("reason") == "ok" and (c1.get("waitaof") or {}).get("local") == 1
          and (c1.get("waitaof") or {}).get("reply") == [1, 0],
          json.dumps(c1.get("waitaof"), ensure_ascii=False))
    check("核对阶段链完整（回执/连接/比对/屏障/WAITAOF）",
          [s.get("stage") for s in c1.get("stages", [])]
          == ["receipt", "connect", "verify", "barrier", "waitaof"],
          str([s.get("stage") for s in c1.get("stages", [])]))
    check("确认耗时与 WAITAOF 等待被记录",
          isinstance(c1.get("waited_ms"), (int, float)) and c1["waited_ms"] >= 0
          and c1.get("elapsed_ms") is not None and c1.get("id"),
          f"waited={c1.get('waited_ms')} elapsed={c1.get('elapsed_ms')} id={c1.get('id')}")

    # 历史接口 + 回执列表 latest_check
    st, hist = call("GET", "/api/aof-confirm/checks?limit=10")
    check("核对历史接口包含本次记录",
          st == 200 and any(x.get("id") == c1.get("id") and x.get("seq") == seq1
                            and x.get("verdict") == "confirmed" for x in hist.get("checks", [])),
          json.dumps(hist, ensure_ascii=False)[:300])
    _, recs = call("GET", "/api/receipts?limit=200")
    row1 = next((r for r in recs.get("receipts", []) if r["seq"] == seq1), None)
    check("回执列表合并最近核对状态 latest_check=confirmed",
          row1 and (row1.get("latest_check") or {}).get("verdict") == "confirmed",
          json.dumps((row1 or {}).get("latest_check"), ensure_ascii=False))

    # 2) 两页并发核对 + 期间追加样例
    ra = append_record(f"并发核对-A-{time.time():.3f}")
    rb = append_record(f"并发核对-B-{time.time():.3f}")
    results_concurrent = {}

    def worker(seq, tag):
        try:
            st, data = confirm(seq, seconds=8)
            results_concurrent[tag] = (st, data.get("check", {}))
        except Exception as exc:
            results_concurrent[tag] = (0, {"error": str(exc)})

    ta = threading.Thread(target=worker, args=(ra["seq"], "A"))
    tb = threading.Thread(target=worker, args=(rb["seq"], "B"))
    ta.start(); tb.start()
    appended_during = []
    append_errors = []

    def appender(i):
        try:
            appended_during.append(append_record(f"等待期间追加-{i}-{time.time():.3f}"))
        except Exception as exc:
            append_errors.append(str(exc))

    app_threads = [threading.Thread(target=appender, args=(i,)) for i in range(3)]
    for t in app_threads:
        t.start()
    for t in app_threads:
        t.join()
    ta.join(); tb.join()

    ca = results_concurrent.get("A", (0, {}))[1]
    cb = results_concurrent.get("B", (0, {}))[1]
    check("两个页面并发核对各自返回 confirmed",
          results_concurrent.get("A", (0, {}))[0] == 200 and ca.get("verdict") == "confirmed"
          and results_concurrent.get("B", (0, {}))[0] == 200 and cb.get("verdict") == "confirmed",
          f"A={ca.get('verdict')}/{ca.get('reason')} B={cb.get('verdict')}/{cb.get('reason')}")
    check("并发核对使用各自的 WAITAOF 等待记录",
          (ca.get("waitaof") or {}).get("local") == 1 and (cb.get("waitaof") or {}).get("local") == 1,
          f"A={ca.get('waitaof')} B={cb.get('waitaof')}")
    check("等待期间照常追加 3 条样例且全部成功",
          len(appended_during) == 3 and not append_errors,
          f"n={len(appended_during)} errors={append_errors}")
    during_seqs = sorted(r["seq"] for r in appended_during)
    check("期间追加序号连续递增", during_seqs == list(range(during_seqs[0], during_seqs[0] + 3)),
          str(during_seqs))

    # 3) 缺失分支
    rm = append_record(f"缺失分支-{time.time():.3f}")
    seqm = rm["seq"]
    key_m = f"sample:rec:{seqm}"
    deleted = redis_del(key_m)
    check(f"测试前置：RESP DEL {key_m} 成功（返回 {deleted}）", deleted == "1", f"DEL reply={deleted!r}")
    st, cm_resp = confirm(seqm, seconds=5)
    cm = cm_resp.get("check", {})
    check("记录缺失 → HTTP 200 verdict=mismatch/reason=missing",
          st == 200 and cm.get("verdict") == "mismatch" and cm.get("reason") == "missing",
          json.dumps(cm_resp, ensure_ascii=False)[:400])
    check("缺失结论不调用 WAITAOF（waitaof 为空）且带回回执载荷",
          cm.get("waitaof") is None and bool(cm.get("expected_payload")),
          f"waitaof={cm.get('waitaof')}")

    # 恢复原载荷后重查 → 已落盘（重查重新核对）
    original_payload_m = find_receipt_payload(seqm)
    redis_set(key_m, original_payload_m)
    st, cm2_resp = confirm(seqm, seconds=8)
    cm2 = cm2_resp.get("check", {})
    check("恢复缺失记录的原载荷后重查 → confirmed",
          st == 200 and cm2.get("verdict") == "confirmed" and cm2.get("reason") == "ok",
          json.dumps(cm2_resp, ensure_ascii=False)[:300])

    # 4) 同号异值分支
    rt = append_record(f"同号异值分支-{time.time():.3f}")
    seqt = rt["seq"]
    key_t = f"sample:rec:{seqt}"
    tampered = json.dumps(
        {"seq": seqt, "message": "这是被篡改的同号异值载荷", "created_at": "1970-01-01T00:00:00+00:00",
         "ts": 0}, ensure_ascii=False, separators=(",", ":"))
    redis_set(key_t, tampered)
    st, ct_resp = confirm(seqt, seconds=5)
    ct = ct_resp.get("check", {})
    check("同号异值 → verdict=mismatch/reason=payload_mismatch",
          st == 200 and ct.get("verdict") == "mismatch" and ct.get("reason") == "payload_mismatch",
          json.dumps(ct_resp, ensure_ascii=False)[:400])
    check("不符响应同时给出回执原载荷与线上异值载荷",
          ct.get("expected_payload") and ct.get("live_payload")
          and ct["expected_payload"] != ct["live_payload"] and ct["live_payload"] == tampered,
          "载荷比对字段缺失或相等")
    check("同号异值结论已落核对历史",
          any(x.get("seq") == seqt and x.get("verdict") == "mismatch"
              and x.get("reason") == "payload_mismatch" for x in
              call("GET", "/api/aof-confirm/checks?limit=50")[1].get("checks", [])),
          "历史中未找到 mismatch 记录")

    # 恢复后重查
    original_payload_t = find_receipt_payload(seqt)
    redis_set(key_t, original_payload_t)
    st, ct2_resp = confirm(seqt, seconds=8)
    ct2 = ct2_resp.get("check", {})
    check("把异值恢复为回执原载荷后重查 → confirmed",
          st == 200 and ct2.get("verdict") == "confirmed",
          json.dumps(ct2_resp, ensure_ascii=False)[:300])

    # 5) 参数 / 404
    st, bad = call("POST", "/api/aof-confirm", {"seq": "not-a-number"})
    check("非法 seq 返回 400", st == 400 and "error" in bad, f"status={st} body={bad}")
    st, bad2 = call("POST", "/api/aof-confirm", {"seq": 9_999_999})
    check("台账中不存在的回执序号返回 404", st == 404 and "error" in bad2, f"status={st} body={bad2}")
    st, bad3 = call("POST", "/api/aof-confirm", {"seq": seq1, "max_wait_ms": "not-a-number"})
    check("非法等待时间返回 400", st == 400, f"status={st} body={bad3}")
    st, hist2 = call("GET", "/api/aof-confirm/checks?limit=5")
    check("历史接口 limit 生效", st == 200 and len(hist2.get("checks", [])) <= 5
          and len(hist2.get("checks", [])) > 0, f"n={len(hist2.get('checks', []))}")

    # 汇总
    passed = sum(1 for _, ok, _ in results if ok)
    failed = sum(1 for _, ok, _ in results if not ok)
    print("\n== AOF 落盘核对自测汇总 ==")
    print(f"通过 {passed} / {len(results)}，失败 {failed}")
    if failed:
        print("失败项：")
        for name, ok, detail in results:
            if not ok:
                print(f"  - {name} :: {detail}")
        sys.exit(1)
    print("AOF_CONFIRM_SELFTEST_OK ✅")
    sys.exit(0)


if __name__ == "__main__":
    main()
