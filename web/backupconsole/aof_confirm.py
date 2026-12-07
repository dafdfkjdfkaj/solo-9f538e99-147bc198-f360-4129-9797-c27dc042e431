"""重启 Redis 前的“写入回执 → 线上记录 → 本机 AOF 刷盘”核对。

值班场景：计划重启线上 Redis 时，需要确认某条写入回执对应的记录已经刷入
**本机 AOF**。本模块的判定只有三种终态：

* ``confirmed``（已落盘）：线上 ``sample:rec:<seq>`` 与回执台账中该序号的
  最终载荷**逐字节一致**，并且 Redis 7 的 ``WAITAOF`` 确认本机 AOF 的 fsync
  偏移已经覆盖本次核对写入的“屏障标记”。屏障与 ``WAITAOF`` 在**同一条连接**
  上先后执行（``WAITAOF`` 按该连接的写偏移 ``c->woff`` 等待），屏障写入晚于
  目标回执记录，因此“fsync 覆盖屏障偏移”等价于“覆盖目标记录的 SET”。
* ``mismatch``（不符）：按回执原序号读取线上记录时**缺失**，或同序号键的
  载荷与回执**不同**（同号异值）。此分支不调用 WAITAOF。
* ``unconfirmed``（未确认）：所填时限内未取得本机刷盘确认（超时）、等待期间
  Redis 断线、或 Redis 在确认途中重启（run_id 变化）、Redis 不可达、版本不
  支持 WAITAOF。本次不下结论；重新调用会从头重新核对。

并发：每次调用使用独立 Redis 客户端与独立连接，两个浏览器标签页可同时核对
不同回执，各自受自己的 ``max_wait_ms`` 约束；等待只阻塞 WAITAOF 所在连接，
不影响其它请求追加样例。

兼容性：``WAITAOF`` 自 Redis 7.2 提供；这里通过 ``execute_command`` 直接发
命令，不依赖 redis-py 新版本的封装（镜像内 redis-py 4.3 也能运行）。
"""
import json
import time
import uuid

import redis

from . import config, redis_ops
from .ledger import now_iso, sha256_text

# 终态（前端按这三个值渲染）
CONFIRMED = "confirmed"
MISMATCH = "mismatch"
UNCONFIRMED = "unconfirmed"

# 原因码
REASON_OK = "ok"
REASON_MISSING = "missing"
REASON_PAYLOAD_MISMATCH = "payload_mismatch"
REASON_TIMEOUT = "timeout"
REASON_DISCONNECTED = "disconnected"
REASON_RESTARTED = "restarted"
REASON_UNREACHABLE = "unreachable"
REASON_UNSUPPORTED = "unsupported"
REASON_BAD_REPLY = "bad_reply"
REASON_ERROR = "error"

MARKER_PREFIX = "sample:aof-confirm:"
MARKER_TTL_SECONDS = 86400  # 屏障标记 24h 自动过期，不污染长期数据


class ReceiptNotFound(KeyError):
    """台账中没有该序号的回执（路由层映射为 404）。"""


def clamp_wait_ms(value) -> int:
    """把页面/API 传入的等待时间规范到配置上下限（毫秒）。"""
    try:
        ms = int(round(float(value)))
    except (TypeError, ValueError) as exc:
        raise ValueError("最长等待时间必须是数字") from exc
    return max(config.AOF_CONFIRM_MIN_WAIT_MS, min(config.AOF_CONFIRM_MAX_WAIT_MS, ms))


def parse_wait_from_body(body: dict) -> int:
    """请求体支持 ``max_wait_ms`` 或 ``max_wait_seconds``；缺省用配置默认值。"""
    body = body or {}
    if body.get("max_wait_ms") is not None:
        return clamp_wait_ms(body["max_wait_ms"])
    if body.get("max_wait_seconds") is not None:
        return clamp_wait_ms(float(body["max_wait_seconds"]) * 1000.0)
    return clamp_wait_ms(config.AOF_CONFIRM_DEFAULT_WAIT_MS)


