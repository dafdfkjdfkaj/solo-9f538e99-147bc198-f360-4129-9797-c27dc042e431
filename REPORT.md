# 验收报告：Redis 7 AOF 后台重写备份恢复台

日期：2026-12-06（基线）；**第二轮增量：2026-12-07（重启前 WAITAOF 落盘核对）**
项目目录：`/workspace`　入口：`docker compose up -d --build` → <http://localhost:8000>

---

# 第二轮交付（2026-12-07）：计划重启 Redis 前的回执落盘核对（WAITAOF）

## 0. 任务要求与逐条落实

值班员计划重启 Redis，需要确认某条写入回执对应的记录已刷入**本机 AOF**。
本轮新增“④ 重启前落盘核对”卡片与同一套 API，逐条要求落实如下：

| 要求 | 实现 | 验证 |
|---|---|---|
| 在备份页选一条回执、填最长等待时间 | 回执表新增“核对落盘”列（每行按钮）+ 新卡片下拉框（最近 30 条回执）+ 秒数输入（1–120，默认 10）；两处选择联动同一状态 | jsdom 加载真实 `index.html`/`app.js` 点击流 13 项全过；27 项 API 断言含 DOM id/JS/CSS 检查 |
| 按所选回执的**原序号和载荷**核对线上记录 | `aof_confirm.py` 取 SQLite 回执的 `payload_json`（即 Lua 写入的最终字节），`GET sample:rec:<seq>` 后**逐字节比较**；序号来自回执主键、键名由该序号构造，载荷内 `seq` 与键一致由追加脚本保证 | 正常路径 sha256 双等；缺失/同号异值两分支由 RESP 直接篡改后经页面同一接口验证 |
| 缺失或同号异值都显示**不符** | 终态 `mismatch`，原因 `missing` / `payload_mismatch`；页面红色横幅“✗ 不符”，异值时并排展示回执原载荷与线上实际载荷；不符不调用 WAITAOF | 自测 `[PASS] 记录缺失 → mismatch/missing`、`[PASS] 同号异值 → mismatch/payload_mismatch`、响应带回双方载荷 |
| 取得覆盖这条记录的 Redis 本机刷盘确认后才显示**已落盘** | 比对一致后，在**同一连接的 pipeline** 上先写 24h TTL 屏障标记 `sample:aof-confirm:<seq>:<id>`，再发 `WAITAOF 1 0 <剩余ms>`；首返回值 `local=1`（`fsynced_reploff >= 该连接写偏移`）才判 `confirmed`。屏障晚于目标记录，fsync 覆盖屏障偏移即覆盖目标 SET（见下“关键语义”） | 正常路径实测 WAITAOF `[1,0]`，everysec 下等待 0.4–1.2s；阶段链 `receipt→connect→verify→barrier→waitaof` 全 ok |
| 两张页面可同时查，各按所填时限结束，期间照常追加样例 | 每次核对独立 Flask 请求 + 独立 Redis 客户端/连接；等待只阻塞 WAITAOF 所在连接；gunicorn gthread 16 线程。服务端 WAITAOF timeout 即用户所填时限（客户端 socket 超时放宽到 +15s） | 自测双线程并发核对两条回执均 confirmed，同时 3 条追加全部 201 且序号连续；故障演练 B 用 1200ms/2600ms 两个并发等待，实测 1284ms / 2688ms 各自结束 |
| 超时、断线、确认途中重启 → 本次**未确认**，重查重新核对 | 三态 `unconfirmed` + 原因 `timeout/disconnected/restarted/unreachable/unsupported`；连接异常后用新连接在 6s 窗口探测 `run_id/uptime`：不可达→断线，run_id 变化→重启。每次请求都重新读台账、读线上、重发 WAITAOF，无缓存结论 | 故障演练 11/11：appendfsync=no 实例确定性超时 `[0,0]`（1551ms≈1500ms）；SIGKILL 不重启 → `disconnected` 7.5s 返回（`Connection closed by server`）；SIGKILL 后立即同端口重启 → `restarted` 1.8s 返回，run_id `3dc5bbc5bba7→b898583542b5`；重启后重查走完整流程 |
| 交付可启动的 Docker Compose，线上用支持 WAITAOF 的 Redis 7 | `docker-compose.yml` 与 `web/Dockerfile` 均固定 `redis:7.4`（WAITAOF 自 7.2.0）；新增 `AOF_CONFIRM_*` 环境变量；YAML 解析通过 | 沙箱无 Docker（见“实测环境”），但同一代码在从源码构建的 **Redis 7.4.12** 上全量验证，并用 **Flask 2.2.5 + redis-py 4.3.6**（与 `redis:7.4` 镜像内 Debian bookworm 自带包同代）跑通 27/27 |
| 核对改动后从网页试跑正常与异常路径，交代做成/测到/待补 | 见本报告与 `docs/evidence/aof-confirm-*.log`；README 增补操作与脚本说明 | 见下“测试结果”与“待补项” |

