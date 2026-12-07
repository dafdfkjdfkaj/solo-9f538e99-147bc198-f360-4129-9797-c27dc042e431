# Redis 7 AOF 后台重写 · 恢复点备份台（Flask + Docker Compose）

值班场景：Redis 7 开启多部分 AOF（MP-AOF）并在后台 `BGREWRITEAOF` 时，
留一份**可独立恢复**的备份。页面可追加带序号的样例记录、触发后台重写、
封存恢复点；封存以**取样时刻最新已确认序号 N 为截点**，备份包含配套的
`appendonly.aof.manifest` 清单与全部数据文件（`*.base.rdb` / `*.incr.aof`）；
用备份启动**独立 Redis**，恰好读回 `1..N` 条记录并与 Flask 写入回执台账
逐字节比对通过后，才原子替换上一个可用恢复点。重写切换撞上封存会自动重试；
重试耗尽则本次封存失败，**原恢复点保持不变**。封存期间写入照常受理，
页面展示写入回执与等候时间。

**重启前落盘核对（本轮新增）**：计划重启线上 Redis 时，值班员在备份页选一条
写入回执、填写最长等待时间；后端按回执的**原序号 + 原载荷**核对线上记录
（缺失或同号异值都显示“不符”），一致后用 Redis 7 的 `WAITAOF` 取得
**覆盖该记录**的本机 AOF 刷盘确认，页面才显示“已落盘”。超时、断线或 Redis
在确认途中重启均判“未确认”，重查重新核对；多个页面可同时核对、各按各的
时限等待，期间照常追加样例。Compose 线上服务固定 `redis:7.4`（WAITAOF 自
7.2 起提供）。

## 快速启动（Docker Compose）

```bash
cd /workspace
docker compose up -d --build
# 等待 web 健康检查通过（约 20~40s，首次需构建镜像/拉取 redis:7）
docker compose ps
```

- 备份台页面：<http://localhost:8000>
- 线上 Redis（Compose 服务，仅供巡检）：`localhost:6379`
- 用当前恢复点启动的**独立恢复 Redis**：`localhost:6390`（页面点“启动独立 Redis 恢复”后）
  - 宿主直连：`redis-cli -h 127.0.0.1 -p 6390`
  - 或在 Compose 网络内：`docker compose exec redis redis-cli -h rab-web -p 6390 ping`

停止：`docker compose down`（保留 `./backups`、`./data` 与命名卷 `rab-redis-data`）；
彻底重置：`docker compose down -v && rm -rf backups/20* backups/current data/ledger.sqlite3`。

> 镜像说明：`web/Dockerfile` 基于官方 `redis:7` 镜像安装 Python/Flask/redis-py/gunicorn
> （Debian bookworm 包：Flask 2.2、redis-py 4.3）。因此 Web 容器内用于启动
> 校验/恢复实例的 `redis-server` 与线上 `redis` 服务是同一版本，MP-AOF 清单与
> RDB 基础文件格式完全兼容。

## 页面操作流程

1. **① 追加样例记录**：输入内容（可留空）→“追加记录”。序号由 Redis 内 Lua 脚本
   原子完成 `INCR sample:seq` + `SET sample:rec:<n>`，回执显示序号、内容、时间与
   服务端等候毫秒；下方表格保留最近回执。
2. **② 触发后台重写**：“触发 BGREWRITEAOF”，状态卡实时显示重写进行中/耗时/上次结果。
   `redis/redis.conf` 已关闭自动重写（`auto-aof-rewrite-percentage 0`），重写只由人工/封存流程触发。
3. **③ 封存恢复点**：“封存并校验”（或“一键演练：重写期间封存”）。事件流实时展示：
   取样截点 → 复制 AOF 清单+数据文件（碰撞自动重试，黄色 warn）→ 独立 Redis 加载原始捕获 →
   截点对齐（剔除 N 之后的并发写入）→ 隔离实例 `BGREWRITEAOF` 固化 → 归档成品 →
   全新独立 Redis 校验恰好 `1..N` 且比对回执 → 原子切换 `current`。