def _probe_redis_identity():
    """故障后短探测：在若干秒内等待 Redis 可达并读取 run_id/uptime/版本。

    用于区分“断线”与“确认途中重启”：重启后新进程 run_id 必然变化；
    若探测窗口内始终不可达，则按断线/不可达处理。
    """
    deadline = time.monotonic() + max(1.0, config.AOF_CONFIRM_PROBE_SECONDS)
    last_error = None
    while time.monotonic() < deadline:
        client = redis_ops.make_client(socket_timeout=3, socket_connect_timeout=3)
        try:
            if client.ping():
                info = client.info()
                return {
                    "reachable": True,
                    "run_id": info.get("run_id"),
                    "uptime_in_seconds": info.get("uptime_in_seconds"),
                    "redis_version": info.get("redis_version"),
                }
        except redis.RedisError as exc:
            last_error = exc
        finally:
            client.close()
        time.sleep(0.3)
    return {
        "reachable": False,
        "error": f"{type(last_error).__name__}: {last_error}" if last_error else "probe timeout",
    }


def _base_check(seq: int, max_wait_ms: int) -> dict:
    return {
        "seq": int(seq),
        "verdict": UNCONFIRMED,
        "reason": REASON_ERROR,
        "max_wait_ms": int(max_wait_ms),
        "waited_ms": None,
        "elapsed_ms": None,
        "receipt_sha256": None,
        "live_sha256": None,
        "redis_version": None,
        "run_id_before": None,
        "run_id_after": None,
        "waitaof": None,
        "message": "",
        "expected_payload": None,
        "live_payload": None,
        "stages": [],
        "created_at": now_iso(),
    }


