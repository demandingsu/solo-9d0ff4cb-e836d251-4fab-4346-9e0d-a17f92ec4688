# 校运会跳高叫号台（Flask + SQLite）

跳高项目现场叫号与记分网页：录入选手名单和递增的横杆高度后，系统按规则自动叫号，
裁判在网页上记录**过杆 / 失败 / 免跳**，支持改判旧记录并自动核对叫号一致性。

## 一、运行方式

### Docker Compose（交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 镜像内用 gunicorn 起 **2 个 worker**，SQLite 数据库文件挂在 `./data/meet.db`。
- 停止：`docker compose down`；清空重开可在网页点“清空重开”，或删除 `./data/meet.db`。

### 本地直接运行（本仓库实测方式，环境无 Docker 时）

```bash
python3 -m venv --without-pip .venv          # 系统无 ensurepip 时
python3 get-pip.py --prefix .venv            # 引导 pip（如有 pip 可跳过）
.venv/bin/pip install -r requirements.txt
DATABASE=/tmp/meet.db .venv/bin/gunicorn -b 127.0.0.1:8000 -w 2 'app:create_app()'
# 或开发模式：.venv/bin/flask --app app run
```

## 二、业务规则与实现

### 叫号规则（`app/engine.py`，纯函数可独立测试）

系统存在两套叫号规则，`attempt` 表每一笔都带 `rules` 标记（`legacy` / `rotation`），
记录该笔录入时适用的规则：

1. **轮转新规则（rotation，修复后所有新记分适用）**
   - 同一高度从上一笔试跳的选手**往后**叫，跳过已结束本高度试跳或已淘汰的选手，
     叫到名单末尾再回到开头；
   - 升杆（换到下一高度）时游标归零，从名单开头叫；
   - 修复前的缺陷是“一人失败后若后面的人都已结束本高度，会立刻再叫刚失败的人”，
     根因是旧实现每个高度都从名单开头重新扫描、没有轮转游标。
2. **旧规则（legacy，仅用于核对升级前的历史流水）**
   - 同一高度永远从名单开头扫描，叫第一个仍待跳的人（即带上述缺陷的旧行为）；
   - 升级前录入的流水原样保留并按旧规则重放核对，不重写、不纠偏。
3. 两套规则共有的试跳处理：
   - **过杆 clear**：结束该选手在本高度的试跳，**连续失败清零**；
   - **免跳 pass**：结束该选手在本高度的试跳，**连续失败保留**；
   - **失败 fail**：不结束本高度试跳（该选手仍待跳），连续失败 +1。
4. 连续失败累计到 3 立即淘汰，之后不再被叫号（跨高度累计，免跳不清零）。
5. 当前高度已无人待跳，才升到下一高度；全员淘汰则比赛结束。
6. 叫号顺序不单独存表，而是由全部历史试跳记录**重放（replay）**得出：
   历史各笔按其 `rules` 标记选择对应规则核对，**下一笔叫号恒按轮转新规则推算**
   （旧库升级后的第一笔新记分也走轮转）。刷新页面或重启服务后重放同一批记录，
   得到的当前叫号完全一致。

### 旧库迁移（`app/db.py`）

- 新版 `attempt` 表增加 `rules TEXT NOT NULL CHECK (...)` 列；
- 启动时若检测到旧表无此列，自动 `ALTER TABLE ADD COLUMN` 并把全部旧行
  `UPDATE` 为 `legacy`，之后新插入的笔为 `rotation`；
- 迁移在应用启动初始化时执行，SQLite 写锁串行化，多 worker 同时启动也安全
  （第二个 worker 检测到列已存在即跳过）。

### 页面（`app/__init__.py` + `app/templates/`）

| 路由 | 作用 |
|---|---|
| `GET /` | 叫号台：大字显示当前姓名与横杆高度、三个记分按钮、赛况表、试跳流水、改判下拉、清空重开 |
| `GET/POST /setup` | 录入名单（每行一人）与高度（空格/逗号分隔，校验严格递增）；已有试跳记录后锁定 |
| `POST /score` | 记分，带本页叫号的 `seq/athlete_id/height_id` 隐藏域 |
| `POST /correct` | 改判旧记录，重放核对后续叫号 |
| `POST /reset` | 清空全部数据（序号一并重置） |
| `GET /api/state` | 当前赛况 JSON，主页每 2.5 秒轮询，发现别的页面已推进叫号就禁用按钮并提示刷新 |

### 并发与改判一致性（核心需求）

- **每次叫号只收一笔**：所有写事务以 `BEGIN IMMEDIATE` 开始（`app/db.py`），
  SQLite 写锁在全库范围串行化；第二个请求等锁释放后，按**提交生效时的赛况**重放，
  发现自己携带的 `seq` 已过期或叫号人/高度不符即回滚并闪红提示，不写入。
- **改判冲突检测**：把旧记录替换为新结果（**保留该笔原来的 `rules` 标记**）作为前缀重放，
  再逐条核对其后的每一笔现存记录——旧规笔按旧规则重算、新规笔按轮转规则重算；
  第一条人或高度对不上的笔号即冲突点，页面提示
  「第 N 笔冲突：改判后应叫「X / 高度」，而原记录是「Y / 高度」；赛况照旧」，事务回滚。
  全部后续笔都对得上才接受改判。