4. **④ 重启前落盘核对（WAITAOF）**：在回执表每行点“核对落盘”，或在新卡片下拉框
   选一条回执；填写最长等待秒数（1–120，默认 10）后点“核对落盘”。页面依次展示
   回执读取 → 线上记录序号/载荷比对 → 刷盘屏障 → `WAITAOF` 等待四个阶段与结论：
   - **已落盘**（绿）：线上 `sample:rec:<n>` 与回执原载荷逐字节一致，且 WAITAOF
     返回本机确认 `[1,0]`（fsync 偏移覆盖屏障，也就覆盖该回执记录）；
   - **不符**（红）：记录**缺失**或**同号异值**（同序号载荷不同），并展开两边载荷；
   - **未确认**（黄）：等待**超时**、Redis **断线**或确认途中**重启**（run_id 变化），
     本次不下结论，再次点击即从头重新核对。
   可开多个浏览器标签页同时核对不同回执，各按各的时限结束；等待期间 ① 的追加
   与其它轮询照常。卡片下方“最近核对”表保留最近 10 条结论，回执表每行显示该序号
   最近一次核对徽标。
5. **⑤ 独立恢复**：选择恢复点 →“启动独立 Redis 恢复”，表格直接展示恢复出的记录；
   也可在“恢复点清单”每行点“校验”（一次性独立实例完整校验）或“恢复”。
6. **故障注入演练**（页面底部卡片，`ENABLE_FAULT_INJECT=1` 时可用）：
   - “演练：碰撞后重试成功”：注入 2 次捕获失败（共 3 次尝试），封存最终成功并更新 current；
   - “演练：重试耗尽·保留旧点”：注入 10 次失败，3 次尝试全部失败，current 仍指向上一恢复点。

封存进行中右上角状态卡显示任务阶段，左侧写入表单始终可用；自测中并发写入的
服务端等候时间均在 2ms 以内（本机），未被封存阻塞。

## 备份目录结构

```
./backups/
├── current -> 20261206-125603-52a59b/      # 相对符号链接，os.replace 原子切换
├── current-pointer.json                     # current 的 JSON 兜底指针
├── <seal_id>/                              # 每次封存一个目录（时间戳+随机后缀）
│   ├── backup.json                          # 备份清单：截点、文件 sha256、校验报告、完整事件流
│   ├── aof/                                 # ★ 可独立恢复的 AOF 成品（隔离重写后）
│   │   ├── appendonly.aof.manifest         #   配套 AOF 清单
│   │   ├── appendonly.aof.<n>.base.rdb      #   基础数据文件（RDB 前导）
│   │   └── appendonly.aof.<n>.incr.aof      #   增量 AOF 数据文件
│   ├── capture/                             # 直接复制的线上 AOF 原始集（取证/碰撞分析）
│   │   ├── appendonly.aof.manifest ...
│   └── logs/                               # seal.log 事件、各独立实例 redis 日志
├── work/                                    # 一次性校验/暂存目录（结束自动清理）
└── runtime/recovery/                        # 受管恢复实例的工作目录与日志
./data/
└── ledger.sqlite3                           # Flask 写入回执台账（序号→最终载荷/等候时间）
```

为什么封存流程里有“隔离实例截点对齐 + 再重写”一步：封存期间线上仍在写入，
直接复制的 AOF 可能包含截点 N 之后的记录。封存先把原始捕获在**一次性独立 Redis**
中加载校验，再在该隔离实例内删除 `N` 之后的 `sample:rec:*`、把 `sample:seq` 回退到 N，
然后由该实例自己 `BGREWRITEAOF` 产出“恰好止于截点”的规范 MP-AOF 成品；
最后用成品再启动一个**全新**独立 Redis 做二次校验（序号集合严格等于 `1..N`、
每条载荷与 SQLite 回执逐字节一致、计数器=N）。只有全部通过才提升 current。
原始捕获同时保留在 `capture/` 供审计。

