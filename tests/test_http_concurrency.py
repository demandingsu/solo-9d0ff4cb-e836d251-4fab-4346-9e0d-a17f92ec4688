"""真实 HTTP 并发测试：对运行中的 gunicorn（2 worker）同时记分/改判。

用法：先启动服务，再执行本脚本并传入 base URL。
  BASE_URL=http://127.0.0.1:8000 python tests/test_http_concurrency.py
"""

import os
import sys
import sqlite3
import threading
import urllib.request
import urllib.parse
import json

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
DB = os.environ.get("DATABASE", "/tmp/meet_http.db")


def http(path, data=None):
    url = BASE + path
    if data is None:
        with urllib.request.urlopen(url, timeout=30) as r:
            return r.status, r.read().decode()
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def get_state():
    _, body = http("/api/state")
    return json.loads(body)


def post_form(path, data):
    # 不自动跟随重定向；302 即事务已受理
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(BASE + path, data=body, method="POST")
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPHandler())
    try:
        with opener.open(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def post_follow_flash(path, data):
    """带 cookie 提交并跟随重定向，返回主页 HTML（flash 依赖 session cookie，
    必须由同一个 opener 维持会话才能读到提示）。"""
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(),
        urllib.request.HTTPRedirectHandler(),
    )
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(BASE + path, data=body, method="POST")
    with opener.open(req, timeout=30) as r:
        return r.read().decode()


def score_current(result):
    st = get_state()
    code = post_form("/score", {
        "seq": st["seq"],
        "athlete_id": st["current"]["athlete_id"],
        "height_id": st["current"]["height_id"],
        "result": result,
    })
    assert code == 302, (result, code)
    return get_state()


def attempt_rows():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT seq,athlete_id,height_id,result,rules FROM attempt ORDER BY seq"
    )]
    conn.close()
    return rows