## 1. 改动清单（均在 `/workspace`）

**新增**
- `web/backupconsole/aof_confirm.py`：核对核心。参数规范（50ms–120s，默认 10s）、
  回执读取、线上记录逐字节比对、版本能力判断、同连接屏障 + `WAITAOF`、
  超时/断线/重启分类（run_id 探测）、三态结论与阶段链、审计落库。
- `scripts/aof_confirm_selftest.py`：27 项标准库 E2E（含极简 RESP 客户端做
  DEL/SET 篡改与恢复）。
- `scripts/aof_confirm_fault_drill.py`：11 项异常演练，自管 `appendfsync no`
  Redis 进程（生成配置、启动、SIGKILL、同端口重启、清理），可复跑。
- `docs/evidence/aof-confirm-selftest.log`、`aof-confirm-selftest-run1.log`、
  `aof-confirm-selftest-compat-flask22-redis43.log`、
  `aof-confirm-fault-drill.log`、`aof-confirm-page-jsdom-smoke.log`：真实运行日志。

**修改**
- `web/backupconsole/config.py`：新增 `AOF_CONFIRM_DEFAULT/MIN/MAX_WAIT_MS`、
  `AOF_CONFIRM_PROBE_SECONDS`。
- `web/backupconsole/ledger.py`：新增 `aof_checks` 审计表（seq/verdict/reason/
  时限/耗时/WAITAOF 计数/run_id 前后/sha256/阶段 JSON/时间）与
  `get_receipt / add_aof_check / aof_checks / latest_aof_checks`；启动时
  `CREATE TABLE IF NOT EXISTS`，旧台账自动升级。
- `web/backupconsole/redis_ops.py`：`make_client` 增加 `socket_connect_timeout`
  透传；新增 `parse_redis_version / waitaof_supported`；`server_status` 输出
  `waitaof_supported`。
- `web/backupconsole/routes.py`：`POST /api/aof-confirm`、
  `GET /api/aof-confirm/checks`；`GET /api/receipts` 合并每条回执的
  `latest_check`。核对结论（含不符/未确认）一律 HTTP 200，仅参数 400、
  回执不存在 404。
- `web/templates/index.html`：左列回执表加“落盘核对”列；主网格后新增
  “④ 计划重启 Redis 前 · 回执落盘核对（WAITAOF 本机 AOF）”卡片
  （选择/时限/按钮/结果横幅/五阶段/最近核对表/能力标签）；原恢复段改为 ⑤；
  页脚更新。
- `web/static/app.js`：回执表渲染核对按钮与最近徽标、下拉联动与选择保持、
  核对请求与 100ms 计时、三态横幅/阶段/载荷对比/历史渲染、能力标签、
  全局 `data-aof-pick` 委托、初始化与轮询接入。
- `web/static/style.css`：三态横幅（绿/红/黄/蓝待办）、结论徽章、阶段列表、
  双栏载荷、行内徽标、响应式样式。
- `docker-compose.yml`：`redis:7` → `redis:7.4`（服务与注释），web 环境增加
  4 个 `AOF_CONFIRM_*` 变量。
- `web/Dockerfile`：`FROM redis:7` → `FROM redis:7.4` 并更新说明。
- `README.md`：功能简介、页面流程 ④/⑤、API 表、WAITAOF 屏障语义、
  两个新脚本用法、代码结构与 7.2+ 版本要求。

未改动封存/恢复主流程的任何逻辑；原 `scripts/selftest.py` 未改。

## 2. 关键语义：为什么需要“屏障标记”而不是直接 WAITAOF