## 三、自测结果

本环境无 Docker 守护进程（无 `docker` 二进制与 `/var/run/docker.sock`），
故用与镜像内同版本的 Python 3.11 + gunicorn 23.0 双 worker 在本地实测
（Dockerfile/compose 的运行命令与本地完全一致，应用代码相同）。

### 1. 引擎单元测试 `tests/test_engine.py` —— 19/19 通过

覆盖：首叫、**失败后轮转到下一位（题述 bug 回归）**、名单末尾绕回开头、
跳过已结束本高度/已淘汰选手、**升杆从名单开头叫**、过杆清零/免跳保留、
跨高度三连败淘汰、全员淘汰比赛结束、非法人/高度历史被拒、新规拒绝旧规形态连叫、
**旧规流水原样按旧规则重放**、**旧库升级后同高度接着最后一跳轮转 / 升杆从开头叫**、
跨规则改判各按各的规则重算与首条冲突定位。

### 2. Flask 集成测试 `tests/test_integration.py` —— 14/14 通过

WSGI 级完整链路：录入校验、HTTP 下失败轮转与绕回、升杆复位、跨高度淘汰全程、
过期页面记分被拒、新规改判冲突且数据库照旧、无冲突改判生效、开赛后录入锁定、
4 线程同叫号并发只入 1 笔，以及三个旧库专项：
**无 `rules` 列旧库启动自动迁移并标记 legacy**、**同高度升级后按轮转续赛（含重启进程）**、
**跨升级改判按笔规则重算并定位第一笔冲突**。

### 3. 真实 HTTP 并发/迁移测试 `tests/test_http_concurrency.py`（gunicorn 2 worker）—— 通过

- **8 个线程同时对同一叫号记分**：数据库仅新增 1 行，`seq` 只推进 1 次，
  且甲失败后下一个叫号是乙（不再连叫甲）；
- 持过期 `seq` 的记分被拒，笔数不变；
- 三选手轮转序列实测为 甲→乙→丙→（绕回）甲→乙→丙，全员结束 h120 后
  升 h125 从名单开头叫甲，新笔全部标记 `rotation`；
- 新规改判冲突实测提示：
  `改判被拒：第 7 笔冲突：改判后应叫「乙 / 120.0」，而原记录是「甲 / 125.0」；赛况照旧`，
  回滚后逐行比对数据库与改判前完全一致；
- 写入无 `rules` 列的旧库并重启服务：3 笔旧流水自动标记 `legacy` 并按旧规核对通过，
  续赛第一笔按轮转叫号、标记 `rotation`；
- 跨升级改判实测提示：
  `改判被拒：第 4 笔冲突：改判后应叫「乙 / 120.0」，而原记录是「甲 / 125.0」；赛况照旧`。

复现命令：

```bash
python3 -m venv --without-pip .venv
python3 get-pip.py --prefix .venv            # 无 pip 时引导
.venv/bin/pip install -r requirements.txt
.venv/bin/python -I tests/test_engine.py
.venv/bin/python -I tests/test_integration.py
DATABASE=/tmp/meet.db .venv/bin/gunicorn -b 127.0.0.1:8000 -w 2 'app:create_app()' &
DATABASE=/tmp/meet.db .venv/bin/python -I tests/test_http_concurrency.py
```

## 四、数据模型

```text
athlete(id, name, ord)                 -- ord 即名单轮转顺序
height(id, value, ord)                 -- ord 即升杆顺序，value 严格递增
attempt(seq PK 自增, athlete_id FK, height_id FK,
        result CHECK in clear/fail/pass,
        rules  CHECK in legacy/rotation)   -- 该笔录入时适用的规则版本
```

## 五、余项与说明

1. 本环境未安装 Docker，`docker compose up --build` 未在本机实际执行；
   已在等价的 gunicorn 双 worker + SQLite WAL 部署下完成并发、迁移与改判实测，
   compose/Dockerfile 本次无需改动。
2. 轮询为 2.5 秒定时拉取（无 WebSocket）；多页同时操作时靠提交端事务校验兜底，
   不会记错账，仅页面提示可能有最多一个轮询周期的延迟。flash 提示依赖 session
   cookie，浏览器默认携带；脚本化复测需用 cookie opener 维持会话。
3. 免跳的语义按题设实现为“保留连续失败计数”；若裁判规则要求免跳清零，
   只需改 `app/engine.py::_apply` 中 `PASS` 分支一处。
4. 生产部署请通过环境变量 `SECRET_KEY` 替换默认值；当前无鉴权，假定运行在裁判内网。
5. 高度单位不做约束（厘米/米由录入者统一），只校验正数与严格递增。
6. 末个高度也无人待跳时比赛即结束；若此时仍有未淘汰选手，他们按已完成高度
   保留在赛况表中（系统不排名次，仅记录试跳过程）。
7. 旧库迁移为幂等的启动时自动迁移；若希望在不重启进程的情况下替换数据库文件，
   需先停服务再替换（SQLite 连接持有旧文件句柄），常规升级流程即“替换文件 + 重启”。
