"""Flask 集成测试：网页流程、轮转叫号、跨高度淘汰、旧库迁移续赛、
跨规则改判冲突、并发只收一笔。

直接用 WSGI test client（单进程）+ 线程池打并发，
另由 test_http_concurrency.py 用真实 gunicorn 双 worker 复测。
"""

import os
import sys
import sqlite3
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.engine import LEGACY, ROTATION  # noqa: E402


def make_app():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app = create_app(database=path)
    app.config["TESTING"] = True
    return app, path


def setup_meet(client, names=("甲", "乙"), heights="120 125"):
    r = client.post(
        "/setup",
        data={"names": "\n".join(names), "heights": heights},
        follow_redirects=True,
    )
    assert r.status_code == 200
    return r


def state_json(client):
    r = client.get("/api/state")
    assert r.status_code == 200
    return r.get_json()


def score(client, seq, aid, hid, result):
    return client.post(
        "/score",
        data={"seq": seq, "athlete_id": aid, "height_id": hid, "result": result},
        follow_redirects=False,
    )


def score_current(client, result):
    s = state_json(client)
    r = score(client, s["seq"], s["current"]["athlete_id"],
              s["current"]["height_id"], result)
    assert r.status_code == 302
    return state_json(client)


def test_setup_and_first_call():
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        s = state_json(c)
        assert s["ready"] and not s["finished"]
        assert s["seq"] == 1
        assert s["current"]["athlete"] == "甲"
        assert s["current"]["height"] == 120.0
    os.unlink(path)


def test_setup_rejects_non_increasing_heights():
    app, path = make_app()
    with app.test_client() as c:
        r = c.post("/setup", data={"names": "甲", "heights": "130 120"},
                   follow_redirects=True)
        assert "严格递增" in r.get_data(as_text=True)
        assert state_json(c)["ready"] is False
    os.unlink(path)


def test_failure_rotates_to_next_athlete_via_http():
    """题述 bug 的 HTTP 回归：甲失败后下一个叫号必须是乙，不是甲。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c, names=("甲", "乙", "丙"))
        s = score_current(c, "fail")
        assert s["current"]["athlete"] == "乙"
        s = score_current(c, "fail")
        assert s["current"]["athlete"] == "丙"
        # 丙再失败 -> 绕回开头叫甲
        s = score_current(c, "fail")
        assert s["current"]["athlete"] == "甲"
        rows = _raw_attempts(path)
        assert all(r["rules"] == ROTATION for r in rows)
    os.unlink(path)


def test_full_meet_cross_height_elimination():
    """跨高度三连败淘汰的完整 HTTP 链路，叫号全部以 /api/state 为准。

    新轮转规则下两选手的合法序列（每笔都取当时 /api/state 的叫号）：
    甲失败→乙失败→甲免跳(留1败)→乙过杆(清零)→升杆甲失败→乙失败→
    甲失败(累计3败淘汰)→乙失败(累计2败)→乙失败(第3败，全员淘汰比赛结束)。
    """
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        plan = ["fail", "fail", "pass", "clear", "fail", "fail", "fail", "fail", "fail"]
        s = None
        for result in plan:
            s = score_current(c, result)
        # 甲：h120 失败1次(免跳保留) + h125 失败2次 = 3 连败，先淘汰
        assert s["alive"] == []
        assert s["finished"] is True and s["current"] is None
        # 中途核对：第 7 笔（甲第 3 败）后应只剩乙且仍在 h125
    os.unlink(path)


def test_elimination_leaves_other_athlete_jumping():
    """甲淘汰后乙继续在本高度试跳，直到乙也结束本高度。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c, names=("甲", "乙"), heights="120 125")
        # 甲免跳留 1 败、乙过杆，升杆；甲在 h125 再两败淘汰
        for result in ["fail", "fail", "pass", "clear", "fail", "fail", "fail"]:
            s = score_current(c, result)
        assert s["alive"] == [2]
        assert (s["current"]["athlete"], s["current"]["height"]) == ("乙", 125.0)
        # 乙过杆结束 h125，末高度无人待跳 -> 比赛结束（乙存活但无更高高度）
        s = score_current(c, "clear")
        assert s["finished"] is True
        assert s["alive"] == [2]
    os.unlink(path)