读 Redis 7.4.12 源码（`src/replication.c::waitaofCommand`、
`src/blocked.c::replyToBlockedClientTimedOut`、`src/server.c:3734`）并实测确认：

- `WAITAOF numlocal numreplicas timeout`（since 7.2.0）按**该连接自己的写偏移
  `c->woff`** 判断：`acklocal = server.fsynced_reploff >= c->woff`，回复
  两元素数组 `[local(0/1), replica_count]`；超时回复同样是
  `[fsynced_reploff>=offset, replica_acks]`。
- 新连接 `c->woff=0`，只做 INFO/GET 不更新它（`woff` 仅在命令引发传播、
  `master_repl_offset` 变化后于 `call()` 末尾赋值）。实测在 everysec 实例上
  新连接裸调 `WAITAOF 1 0 2000` 1ms 即返回 `[1,0]`——这是**空洞确认**，
  不能证明早先回执已刷盘。
- 采用与 WAIT 相同的“写后等待”模式：在核对连接的同一 pipeline 上先写屏障
  标记（该连接 `woff` 推进到屏障偏移），再 WAITAOF。实测：
  - `appendfsync everysec`（交付配置）：屏障+WAITAOF 返回 `[True, [1,0]]`，
    耗时 846ms（等每秒 fsync 节拍），证明确在等待 fsync 覆盖；
  - `appendfsync no`（故障演练实例）：返回 `[True, [0,0]]`，耗时 1558ms
    （=1500ms 时限 + 开销），确定性复现超时。
- AOF fsync 偏移沿复制偏移坐标全局单调，MP-AOF 重写切换时代码有
  `AOF_WAIT_REWRITE` 排空 bio 并重置/交接 `fsynced_reploff` 的处理；
  屏障晚于目标记录，故“屏障被 fsync 覆盖”蕴含“目标回执 SET 已在本机 AOF”。
  若确认途中发生重写/重启导致无法满足，本轮一律按未确认处理，重查即可。

## 3. 实测环境（如实说明）

- 本沙箱**没有 Docker CLI / dockerd / docker.sock**（与 2026-12-06 基线轮相同），
  因此未能实际 `docker compose up --build`。Compose 与 Dockerfile 已做
  YAML 解析、逐文件审查，且把运行时代码放到**与镜像同代的依赖**上验证：
- Redis：从 `https://download.redis.io/releases/redis-7.4.12.tar.gz` 源码
  构建（`make -j CC=gcc BUILD_TLS=no MALLOC=libc`；沙箱 `/usr/local/bin/cc`
  是调用任务入口的包装脚本会拒绝编译参数，故显式 `CC=gcc`；deps 需先单独
  `make -C deps CC=gcc hiredis linenoise lua hdr_histogram fpconv`）。
  二进制 `redis-server v=7.4.12`，`WAITAOF` 命令存在。
  - 主栈：`127.0.0.1:6380`，配置同 `redis/redis.conf` 策略（MP-AOF、
    `appendfsync everysec`、关自动重写、关 RDB），数据目录 `/tmp/aofwork/runtime/live`。
  - 异常栈：`127.0.0.1:6381`，`appendfsync no`（确定性超时/可 kill）。
- 主 Web：Python 3.11 venv，Flask 3.0.3 + redis-py 5.0.8 + gunicorn 22
  （1 worker / gthread 16 线程，与 Dockerfile CMD 同模型），`/workspace/web`
  同一份代码，:8000，回归轮设 `SEAL_CAPTURE_DELAY_MS=1500`。
- 兼容 Web：独立 venv，**Flask 2.2.5 + Werkzeug 2.3.8 + redis-py 4.3.6**
  （对应 `redis:7.4` 镜像 Debian bookworm 的 `python3-flask/python3-redis`
  同代），:8002，独立 DATA_DIR/BACKUP_DIR，跑同一套 27 项断言。
- 页面接线：Node v22 + jsdom 24（`/tmp/aofwork/jsdom`），加载真实
  `http://127.0.0.1:8000/` 页面与 `/static/app.js`，把 `fetch` 桥接到真实
  后端，模拟点击。沙箱无 Chromium/Playwright，未做真实浏览器渲染。

## 4. 测试结果（全部留存日志）