def make_legacy_database(names, heights, rows):
    """直接写一个旧版结构（无 rules 列）的数据库，模拟升级前现场。"""
    conn = sqlite3.connect(DB)
    conn.execute("DROP TABLE IF EXISTS attempt")
    conn.execute("DROP TABLE IF EXISTS athlete")
    conn.execute("DROP TABLE IF EXISTS height")
    conn.execute(
        "CREATE TABLE athlete (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "name TEXT NOT NULL, ord INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE height (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "value REAL NOT NULL, ord INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE attempt (seq INTEGER PRIMARY KEY AUTOINCREMENT, "
        "athlete_id INTEGER NOT NULL, height_id INTEGER NOT NULL, result TEXT NOT NULL)"
    )
    conn.executemany(
        "INSERT INTO athlete(id, name, ord) VALUES (?, ?, ?)",
        [(i + 1, n, i) for i, n in enumerate(names)],
    )
    conn.executemany(
        "INSERT INTO height(id, value, ord) VALUES (?, ?, ?)",
        [(i + 1, v, i) for i, v in enumerate(heights)],
    )
    conn.executemany(
        "INSERT INTO attempt(seq, athlete_id, height_id, result) "
        "VALUES (?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()


def main():
    # 1. 重置并录入
    post_form("/reset", {})
    post_form("/setup", {"names": "甲\n乙\n丙", "heights": "120 125 130"})
    s = get_state()
    assert s["ready"] and s["seq"] == 1 and s["current"]["athlete"] == "甲", s

    # 2. 8 个线程同时对同一叫号记“失败”
    payload = {
        "seq": s["seq"],
        "athlete_id": s["current"]["athlete_id"],
        "height_id": s["current"]["height_id"],
        "result": "fail",
    }
    codes = []
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        codes.append(post_form("/score", payload))

    ts = [threading.Thread(target=worker) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    s2 = get_state()
    print("并发记分返回码:", sorted(codes), "（被拒请求同样 302 回主页闪提示）")
    assert all(code == 302 for code in codes)
    assert s2["seq"] == 2, f"8 个并发应只入 1 笔，实际 seq={s2['seq']}"
    # 轮转修复：甲失败后下一个必须是乙，而不是再叫甲
    assert s2["current"]["athlete"] == "乙", s2["current"]
    print(f"[OK] 8 并发同一叫号：仅 1 笔入账，seq={s2['seq']}，"
          f"甲失败后轮转叫号={s2['current']}")

    # 3. 过期 seq 记分应被拒（模拟另一页面未刷新）
    post_form("/score", payload)
    s3 = get_state()
    assert s3["seq"] == 2, "过期叫号不得入账"
    print(f"[OK] 过期页面记分被拒，seq 仍为 {s3['seq']}")

    # 4. 轮转链路：按当前叫号依次记分，验证失败后不连叫同一人、升杆从开头叫
    post_form("/reset", {})
    post_form("/setup", {"names": "甲\n乙\n丙", "heights": "120 125"})
    seen = []
    for result in ["fail", "fail", "fail", "pass", "clear", "clear"]:
        st = get_state()
        seen.append((st["current"]["athlete"], st["current"]["height"]))
        score_current(result)
    after = get_state()
    # 前三笔叫号必须是 甲->乙->丙（修复前会是 甲->甲...）
    athletes = [a for a, _ in seen[:3]]
    assert athletes == ["甲", "乙", "丙"], seen
    # h120 全员结束后升 h125，从名单开头叫甲
    assert (after["current"]["athlete"], after["current"]["height"]) == ("甲", 125.0), after
    assert all(r["rules"] == "rotation" for r in attempt_rows())
    print(f"[OK] 轮转叫号序列={seen}，升杆后={after['current']}，新笔均标 rotation")

    # 5. 改判冲突（新规）：续记 s7 甲 h125 失败，再把 s5 乙过杆改失败 -> 第 7 笔冲突
    score_current("fail")
    before = get_state()
    before_rows = attempt_rows()
    text = post_follow_flash("/correct", {"seq": 5, "result": "fail"})
    conflict = [line.strip() for line in text.splitlines() if "第 7 笔冲突" in line]
    print("改判被拒后页面提示片段:", conflict[:1])
    after_state = get_state()
    after_rows = attempt_rows()
    assert conflict, "应显示第 7 笔冲突提示"
    assert after_state["seq"] == before["seq"], "冲突后笔数不得变化"
    assert after_rows == before_rows, "冲突后试跳记录必须照旧"
    assert dict(after_rows[4])["result"] == "clear", "第 5 笔必须仍是过杆"
    print(f"[OK] 新规改判冲突被拒并回滚，赛况照旧 seq={after_state['seq']}，第5笔仍为过杆")

    # 6. 旧库迁移：造一个无 rules 列的旧库（含旧规连叫同一人的流水）。
    #    真实升级是“替换数据库文件后重启服务”，因此写完旧库后重启 gunicorn，
    #    服务启动后的首个请求即完成迁移；旧行标 legacy 并按旧规核对。
    make_legacy_database(
        ["甲", "乙"],
        [120.0, 125.0],
        [
            (1, 1, 1, "fail"),   # 旧规：甲失败后本会再叫甲
            (2, 1, 1, "pass"),
            (3, 2, 1, "clear"),
        ],
    )
    _restart_server()
    migrated = get_state()  # 触发建表/迁移
    rows = attempt_rows()
    assert [r["rules"] for r in rows] == ["legacy", "legacy", "legacy"], rows
    # 旧规流水核对通过；h120 无人待跳 -> 升 h125 从开头叫甲
    assert (migrated["current"]["athlete"], migrated["current"]["height"]) == ("甲", 125.0), migrated
    print(f"[OK] 旧库迁移：3 笔旧流水标记 legacy 并按旧规核对通过，"
          f"续赛叫号={migrated['current']}")
    nxt = score_current("fail")  # 新规：甲 h125 失败 -> 轮转叫乙
    assert (nxt["current"]["athlete"], nxt["current"]["height"]) == ("乙", 125.0), nxt
    rows = attempt_rows()
    assert rows[3]["rules"] == "rotation"
    print(f"[OK] 迁移后续赛按轮转：甲失败后叫乙，第 4 笔标记 rotation")

    # 7. 跨升级改判：旧规 s3 免跳改失败 -> 甲三连败，与后续新规笔冲突时赛况照旧
    #    （此时库里 s1..s3 legacy、s4 rotation；改 s3 使甲淘汰，s4 原是甲 h125 -> 冲突）
    before_rows = attempt_rows()
    text = post_follow_flash("/correct", {"seq": 3, "result": "fail"})
    conflict_line = [
        line.strip() for line in text.splitlines() if "第 4 笔冲突" in line
    ][:1]
    print("跨升级改判提示:", conflict_line)
    assert conflict_line, "应显示第 4 笔冲突提示"
    assert attempt_rows() == before_rows, "冲突后旧流水与新规笔都必须照旧"
    print("[OK] 跨升级改判按各笔规则重算，首条冲突定位第 4 笔，赛况照旧")

    print("\n全部 HTTP 并发/迁移/冲突断言通过")


def _restart_server():
    """停止并重新拉起 gunicorn（测试辅助：模拟升级后的服务重启）。"""
    import signal
    import subprocess
    import time

    pid = int(open("/tmp/guni.pid").read().strip())
    os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    subprocess.check_call([
        sys.executable, "-m", "gunicorn",
        "--bind", "127.0.0.1:8000", "--workers", "2", "--timeout", "60",
        "app:create_app()", "--daemon", "--pid", "/tmp/guni.pid",
        "--access-logfile", "/tmp/guni-access.log",
        "--error-logfile", "/tmp/guni-error.log",
    ])
    for _ in range(50):
        try:
            get_state()
            return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("gunicorn 重启后健康检查失败")


if __name__ == "__main__":
    main()