## HTTP API（页面使用的同一套接口）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 备份台页面 |
| GET | `/api/health` | 后端健康 |
| GET | `/api/status` | 线上 Redis/AOF/重写状态、当前恢复点、活动封存、恢复实例、故障注入状态；`redis.waitaof_supported` 标识版本是否支持 WAITAOF（≥7.2） |
| POST | `/api/records` | 追加样例记录 `{"message": "..."}` → 回执（seq/wait_ms/payload_sha256） |
| GET | `/api/receipts?limit=50` | 写入回执台账；每条附带 `latest_check`（该序号最近一次落盘核对结论） |
| GET | `/api/records` | 线上 Redis 当前全部样例记录 |
| POST | `/api/aof-confirm` | **重启前落盘核对** `{"seq": n, "max_wait_seconds": 10}`（或 `max_wait_ms`，50–120000ms）→ `{check}`：`verdict=confirmed/mismatch/unconfirmed`、`reason`（ok/missing/payload_mismatch/timeout/disconnected/restarted/unreachable/unsupported…）、阶段链 `stages`、`waitaof{reply,local,replicas,waited_ms}`、run_id 前后值；三类核对结论均 HTTP 200，参数错误 400、回执不存在 404 |
| GET | `/api/aof-confirm/checks?limit=20` | 最近落盘核对记录（SQLite `aof_checks` 审计表，含阶段 JSON） |
| POST | `/api/rewrite` | 触发线上 `BGREWRITEAOF`（已在跑则返回 already_running） |
| POST | `/api/drill/concurrent` | 同时触发重写+封存（重写期间封存演练） |
| POST | `/api/seals` | 启动封存任务（已有任务运行返回 409） |
| GET | `/api/seals` / `/api/seals/<id>` | 任务列表 / 任务事件流 |
| GET | `/api/backups` / `/api/backups/<id>` | 恢复点列表 / 详情（含 backup.json） |
| POST | `/api/backups/<id>/verify` | 用该点 `aof/` 启动一次性独立 Redis 完整校验 |
| POST | `/api/recovery/start` | `{"backup_id": "..."}` 启动受管恢复实例（默认 current，端口 6390） |
| POST | `/api/recovery/stop` | 停止恢复实例 |
| GET | `/api/recovery/status` / `/api/recovery/records` | 恢复实例状态 / 读回记录 |
| GET/POST | `/api/admin/fault` | 故障注入控制（`{"capture_fail_times": n}` / `{"reset": true}`），`ENABLE_FAULT_INJECT=0` 关闭 |

## 端到端自测

`scripts/selftest.py` 只用 Python 标准库，驱动上述 API 完成 35 项断言：
追加序号/回执、重写+封存并发、封存期间写入、截点精确性、AOF 清单与数据文件构成、
独立校验、受管恢复读回、碰撞重试成功、重试耗尽保留旧点、旧点仍可恢复。

```bash
# 对已启动的 Compose 栈（或本地原生栈）运行：
BASE_URL=http://localhost:8000 python3 scripts/selftest.py
```

本仓库 `docs/evidence/` 保留了本次开发环境的真实自测日志与产物核对记录
（见 `REPORT.md`）。

### 重启前落盘核对的自测与故障演练

```bash
# 1) 正常路径 + 不符分支 + 两页并发（标准库，含极简 RESP 篡改/恢复）：
#    对已启动的 Compose 栈（宿主 6379）或原生栈（按实际端口改 LIVE_REDIS_PORT）：
BASE_URL=http://localhost:8000 \
LIVE_REDIS_HOST=127.0.0.1 LIVE_REDIS_PORT=6379 \
  python3 scripts/aof_confirm_selftest.py
# 原生 7.4 栈示例（Web 在 8000、Redis 在 6380）：
BASE_URL=http://127.0.0.1:8000 LIVE_REDIS_PORT=6380 \
  python3 scripts/aof_confirm_selftest.py

# 2) 异常路径演练（超时 / 并发不同时限 / 断线 / 确认途中重启 / 重查）：
#    脚本会自拉一个 appendfsync=no 的 Redis（默认 6381）并在途中 kill/重启它；
#    需先按脚本头部注释启动一个指向 6381 的 Web（如 8001）：
FAULT_BASE_URL=http://127.0.0.1:8001 \
FAULT_REDIS_BIN=redis-server \
  python3 scripts/aof_confirm_fault_drill.py
```

`aof_confirm_selftest.py` 共 27 项断言（页面 DOM/JS/CSS、能力位、正常确认、
阶段链、历史与回执徽标、双页并发与期间追加、缺失/同号异值两分支及恢复重查、
400/404）；`aof_confirm_fault_drill.py` 共 11 项断言。真实浏览器自动化在
本轮沙箱不可用（无 Chromium），页面接线另用 jsdom 加载真实 `index.html` +
`app.js` 驱动完整点击流验证（证据见 `docs/evidence/aof-confirm-page-jsdom-smoke.log`）。

### WAITAOF 为什么还要写“屏障标记”

`WAITAOF numlocal numreplicas timeout`（Redis ≥ 7.2）按**当前连接的写偏移
`c->woff`** 等待本机 AOF fsync 偏移 `server.fsynced_reploff` 追平；新连接
（只做过 GET/INFO）的 `woff=0`，直接调用会立即返回 `[1,0]`，并不能证明
早先那条回执记录已刷盘。因此 `aof_confirm.py` 在**同一条 pipeline 连接**上
先 `SET sample:aof-confirm:<seq>:<id>`（带 24h TTL 的屏障，晚于目标记录
写入），再发 `WAITAOF 1 0 <剩余ms>`：返回首元素为 1 即 fsync 点已覆盖屏障
偏移，而 AOF 偏移全局单调，屏障之前的 `SET sample:rec:<n>`（回执记录）必然
也已 fsync。超时回复为 `[0,0]`；连接异常后用新连接短探测 run_id/uptime，
区分断线（不可达或 run_id 不变）与重启（run_id 变化）。