| 套件 | 结果 | 日志 |
|---|---|---|
| 原 35 项端到端回归（封存/并发截点/重试/终败保留旧点/恢复）在**接入新代码后**的干净栈上复跑 | **35/35 通过** | `docs/evidence/selftest-aof-feature-regression.log` |
| 新增落盘核对套件（Flask3 + redis-py5，:8000/6380） | **27/27 通过** | `docs/evidence/aof-confirm-selftest.log`（首轮 `aof-confirm-selftest-run1.log` 同为 27/27） |
| 同一新套件在镜像同代依赖（Flask 2.2.5 / redis-py 4.3.6，:8002） | **27/27 通过** | `docs/evidence/aof-confirm-selftest-compat-flask22-redis43.log` |
| 异常路径演练（交付脚本，自管 Redis） | **11/11 通过** | `docs/evidence/aof-confirm-fault-drill.log` |
| jsdom 真实 app.js 点击流（追加→选回执→核对→缺失不符→恢复重查） | **13/13 通过** | `docs/evidence/aof-confirm-page-jsdom-smoke.log` |
| 静态检查 | `node --check app.js` 通过；全部模块 `py_compile` 通过；id 一致性检查：50 个 HTML id / 45 个 JS 引用 id 无缺失；`yaml.safe_load(docker-compose.yml)` 通过 | 本轮命令输出 |

关键实测摘录：

- 正常确认（页面/jsdom 与 API 多次）：
  `verdict=confirmed reason=ok waitaof={'reply':[1,0],'local':1,'replicas':0,'waited_ms':678.4}`，
  阶段链五段全 ok；jsdom 点击流中回执 #29 首次确认等待 583ms、恢复后重查 432ms。
- 不符两分支：RESP `DEL sample:rec:10` 后
  `verdict=mismatch reason=missing`；把同序号键改成异值 JSON 后
  `verdict=mismatch reason=payload_mismatch`，响应 `expected_payload != live_payload`；
  用台账原载荷恢复后重查均回到 `confirmed`。
- 双页并发 + 期间写入：两个确认线程同时返回 confirmed；3 条追加全部 201，
  序号连续。
- 异常演练时间线（交付脚本日志原文要点）：
  - A：`A 超时: unconfirmed/timeout waited=1551.1 waitaof={'reply':[0,0],...,'timeout_ms':1497}`；
  - B：`短(1200): timeout waited=1284.4 | 长(2600): timeout waited=2687.8`；
  - C：`C 断线: unconfirmed/disconnected http=7519ms msg=... ConnectionError: Connection closed by server.`；
  - D：`D 重启: unconfirmed/restarted run_id 3dc5bbc5bba7→b898583542b5 http=1808ms`；
  - E：重启后重查 `reason=timeout reply=[0,0]`（新进程正常服务，证明重查重新核对）。
- 回归套件关键项仍全部通过，包括“封存 #1 截点=5 且精确剔除并发 [6,7,8,9]”、
  “#2 重试 2 次后成功 current=#2”、“#3 耗尽失败且 current 仍 #2”、
  “旧点 #2 恢复读回恰好 1..10”。

## 5. 本轮过程中发现并处理的问题

1. **`make_client()` 不接受 `socket_connect_timeout`**：新模块用独立长超时客户端
   时首调 500 `TypeError`；已给 `redis_ops.make_client` 增加该参数并重启验证。
   该错误在第一次 API 试跑即暴露并修复。
2. **故障演练 harness 的进程识别坑（测试脚本问题，非产品代码）**：第一版临时
   演练按配置文件路径扫描 `/proc/*/cmdline` 找 Redis，但 Redis 启动后用
   setproctitle 把 cmdline 改写为 `redis-server 127.0.0.1:6381`，导致误杀了
   自己拉起的、因端口占用而退出的重复进程，真正的监听者未被 kill，C/D 假超时。
   改为按改写后的标题 `127.0.0.1:<port>` 定位真实监听 PID 后，C/D 分类全部
   正确。修复后的逻辑已固化进交付的 `scripts/aof_confirm_fault_drill.py`
   并复跑 11/11。
3. **jsdom RESP 辅助连接未解析回复**：初版 Node 辅助等 `end` 事件，而 Redis
   回复后保持连接导致 5s 超时；改为收到首个数据块即解析并销毁连接，页面冒烟
   随即全绿。

## 6. 本轮待补 / 已知限制