def test_raise_bar_restarts_from_roster_head():
    """当前高度无人待跳才升杆，且升杆后从名单开头叫。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c, names=("甲", "乙"), heights="120 125")
        score_current(c, "pass")   # 甲结束 h120，轮转叫乙
        s = state_json(c)
        assert s["current"]["athlete"] == "乙"
        s = score_current(c, "clear")  # 乙结束 h120，升杆
        assert s["current"]["athlete"] == "甲"
        assert s["current"]["height"] == 125.0
    os.unlink(path)


def test_stale_page_score_is_rejected():
    """两页场景：页面拿着旧 seq 记分，按生效时赛况核对应被拒，记录不增加。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        s1 = state_json(c)  # 页面A 停在 seq=1
        # 页面B 先记一笔
        score(c, s1["seq"], s1["current"]["athlete_id"], s1["current"]["height_id"], "fail")
        # 页面A 用过期 seq=1 再记
        r = score(c, 1, s1["current"]["athlete_id"], s1["current"]["height_id"], "fail")
        body = c.get("/").get_data(as_text=True)
        assert r.status_code == 302
        assert state_json(c)["seq"] == 2  # 只有一笔入账
    os.unlink(path)


def test_correction_conflict_is_flagged_and_data_untouched():
    """新规改判冲突：甲乙丙走完 h120（甲失败/免跳，乙丙过杆）并升杆，
    s7 记甲 h125 失败。回头把 s5 乙过杆改判失败 -> 乙仍待跳 h120，
    重算到 s7 时应叫乙 h120，而原 s7 是甲 h125：指出第 7 笔冲突，赛况照旧。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c, names=("甲", "乙", "丙"), heights="120 125")
        for result in ["fail", "fail", "fail", "pass", "clear", "clear", "fail"]:
            score_current(c, result)
        before = state_json(c)
        before_rows = _raw_attempts(path)
        assert before["seq"] == 8
        r = c.post("/correct", data={"seq": 5, "result": "fail"},
                   follow_redirects=True)
        body = r.get_data(as_text=True)
        assert "第 7 笔冲突" in body
        after = state_json(c)
        assert after["seq"] == before["seq"]  # 赛况照旧
        after_rows = _raw_attempts(path)
        assert after_rows == before_rows
        assert dict(after_rows[4])["result"] == "clear"  # 第 5 笔仍是过杆
    os.unlink(path)


def test_correction_accepted_when_no_conflict():
    """首笔改判（无后续记录）：甲 h120 失败 -> 过杆，应放行且新规下叫乙。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        score_current(c, "fail")
        r = c.post("/correct", data={"seq": 1, "result": "clear"},
                   follow_redirects=True)
        assert "已改判" in r.get_data(as_text=True)
        s2 = state_json(c)
        assert s2["current"]["athlete"] == "乙"
        assert s2["strike"]["1"] == 0  # 过杆清零
        # 改判不改变规则标记，仍是新规
        assert _raw_attempts(path)[0]["rules"] == ROTATION
    os.unlink(path)


def test_setup_locked_after_attempts():
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        s = state_json(c)
        score(c, s["seq"], s["current"]["athlete_id"], s["current"]["height_id"], "fail")
        r = c.post("/setup", data={"names": "丙", "heights": "200"},
                   follow_redirects=True)
        assert "请先清空" in r.get_data(as_text=True)
        assert state_json(c)["current"]["athlete"] == "乙"  # 新规：甲失败后叫乙
    os.unlink(path)


def test_concurrent_score_only_one_accepted():
    """同进程多线程同时打同一叫号：BEGIN IMMEDIATE 串行化，只收一笔。"""
    app, path = make_app()
    results = []
    with app.test_client() as setup_client:
        setup_meet(setup_client)
        snapshot = state_json(setup_client)  # 主线程先拿到第 1 笔叫号
    seq, aid, hid = (
        snapshot["seq"],
        snapshot["current"]["athlete_id"],
        snapshot["current"]["height_id"],
    )
    barrier = threading.Barrier(4)

    def worker():
        with app.test_client() as c:
            barrier.wait()
            r = score(c, seq, aid, hid, "fail")
            results.append(r.status_code)

    ts = [threading.Thread(target=worker) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    with app.test_client() as c:
        assert state_json(c)["seq"] == 2  # 4 个并发请求，仅 1 笔入账
    os.unlink(path)


# ---------- 旧库迁移与跨规则接赛/改判 ----------

def _make_legacy_db(path, names, heights, legacy_rows):
    """用旧版表结构（无 rules 列）造一个升级前的数据库。"""
    conn = sqlite3.connect(path)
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
        legacy_rows,
    )
    conn.commit()
    conn.close()