## 本地原生 Redis 自测（无 Docker 时）

开发沙箱没有 Docker 守护进程，因此实测使用解压运行的 Redis 7（MP-AOF 格式与
`redis:7` 一致）+ 本机虚拟env 中的 Flask 运行同一套代码：

> **落盘核对功能要求 Redis ≥ 7.2（WAITAOF 自 7.2 引入）**。本轮新增功能的
> 实测二进制为从源码构建的 **Redis 7.4.12**（`make CC=gcc`；注意本沙箱
> `/usr/local/bin/cc` 是包装脚本，构建时需 `make CC=gcc`）。基线封存功能
> 用 Debian bookworm 的 redis-server 7.0.15 亦可；但 7.0 上 `/api/status`
> 的 `waitaof_supported=false`，落盘核对会返回“未确认/unsupported”，
> Compose 已固定 `redis:7.4` 避免该情况。

```bash
# 1) 启动原生 Redis 7（示例端口 6380，数据目录 ./data/local-live）
redis-server --port 6380 --bind 127.0.0.1 --dir "$PWD/data/local-live" \
  --appendonly yes --appenddirname appendonlydir --save "" \
  --auto-aof-rewrite-percentage 0 --protected-mode no
# 2) 启动 Web（指向原生 Redis 与本地 redis-server 二进制）
REDIS_HOST=127.0.0.1 REDIS_PORT=6380 \
LIVE_AOF_DIR="$PWD/data/local-live/appendonlydir" \
BACKUP_DIR="$PWD/backups" DATA_DIR="$PWD/data" \
REDIS_SERVER_BIN=/path/to/redis-server \
REDIS_LD_LIBRARY_PATH=/path/to/lib  \
SEAL_CAPTURE_DELAY_MS=1500 \
gunicorn -w 1 -k gthread --threads 8 -b 127.0.0.1:8000 --chdir web server:app
# 3) 自测
BASE_URL=http://127.0.0.1:8000 python3 scripts/selftest.py
```

`SEAL_CAPTURE_DELAY_MS=1500` 是自测时序辅助开关：让捕获复制前等待 1.5s，
保证“取样后发起的并发写入”稳定进入被复制的 AOF，从而确定性覆盖截点对齐剔除分支；
生产/Compose 默认 `0`。

## 代码结构

```
web/
├── Dockerfile              # FROM redis:7 + Debian python3-flask/python3-redis/gunicorn
├── requirements.txt        # 本地 venv 开发依赖（Flask 3 / redis-py 5；代码兼容 2.2/4.3）
├── server.py               # gunicorn 入口 server:app
├── backupconsole/
│   ├── config.py           # 环境变量配置
│   ├── app.py              # Flask 工厂 + 兜底错误处理
│   ├── routes.py           # 全部 HTTP API
│   ├── services.py         # 进程级单例（台账/封存管理器）
│   ├── ledger.py           # SQLite 回执台账 + aof_checks 核对审计表
│   ├── redis_ops.py        # 原子追加 Lua、状态/重写、记录读取、Redis 版本/WAITAOF 能力
│   ├── aof_confirm.py     # 重启前落盘核对：序号+载荷比对、屏障标记、WAITAOF、三态分类
│   ├── aof.py              # MP-AOF 清单解析/复制/校验/sha256
│   ├── redis_instance.py   # 子进程方式启动独立 redis-server
│   ├── seal.py             # 封存编排、重试、校验、原子提升、恢复点列举
│   ├── recovery.py         # 受管恢复实例
│   └── faults.py           # 故障注入控制器
├── templates/index.html    # 中文控制台单页
└── static/style.css, app.js
redis/redis.conf            # Redis 7 MP-AOF 配置（关自动重写/关 RDB）
docker-compose.yml          # redis:7.4 + web 两服务、共享数据卷只读挂载 AOF
scripts/selftest.py         # 35 项端到端断言（封存/恢复/故障演练回归）
scripts/aof_confirm_selftest.py   # 27 项落盘核对断言（正常/不符/并发）
scripts/aof_confirm_fault_drill.py # 11 项异常演练（超时/断线/重启，自管 Redis）
docs/evidence/              # 本轮真实自测日志与产物证据
REPORT.md                   # 已实现功能 / 实测结果 / 待补项
```