1. **仍未在本沙箱实际执行 `docker compose up -d --build`**（环境无 Docker）。
   已用 YAML 校验、`redis:7.4` 同代源码二进制 7.4.12、镜像同代 Python 依赖
   （Flask 2.2/redis-py 4.3）等价验证；在有 Docker 的环境首次启动时建议观察
   镜像构建（apt 安装 `python3-flask/python3-redis/gunicorn`）与
   8000/6390/6379 端口发布，并在页面卡片确认能力标签为
   “WAITAOF 可用 · Redis 7.4.x”。
2. **未做真实浏览器自动化**（无 Chromium/Playwright）；页面交互由 jsdom 加载
   真实脚本驱动点击流覆盖，视觉/布局仅经 CSS 审查与 id 一致性检查。
3. 落盘核对是**同步请求**（最长占用一个 gthread 线程至用户时限，封顶 120s <
   gunicorn 240s）；它不产生后台任务表，结论落 `aof_checks` 审计表但不做
   服务端推送。若未来需要超长等待或跨进程/多副本，应改为异步任务 + SSE/轮询。
4. 屏障标记键 `sample:aof-confirm:<seq>:<id>` 带 24h TTL，不计入
   `sample:rec:*` 样例集合，不影响封存截点/校验；但会出现在线上 AOF 流中
   （每个核对一次小 SET）。如需零附加写入，可改为更紧的偏移方案，但当前
   架构下屏障是“覆盖该记录”最稳妥、且语义可证明的做法。
5. 重启分类依赖 `run_id` 变化与 6s 探测窗口；若 Redis 重启极快且恰好在
   WAITAOF 正常返回的同一瞬间完成切换，理论上可能落在边界结果，但所有
   非 confirmed 结论都提示“可重查”，符合“本次未确认、重查重新核对”的
   产品语义。Compose 下用 `docker compose restart redis` 做真实演练的步骤
   已写进 `scripts/aof_confirm_fault_drill.py` 头部注释。
6. 与基线相同：API 无鉴权、故障注入接口默认开启（`ENABLE_FAULT_INJECT=1`），
   对外部署应置 0 并加反代鉴权/TLS；代码改动目前在工作区，未提交 git
   （按约定仅在用户要求时提交）。

---

# 基线验收报告（2026-12-06）：Redis 7 AOF 后台重写备份恢复台

日期：2026-12-06　项目目录：`/workspace`　入口：`docker compose up -d --build` → <http://localhost:8000>


## 一、需求与实现对照