def run_confirmation(ledger, seq: int, max_wait_ms: int) -> dict:
    """执行一次完整核对；返回可 JSON 序列化的结论字典，并写入 aof_checks 台账。"""
    seq = int(seq)
    max_wait_ms = int(max_wait_ms)
    started = time.perf_counter()
    check = _base_check(seq, max_wait_ms)
    stages = check["stages"]

    def emit(stage: str, ok: bool, message: str):
        stages.append({"stage": stage, "ok": bool(ok), "message": message})

    def finish(verdict: str, reason: str, message: str, **extra) -> dict:
        check["verdict"] = verdict
        check["reason"] = reason
        check["message"] = message
        check["elapsed_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
        check.update(extra)
        try:
            check["id"] = ledger.add_aof_check(check)
        except Exception:  # 审计落盘失败不应改变核对结论
            check["id"] = None
        return check

    receipt = ledger.get_receipt(seq)
    if receipt is None:
        raise ReceiptNotFound(seq)

    expected_payload = receipt["payload_json"]
    expected_sha = receipt.get("payload_sha256") or sha256_text(expected_payload)
    check["receipt_sha256"] = expected_sha
    emit(
        "receipt",
        True,
        f"读取回执 #{seq}：原载荷 {len(expected_payload.encode('utf-8'))} 字节，"
        f"sha256={expected_sha[:16]}…（回执时间 {receipt.get('created_at')}）",
    )

    # 每次核对使用独立客户端；socket 超时略大于 WAITAOF 服务端时限，
    # 保证“按所填时限结束”由 Redis 的 WAITAOF timeout 决定而不是客户端 socket。
    client = redis_ops.make_client(
        socket_timeout=max(10.0, max_wait_ms / 1000.0 + 15.0),
        socket_connect_timeout=5,
    )
    try:
        # 1) 连接与身份（run_id 用于重启判定）
        try:
            info = client.info()
        except redis.RedisError as exc:
            emit("connect", False, f"无法连接线上 Redis：{type(exc).__name__}: {exc}")
            return finish(
                UNCONFIRMED,
                REASON_UNREACHABLE,
                f"线上 Redis 不可达，本次未确认：{type(exc).__name__}: {exc}",
            )

        version = info.get("redis_version")
        run_id_before = info.get("run_id")
        check["redis_version"] = version
        check["run_id_before"] = run_id_before
        emit(
            "connect",
            True,
            f"已连接线上 Redis {version}（run_id {str(run_id_before)[:12]}…），"
            f"aof_enabled={info.get('aof_enabled')}，"
            f"WAITAOF={'可用' if redis_ops.waitaof_supported(version) else '不可用'}",
        )

        # 2) 按回执原序号读取线上记录，逐字节核对原载荷
        record_key = f"{redis_ops.RECORD_PREFIX}{seq}"
        try:
            live_raw = client.get(record_key)
        except redis.RedisError as exc:
            emit("verify", False, f"读取线上记录时连接异常：{type(exc).__name__}: {exc}")
            probe = _probe_redis_identity()
            check["run_id_after"] = probe.get("run_id")
            if probe.get("reachable") and probe.get("run_id") != run_id_before:
                return finish(
                    UNCONFIRMED,
                    REASON_RESTARTED,
                    "核对途中 Redis 重启（run_id 变化），本次未确认，请重新核对",
                    run_id_after=probe.get("run_id"),
                )
            return finish(
                UNCONFIRMED,
                REASON_DISCONNECTED,
                f"读取线上记录时连接断线：{type(exc).__name__}: {exc}",
                run_id_after=probe.get("run_id"),
            )

        if live_raw is None:
            emit("verify", False, f"线上缺少 {record_key}：该序号记录缺失，判定不符")
            return finish(
                MISMATCH,
                REASON_MISSING,
                f"不符：线上 Redis 中不存在回执 #{seq} 对应的记录 {record_key}（缺失）",
                expected_payload=expected_payload,
            )

        live_sha = sha256_text(live_raw)
        check["live_sha256"] = live_sha
        if live_raw != expected_payload:
            emit(
                "verify",
                False,
                f"{record_key} 存在但载荷与回执不一致（同号异值）："
                f"线上 sha256={live_sha[:16]}… vs 回执 sha256={expected_sha[:16]}…",
            )
            return finish(
                MISMATCH,
                REASON_PAYLOAD_MISMATCH,
                f"不符：{record_key} 序号相同但载荷与回执 #{seq} 不一致（同号异值）",
                expected_payload=expected_payload,
                live_payload=live_raw,
            )

        emit(
            "verify",
            True,
            f"{record_key} 存在，载荷与回执 #{seq} 原内容逐字节一致"
            f"（sha256={live_sha[:16]}…）",
        )

        # 3) WAITAOF 能力检查（Redis < 7.2 没有该命令）
        if not redis_ops.waitaof_supported(version):
            emit(
                "waitaof",
                False,
                f"线上 Redis {version} 不支持 WAITAOF（需要 Redis 7.2+），无法取得本机刷盘确认",
            )
            return finish(
                UNCONFIRMED,
                REASON_UNSUPPORTED,
                f"线上 Redis {version} 不支持 WAITAOF，本次无法确认本机 AOF 刷盘",
            )

        # 4) 同连接写屏障 + WAITAOF：屏障偏移覆盖目标记录，等待本机 fsync 到位
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        remaining_ms = max(1, int(max_wait_ms - elapsed_ms))
        marker = f"{MARKER_PREFIX}{seq}:{uuid.uuid4().hex[:10]}"
        marker_value = json.dumps(
            {"kind": "aof-confirm-barrier", "seq": seq, "check_at": now_iso()},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        emit(
            "barrier",
            True,
            f"在同一核对连接写入刷盘屏障 {marker}（TTL {MARKER_TTL_SECONDS}s）；"
            f"屏障晚于回执记录，WAITAOF 确认 fsync 覆盖屏障即覆盖该记录",
        )

        wait_started = time.perf_counter()
        try:
            # pipeline 保证 SET 屏障与 WAITAOF 走同一条连接（同一 c->woff）
            pipe = client.pipeline(transaction=False)
            pipe.set(marker, marker_value, ex=MARKER_TTL_SECONDS)
            pipe.execute_command("WAITAOF", 1, 0, remaining_ms)
            results = pipe.execute()
            waited_ms = round((time.perf_counter() - wait_started) * 1000.0, 1)
            reply = results[1] if isinstance(results, (list, tuple)) and len(results) >= 2 else None
        except redis.RedisError as exc:
            waited_ms = round((time.perf_counter() - wait_started) * 1000.0, 1)
            emit(
                "waitaof",
                False,
                f"WAITAOF 等待期间连接异常（已等待 {waited_ms}ms）："
                f"{type(exc).__name__}: {exc}",
            )
            probe = _probe_redis_identity()
            check["run_id_after"] = probe.get("run_id")
            if probe.get("reachable") and run_id_before and probe.get("run_id") != run_id_before:
                emit(
                    "waitaof",
                    False,
                    f"探测到 Redis 已重启：run_id {str(run_id_before)[:12]} → "
                    f"{str(probe.get('run_id'))[:12]}",
                )
                return finish(
                    UNCONFIRMED,
                    REASON_RESTARTED,
                    "等待刷盘确认途中 Redis 重启，本次显示未确认；重查将重新核对",
                    waited_ms=waited_ms,
                    run_id_after=probe.get("run_id"),
                )
            if not probe.get("reachable"):
                return finish(
                    UNCONFIRMED,
                    REASON_DISCONNECTED,
                    f"等待刷盘确认途中与 Redis 断线且探测窗口内未恢复：{type(exc).__name__}: {exc}",
                    waited_ms=waited_ms,
                    run_id_after=None,
                )
            return finish(
                UNCONFIRMED,
                REASON_DISCONNECTED,
                f"等待刷盘确认途中连接中断（重连后 run_id 未变，按断线处理）："
                f"{type(exc).__name__}: {exc}",
                waited_ms=waited_ms,
                run_id_after=probe.get("run_id"),
            )

        if not isinstance(reply, (list, tuple)) or len(reply) < 2:
            emit("waitaof", False, f"WAITAOF 返回结构异常：{reply!r}")
            return finish(
                UNCONFIRMED,
                REASON_BAD_REPLY,
                f"WAITAOF 返回无法识别：{reply!r}",
                waited_ms=waited_ms,
            )

        local_acks = int(reply[0])
        replica_acks = int(reply[1])
        waitaof_info = {
            "reply": [local_acks, replica_acks],
            "local": local_acks,
            "replicas": replica_acks,
            "waited_ms": waited_ms,
            "timeout_ms": remaining_ms,
        }
        check["waited_ms"] = waited_ms
        check["waitaof"] = waitaof_info

        if local_acks >= 1:
            emit(
                "waitaof",
                True,
                f"WAITAOF 返回 [{local_acks}, {replica_acks}]：本机 AOF fsync 偏移已覆盖"
                f"屏障（即覆盖回执 #{seq} 的记录），等待 {waited_ms}ms（时限 {remaining_ms}ms）",
            )
            return finish(
                CONFIRMED,
                REASON_OK,
                f"已落盘：回执 #{seq} 的记录与台账载荷一致，且 Redis 本机 AOF 刷盘确认已覆盖该记录"
                f"（WAITAOF [{local_acks}, {replica_acks}]，等待 {waited_ms}ms）",
            )

        emit(
            "waitaof",
            False,
            f"WAITAOF 在 {remaining_ms}ms 时限内未确认本机刷盘（返回 [{local_acks}, "
            f"{replica_acks}]，实际等待 {waited_ms}ms）：超时未确认",
        )
        return finish(
            UNCONFIRMED,
            REASON_TIMEOUT,
            f"未确认：{max_wait_ms}ms 最长等待内未取得覆盖回执 #{seq} 记录的本机 AOF 刷盘确认（超时）",
        )
    finally:
        try:
            client.close()
        except Exception:
            pass