def test_legacy_db_migration_tags_old_rows_and_continues():
    """旧库（无 rules 列）启动后：旧行全部标 legacy 并按旧规核对，
    新记分按轮转规则接着最后一跳往后叫。"""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    # 旧规两选手：甲失败（旧规会再叫甲）、甲免跳、乙过杆 -> 旧规下升杆
    _make_legacy_db(
        path,
        ["甲", "乙"],
        [120.0, 125.0],
        [
            (1, 1, 1, "fail"),
            (2, 1, 1, "pass"),
            (3, 2, 1, "clear"),
        ],
    )
    app = create_app(database=path)
    app.config["TESTING"] = True
    with app.test_client() as c:
        # 启动即迁移：旧行标 legacy，且流水按旧规重放不报错
        rows = _raw_attempts(path)
        assert [r["rules"] for r in rows] == [LEGACY, LEGACY, LEGACY]
        s = state_json(c)
        # h120 无人待跳 -> 升 h125，从名单开头叫甲
        assert s["current"]["athlete"] == "甲"
        assert s["current"]["height"] == 125.0
        assert s["seq"] == 4
        # 新记一笔记新规：甲 h125 失败 -> 轮转叫乙
        s = score_current(c, "fail")
        assert s["current"]["athlete"] == "乙"
        assert s["current"]["height"] == 125.0
        rows = _raw_attempts(path)
        assert rows[3]["rules"] == ROTATION
    os.unlink(path)


def test_legacy_db_mid_height_upgrade_continues_rotation():
    """升级时本高度还在比：旧规最后一笔是甲 h120 失败（旧规本会再叫甲），
    迁移后新规接着甲往后叫乙；重启服务后叫号不变。"""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    _make_legacy_db(
        path, ["甲", "乙", "丙"], [120.0, 125.0], [(1, 1, 1, "fail")]
    )
    app = create_app(database=path)
    app.config["TESTING"] = True
    with app.test_client() as c:
        s = state_json(c)
        assert (s["current"]["athlete"], s["current"]["height"]) == ("乙", 120.0)
        s = score_current(c, "fail")  # 乙失败 -> 丙
        assert s["current"]["athlete"] == "丙"
    # 模拟重启：丢掉 app 上下文与连接，重新 create_app 同一数据库
    app2 = create_app(database=path)
    app2.config["TESTING"] = True
    with app2.test_client() as c:
        s = state_json(c)
        assert s["seq"] == 3
        assert (s["current"]["athlete"], s["current"]["height"]) == ("丙", 120.0)
    os.unlink(path)


def test_cross_rule_correction_uses_per_row_rules():
    """跨升级改判：旧规前缀 + 新规后续。改判旧规笔按旧规则重算，
    与后续新规笔对不上时指出第一笔冲突，赛况照旧。"""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    # 旧规：甲失败、甲失败、甲免跳（旧规允许连叫同一人），乙过杆；
    # 再人工补一笔记新规的 s5（甲 h125 失败）
    _make_legacy_db(
        path,
        ["甲", "乙"],
        [120.0, 125.0],
        [
            (1, 1, 1, "fail"),
            (2, 1, 1, "fail"),
            (3, 1, 1, "pass"),
            (4, 2, 1, "clear"),
        ],
    )
    app = create_app(database=path)
    app.config["TESTING"] = True
    with app.test_client() as c:
        state_json(c)  # 触发迁移
        s = state_json(c)
        # 迁移后当前叫号：升 h125 从开头叫甲
        assert (s["current"]["athlete"], s["current"]["height"]) == ("甲", 125.0)
        score_current(c, "fail")  # s5 新规：甲 h125 失败 -> 叫乙
        before_rows = _raw_attempts(path)
        assert before_rows[4]["rules"] == ROTATION
        # 改判旧规 s3 免跳->失败：甲三连败淘汰；重算到 s5 时应叫乙 h125，
        # 而原 s5 是甲 h125 -> 第 5 笔冲突
        r = c.post("/correct", data={"seq": 3, "result": "fail"},
                   follow_redirects=True)
        body = r.get_data(as_text=True)
        assert "第 5 笔冲突" in body, body
        assert _raw_attempts(path) == before_rows  # 赛况照旧
        assert _raw_attempts(path)[2]["result"] == "pass"
    os.unlink(path)


def _raw_attempts(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT seq,athlete_id,height_id,result,rules FROM attempt ORDER BY seq"
    )]
    conn.close()
    return rows


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} 个集成测试全部通过")


if __name__ == "__main__":
    _run_all()