| 需求 | 实现 | 验证方式 |
|---|---|---|
| Flask 做 Redis 7 备份页 | `web/`（Flask 3 开发 / 兼容镜像内 Flask 2.2）+ 原生中文单页 `templates/index.html` + `static/app.js`（零外部 CDN 依赖） | 页面与静态资源 HTTP 200；37 个 JS 引用的 DOM id 全部存在 |
| 可追加带序号的样例记录 | Lua 原子脚本 `INCR sample:seq` + `SET sample:rec:<n>`，载荷内含序号/内容/时间；SQLite 回执台账记录最终载荷与等候时间 | 自测追加 5 条序号 `[1..5]`、并发 4 条 `[6..9]` 全部回执；回执 `wait_ms` 0.6–1.3ms |
| 触发后台重写 | `POST /api/rewrite` → `BGREWRITEAOF`；页面轮询 `INFO persistence` 的 `aof_rewrite_in_progress/scheduled`、`aof_last_bgrewrite_status` 与耗时；`redis.conf` 关闭自动重写 | 自测触发成功；封存流程内隔离实例重写多次返回 `status=ok` |
| 以取样时最新已确认序号为截点 | 封存第一步 `GET sample:seq` 得 N 并写入任务/`backup.json`；追加脚本原子性保证该序号即已确认前缀 | 三轮自测中 `job.cutoff` 与取样前最后回执序号一致（5、10、11） |
| 备份含配套 AOF 清单和数据文件 | 复制 `appendonly.aof.manifest` 及其列出的 `*.base.rdb`/`*.incr.aof`，逐文件 sha256；成品目录 `backups/<id>/aof/` 为标准 MP-AOF 集 | 产物核对：清单 `file appendonly.aof.3.base.rdb seq 3 type b` + `...incr.aof`；sha256 全部 `match=True`；API 文件列表含 manifest+数据文件 |
| 用备份启动独立 Redis 恰好读回截至截点记录 | `redis_instance.py` 以子进程启动独立 `redis-server`（独立工作目录/随机端口/独立进程）；先校验原始捕获，再在隔离实例剔除 N 后记录并回退计数器、自行重写固化；最后用成品启动**第二个全新独立 Redis**，断言序号集合严格 `1..N`、载荷与 SQLite 回执逐字节一致、计数器=N | 最终自测 35/35；如截点 5 的点在端口 39809 读回恰好 5 条且内容一致；current（截点 10）在端口 53029/受管 6390 读回恰好 10 条 |
| 校验通过才可替换上一个可用恢复点 | 仅在全部校验通过后 `promote_current()`：`current` 临时符号链接 + `os.replace` 原子改名，另写 `current-pointer.json` | 失败演练后 `GET /api/backups` 的 `current` 仍为旧点 `20261206-125603-52a59b`，`/api/status` 一致，旧点可再次启动恢复并读回 1..10 |
| 重写切换撞上封存可重试 | 捕获以清单为准复制+重新解析校验+独立实例加载+截点内完整性检查；`ManifestError/CollisionError/启动失败` 按 `SEAL_MAX_ATTEMPTS=3` 指数退避重试（0.3s/0.6s） | 故障注入 2 次碰撞 → 第 3 次成功，任务 `attempt=3 retry=2`，事件流含两条 warn 重试；自然碰撞与注入走同一异常分支 |
| 最终失败保留原恢复点 | 重试耗尽抛 `SealError`，失败路径**不调用** promote；写 `status=failed` 的 `backup.json` 与完整事件；`current` 不动 | 注入 10 次失败 → 封存 #3 失败（5.40s、3 次尝试）；current 保持 #2；#2 恢复读回 `1..10` 全对 |
| 封存期间仍接受写入，页面显示回执和等候时间 | 封存跑在后台线程，写入接口无锁、不等待封存；回执含服务端 `wait_ms` 与 Redis 往返；页面回执表 + 最新回执卡 + 前端往返耗时 | 封存 #1 期间并发写入 6–9 全部 201，最大 `wait_ms=1.32ms`；封存事件证实捕获到 9 条并精确剔除 `[6,7,8,9]` |
| Docker Compose 启动 | `docker-compose.yml`：`redis:7`（健康检查、AOF 配置、命名卷）+ `web`（`web/Dockerfile` 基于 `redis:7` 装 Python/Flask/redis-py/gunicorn，发布 8000/6390，只读共享 redis 数据卷到 `/live-data`） | compose YAML 解析通过、服务/卷/网络齐全；镜像内依赖版本用同代包做了兼容冒烟（见下） |
| 收尾核对改动并自测、写明结果与待补项 | 本报告 + `docs/evidence/` 日志；`scripts/selftest.py` 可复跑 | 见下 |

## 二、实测环境（如实说明）

- 本 Agent 沙箱**没有 Docker CLI、没有 dockerd、也没有 `/var/run/docker.sock`**（关闭沙箱重试同样不存在），
  因此无法在本轮实际执行 `docker compose up --build`。Compose 交付物已通过 YAML 解析与逐文件审查，
  并在沙箱内用**真实 Redis 7 二进制 + 同一套 Flask 代码**完成端到端验证：
  - Redis：Debian 官方源 `redis-server 7.0.15-1~deb12u7` 解压到 `/tmp/redis7-deb`（含 liblzf1/libjemalloc2 依赖），
    以 MP-AOF 模式运行于 `127.0.0.1:6380`，配置与 `redis/redis.conf` 同策略（appendonly、关自动重写、关 RDB）。
  - 主测 Web：Python 3.11 venv，Flask 3.0.3 + redis-py 5.0.8 + gunicorn 22.0.0（gthread 1 worker/8 线程），
    业务代码与容器内完全同一份 `/workspace/web`。
  - 兼容冒烟：另用 `--target` 安装 **Flask 2.2.5 + Werkzeug 2.3.8 + redis-py 4.3.6**
    （与 `redis:7` 镜像内 Debian bookworm `python3-flask/python3-redis/gunicorn` 同代），
    以 Flask 内置服务器在 8001 端口启动同一应用：`/api/health` 200（2.8ms）、
    `POST /api/records` 201（seq=12，wait 0.64ms）、`/api/status` 显示 Redis 7.0.15 可达。
  - 静态检查：`node --check web/static/app.js` 通过；`python -m py_compile` 全部模块通过；
    `yaml.safe_load(docker-compose.yml)` 通过；前端 41 个 HTML id 与 37 个 JS 选择器引用核对无缺失。

## 三、最终自测结果（35/35 全部通过）

命令：`BASE_URL=http://127.0.0.1:8000 python3 scripts/selftest.py`
完整日志：[`docs/evidence/selftest-final.log`](docs/evidence/selftest-final.log)（退出码 0，耗时 20.1s；
该轮为确定性覆盖对齐分支设置了 `SEAL_CAPTURE_DELAY_MS=1500`，每次捕获增加 1.5s 等待；
不带该钩子的同类全套自测约 8–10s，见 `selftest-run-2.log`/`selftest-run-3.log`）。

交付前又在**清空全部运行态、使用最终磁盘代码**的环境跑了精简冒烟
（[`docs/evidence/final-smoke-after-cleanup.log`](docs/evidence/final-smoke-after-cleanup.log)）：
追加 3 条 → 触发重写 → 封存（第 1 次尝试成功，cutoff=3）→ current 原子切换 →
页面同款恢复接口启动独立 Redis，读回序号 `[1, 2, 3]` 且消息逐字一致，`FINAL_SMOKE_OK`。

```
通过 35 / 35，失败 0
全部断言通过 ✅
```

关键断言摘录：

- `[PASS] 封存取样截点等于取样前最新已确认序号 N0 -- sampled cutoff=5 vs n0=5`
- `[PASS] 封存期间仍接受写入（4 条全部回执） -- cutoff=5, concurrent seqs=[6, 7, 8, 9]`
- `[PASS] 并发写入等候时间有记录且未被封存阻塞 -- max_wait_ms=1.32`
- `[PASS] 对齐事件精确剔除截点后的并发写入 [6, 7, 8, 9]`
- `[PASS] 备份包含 AOF 清单 appendonly.aof.manifest` 且含 `*.base.rdb`/`*.incr.aof`
- `[PASS] 备份独立校验通过（恰好 1..N0） -- {"ok": true, "cutoff": 5, "record_count": 5, "counter": 5, "problems": [], "redis_version": "7.0.15"}`
- `[PASS] 恢复 Redis 恰好读回截至截点的记录 1..N0` / `恢复记录内容与写入回执一致`
- `[PASS] 封存 #2 经重试后成功` / `[PASS] 事件流出现碰撞重试记录 -- attempt=3`
- `[PASS] 封存 #3 重试耗尽后失败` / `[PASS] 失败事件明确保留原恢复点`
- `[PASS] 失败后 current 仍指向 #2` / `[PASS] 原恢复点 #2 仍可启动独立 Redis`
- `[PASS] 原恢复点 #2 读回恰好 1..N1 -- count=10 n1=10`

### 真实封存时间线（来自 `backups/*/backup.json`，核对记录见 `docs/evidence/artifact-inspection.txt`）

封存 #1 `20261206-125558-242ddd`（截点 5，真实并发写入场景，事件跨度 2.61s）：

```
12:55:58.554 sample   取样完成：N=5
12:55:58.554 capture  第 1/3 次复制线上 AOF（含 1.5s 自测延迟）
12:56:00.056 capture  复制并自检通过：manifest + 2 个数据文件
12:56:00.311 stage    独立 Redis 127.0.0.1:35359 加载原始捕获：9 条，最大序号 9   ← 含并发 6..9
12:56:00.312 align    剔除截点 N=5 之后的 4 条越界记录 [6, 7, 8, 9]，计数器回退为 5
12:56:00.877 rewrite 隔离实例 BGREWRITEAOF 完成 status=ok
12:56:01.161 verify   全新独立 Redis 端口 39809 读回恰好 5 条，与回执台账逐字节一致
```

封存 #2 `20261206-125603-52a59b`（碰撞重试演练，3 次尝试，事件跨度 6.51s）：
第 1、2 次捕获分别注入 `CollisionError` 并按 0.3s/0.6s 退避重试，第 3 次成功；
成品在端口 53029 校验恰好 10 条；随后原子切换为 `current -> 20261206-125603-52a59b`
（`docs/evidence/sample-current-backup-manifest.json` 为该点完整 `backup.json`，
其中 `appendonly.aof.3.base.rdb` 1358 字节 sha256 与清单记录一致，`appendonly.aof.3.incr.aof` 0 字节）。

封存 #3 `20261206-125611-4d68c7`（终败演练，5.40s）：3 次尝试均注入碰撞失败，
生成 `status=failed` 的 `backup.json` 与 `logs/seal.log`，**无 `aof/` 成品、未触碰 current**。

### 自测中发现并修复的问题

1. **故障注入接口自死锁**：`FaultController` 初版用不可重入 `threading.Lock`，
   `reset()/set_capture_fail_times()` 持锁后调用同样取锁的 `state()` 导致 POST
   `/api/admin/fault` 永久挂起（首轮自测 `selftest-run-1.log` 留下超时 traceback）。
   改为 `RLock` 后该接口 2ms 返回，后续全部演练通过。
2. **`current` 符号链接被误列为恢复点**：`list_recovery_points()` 用 `is_dir()`
   跟随符号链接，使 `current`（名字 7 字符通过 ID 正则）产生重复条目；改为跳过 `is_symlink()`。
3. **清单文件名未进 API 文件列表**：`files` 只含数据文件，页面看不到 manifest；
   已在元数据/API/事件中把 `appendonly.aof.manifest` 置于文件列表首位。
4. **终态与最后事件的竞态**：初版先置 `status=failed/succeeded` 再追加收尾事件，
   轮询方可能提前结束；改为先补齐全部事件再置终态（失败清单落盘也移到“保留旧点”事件之后）。
5. **前端按钮忙态文案覆盖**：`setBusy` 在 1.5s 轮询重复调用时把原始文案覆盖成“重写中…”，
   已改为仅在首次记录 `dataset.origin`。

## 四、复现方式

```bash
# 有 Docker 的环境（交付目标路径）
cd /workspace
docker compose up -d --build
# 浏览器打开 http://localhost:8000，按页面 ①→②→③→④ 操作；
# 或直接跑 API 自测（容器起来后在宿主执行）：
python3 scripts/selftest.py
```

无 Docker 时按 README“本地原生 Redis 自测”一节用 Redis 7 二进制 + 虚拟env 复现
（本轮即如此完成，证据在 `docs/evidence/`）。

## 五、待补项 / 已知限制

1. **未在本沙箱实际构建/启动 Compose**（环境无 Docker 守护进程）。Compose 语法与镜像依赖
   已做等价验证；首次在有 Docker 的环境执行 `docker compose up -d --build` 时建议观察一次
   镜像构建（apt 安装 `python3-flask/python3-redis/gunicorn`）与三个端口发布。
2. **未做真实浏览器自动化**（环境无 Chromium/Playwright）；页面经静态资源、DOM id 一致性
   与 35 项 API 级 E2E 覆盖，API 即页面所调用的同一套接口。
3. 封存任务表保存在 gunicorn 单 worker 进程内存（每任务另有 `backups/<id>/backup.json`
   与 `logs/seal.log` 落盘）；Web 进程重启后“进行中”的任务不会自动续跑，已完成恢复点不受影响，
   `GET /api/seals/<id>` 对内存缺失任务会回退读 `backup.json`。多副本/高可用需换外部任务队列。
4. 恢复点目前保存在本地绑定卷 `./backups`，未做异地/对象存储、加密与轮转清理
   （所有 verified 点均保留，可后续加保留策略与上传）。
5. 受管恢复实例同一时间只运行一个、固定端口 6390，切换恢复点需先停止；一次性校验实例使用
   随机回环端口且用完即销毁。
6. 工具定位为内网值班台，API 暂无认证/鉴权；镜像默认开启故障注入接口
   （`ENABLE_FAULT_INJECT=1`）。对外部署应设置 `ENABLE_FAULT_INJECT=0` 并在反向代理加鉴权/TLS。
7. 写入用 `appendfsync everysec`，AOF 尾部可能有秒级延迟；截点以 Redis 原子序号为准，
   且恢复点经过独立实例前缀精确校验，不受尾部撕裂影响（加载开启 `aof-load-truncated yes`，
   捕获完整性不足会触发重试）。
8. 代码改动目前均在工作区未提交 git（按约定仅在用户要求时提交）；需要的话可再整理提交。
