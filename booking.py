"""北京时间零点预约。Python 3.9+，仅依赖标准库。"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
import json
import logging
from logging.handlers import WatchedFileHandler
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from threading import Event
from datetime import datetime, timedelta, timezone

from notifications import notify
from cas_login import LoginProblem
from library_api import Library, Problem, RateLimited

BJ = timezone(timedelta(hours=8))
DAY = timedelta(days=1)


def now():
    return datetime.now(BJ)


def opening(at):
    midnight = at.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight if at < midnight + timedelta(seconds=60) else midnight + DAY


def load(path):
    c = json.loads(Path(path).read_text())
    accounts = c.get("accounts", [c])
    if not isinstance(accounts, list) or not accounts:
        raise Problem("accounts 必须是非空账号列表")
    names, sessions = set(), set()
    for account in accounts:
        if "accounts" in c and not account.get("password_file"):
            raise Problem("多账号配置必须为每个账号指定 password_file")
        for key in ("start", "end"):
            value = datetime.strptime(account[key], "%H:%M").strftime("%H:%M")
            if value != account[key]:
                raise Problem("时间必须为 HH:MM")
        if not (account["start"] < account["end"] and account["account"]
                and account["purpose"] and account["rooms"]
                and isinstance(account["members"], list)
                and all(type(i) is int for i in account["rooms"])):
            raise Problem("请检查账号、房间、成员、用途和时段")
        floors = account.get("floor_ids", [account.get("floor_id", 100455315)])
        if not isinstance(floors, list) or not floors or any(type(i) is not int for i in floors):
            raise Problem("floor_ids 必须是非空的楼层资源组整数 ID 列表")
        delay = account.get("submit_delay_seconds", 0)
        if type(delay) is not int or not 0 <= delay < 10:
            raise Problem("submit_delay_seconds 必须是 0 到 9 的整数秒")
        mail = account.get("email", c.get("email"))
        if mail is not None:
            if (not isinstance(mail, dict) or
                    any(not mail.get(k) for k in ("host", "sender", "username", "password_file")) or
                    not isinstance(mail.get("recipients"), list) or not mail["recipients"] or
                    any(not isinstance(r, str) or not r for r in mail["recipients"])):
                raise Problem("email 必须配置 SMTP 主机、发件人、用户名、密码文件和收件人列表")
            account["email"] = mail
        session = Path(account["session_file"]).resolve()
        if account["account"] in names or session in sessions:
            raise Problem("账号和 session_file 不可重复，每个账号必须使用独立会话文件")
        names.add(account["account"])
        sessions.add(session)
    return c


def store(path):
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS attempts
               (account TEXT, day TEXT, start TEXT, end TEXT, room INTEGER,
                state TEXT, receipt TEXT, PRIMARY KEY(account,day,start,end))""")
    return db


def matching(rows, key, room=None):
    _, day, start, end = key
    def millis(t):
        return int(datetime.fromisoformat(day + " " + t).replace(tzinfo=BJ).timestamp()*1000)
    for row in rows:
        if (row["resvBeginTime"] < millis(end) and millis(start) < row["resvEndTime"]):
            if room is None or (row["resvBeginTime"] == millis(start)
                                and row["resvEndTime"] == millis(end)
                                and any(r["devId"] == room for r in row["resvDevInfoList"])):
                return row
    return None


WHERE = " WHERE account=? AND day=? AND start=? AND end=?"


def save(db, key, room, state, receipt=None):
    with db:
        db.execute("INSERT OR REPLACE INTO attempts VALUES(?,?,?,?,?,?,?)",
                   (*key, room, state, receipt))


def reconcile(api, db, key, room, receipt):
    row = matching(api.records(key[1]), key, room)
    if row and (receipt is None or str(row["resvId"]) == str(receipt)):
        save(db, key, room, "confirmed", str(row["resvId"]))
        logging.info("核验成功 room=%s resvId=%s", room, row["resvId"])
        return
    logging.warning("待确认 day=%s room=%s，请在预约记录中核对", key[1], room)


def recover(api, db, account):
    for a, day, start, end, room, receipt in db.execute(
            "SELECT account,day,start,end,room,receipt FROM attempts "
            "WHERE account=? AND state='pending'", (account,)).fetchall():
        reconcile(api, db, (a, day, start, end), room, receipt)


def submit(api, db, key, rooms, body, gate, clock=now, sleep=time.sleep, ready=None):
    if db.execute("SELECT 1 FROM attempts" + WHERE, key).fetchone():
        return
    if ready is not None:
        # 开放前落盘；进程在等待期间中断时仍按待确认记录恢复。
        save(db, key, rooms[0], "pending")
        if ready():
            return
    armed = ready is not None
    room_index = 0
    for attempt in range(5):
        room = rooms[room_index]
        elapsed = (clock()-gate).total_seconds()
        if not 0 <= elapsed < 60:
            logging.warning("已超出提交窗口")
            return
        if attempt:
            rows = api.records(key[1])
            if matching(rows, key):
                row = matching(rows, key, room)
                if row:
                    save(db, key, room, "confirmed", str(row["resvId"]))
                logging.info("重试前发现已有重叠预约，本轮停止")
                return
            if sleep(0) or not 0 <= (clock()-gate).total_seconds() < 60:
                return
        if not armed:
            save(db, key, room, "pending")
        armed = False
        sent = clock()
        try:
            response = api.call("reserve", body=dict(body, resvDev=[room]))
        except RateLimited:
            logging.warning("提交被限流，保留待确认状态，本轮停止")
            return
        except Exception as exc:
            logging.warning("提交结果待确认 type=%s", type(exc).__name__)
            api.conn.close()
            reconcile(api, db, key, room, None)
            return
        logging.info("计划=%s 请求调用=%s 偏差毫秒=%.1f room=%s 第%d次提交", gate.isoformat(),
                     sent.isoformat(), (sent-gate).total_seconds()*1000, room, attempt+1)
        if response["code"] == 0:
            value = (response.get("data") or {}).get("resvId")
            receipt = str(value) if value is not None else None
            save(db, key, room, "pending", receipt)
            reconcile(api, db, key, room, receipt)
            return
        message = str(response.get("message", ""))
        occupied = any(s in message for s in ("已被预约", "已被占用", "设备预约冲突"))
        save(db, key, room, "rejected")
        logging.warning("预约被拒绝 code=%s，第%d次提交，详情见响应日志", response["code"], attempt+1)
        if occupied:
            room_index = (room_index+1) % len(rooms)
        if attempt < 4:
            if (clock()-gate).total_seconds()+3 >= 60 or sleep(3):
                return


class ResponseLogHandler(WatchedFileHandler):
    def emit(self, record):
        try:
            super().emit(record)
        except Exception:
            self.handleError(record)

    def handleError(self, record):
        logging.error("响应日志写入失败，请检查磁盘及权限")


def configure_response_log(config):
    path = Path(config.get("response_log_file", config["database"]+".responses.log"))
    handler = ResponseLogHandler(path, encoding="utf-8")
    os.chmod(path, 0o600)
    handler.setFormatter(logging.Formatter("%(asctime)s %(threadName)s %(message)s"))
    logger = logging.getLogger("reserve_response")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for old in logger.handlers[:]:
        if isinstance(old, ResponseLogHandler):
            logger.removeHandler(old)
            old.close()
    logger.addHandler(handler)


def clock_check():
    if sys.platform.startswith("linux"):
        result = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                                capture_output=True, text=True, timeout=5)
        if result.stdout.strip() != "yes":
            raise Problem("系统时钟同步尚未确认，请检查 timedatectl")


def wait_until(deadline, wait, monotonic=time.monotonic):
    while True:
        remaining = deadline-monotonic()
        if remaining <= 0:
            return False
        if wait(min(0.05 if remaining < 1 else 0.5, remaining)):
            return True


def cycle(c, api, gate, db=None, stop=None):
    day = str(gate.date()+DAY)
    key = (c["account"], day, c["start"], c["end"])
    clock_check()
    owner = api.login()
    if db is not None:
        recover(api, db, c["account"])
    rooms, body = api.prepare(day, now().date(), owner)
    if matching(api.records(day), key):
        logging.info("已有时段重叠的预约，结束任务")
        return "已有时段重叠的预约，本轮未提交"
    logging.info("预检通过 目标=%s 时段=%s-%s 人数=%s 房间=%s", day, *key[2:],
                 len(body["resvMember"]), rooms)
    if db is None:
        return
    # 提交前刷新连接，避免五分钟空闲超时。
    wait = stop.wait if stop is not None else time.sleep
    if wait(max(0, (gate-now()).total_seconds()-3)):
        return
    api.conn.close()
    if matching(api.records(day), key):
        return "已有时段重叠的预约，本轮未提交"
    anchor = now()
    tick = time.monotonic()
    submit_at = gate + timedelta(seconds=c.get("submit_delay_seconds", 0))
    deadline = tick + (submit_at-anchor).total_seconds()
    def clock():
        return anchor + timedelta(seconds=time.monotonic()-tick)
    def ready():
        return wait_until(deadline, wait) or (stop is not None and stop.is_set())
    submit(api, db, key, rooms, body, gate, clock=clock, sleep=wait, ready=ready)
    row = db.execute("SELECT state,room FROM attempts" + WHERE, key).fetchone()
    if row:
        return {"confirmed": "预约成功", "pending": "待确认，请在学校预约记录中核对",
                "rejected": "预约失败：学校拒绝预约"}[row[0]] + f"（房间 ID：{row[1]}）"
    return "预约失败：备选房间已占用或已超出提交窗口"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--config", default="/etc/library-booking/config.json")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    sub.add_parser("run").add_argument("--dry-run", action="store_true", required=True)
    sub.add_parser("serve")
    args = p.parse_args()
    os.umask(0o077)
    c = load(args.config)
    gate = opening(now())
    accounts = c.get("accounts", [c])
    if args.command != "serve":
        logging.info("放号=%s 目标日期=%s", gate.isoformat(), gate.date()+DAY)
        run_accounts(accounts, gate)
        return
    configure_response_log(c)
    with open(c["database"]+".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run_accounts(accounts, gate, c["database"])


def run_accounts(accounts, gate, database=None):
    stop = Event()
    with ThreadPoolExecutor(max_workers=len(accounts), thread_name_prefix="account") as pool:
        futures = [pool.submit(run_account, c, gate, database, stop) for c in accounts]
        errors = []
        try:
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as exc:
                    log_error(exc)
                    errors.append(exc)
                    if database is not None:
                        stop.set()
        except BaseException:
            stop.set()
            raise
        if errors:
            raise Problem(f"{len(errors)} 个账号执行失败，请检查账号日志")


def run_account(c, gate, database=None, stop=None):
    stop = stop if stop is not None else Event()
    logging.info("开始账号任务 account=%s", c["account"])
    # 每个线程独享连接和会话，SQLite 仅共享持久化记录。
    db = store(database) if database is not None else None
    try:
        if db is None:
            api = Library(c)
            try:
                cycle(c, api, gate)
            finally:
                api.conn.close()
            return
        if db.execute("SELECT 1 FROM attempts WHERE account=? AND state='pending' LIMIT 1",
                      (c["account"],)).fetchone():
            api = Library(c)
            try:
                api.login()
                recover(api, db, c["account"])
            except Exception as exc:
                log_error(exc)
            finally:
                api.conn.close()
        while not stop.is_set():
            if stop.wait(max(0, (gate-now()).total_seconds()-300)):
                return
            api = Library(c)
            result = None
            try:
                result = cycle(c, api, gate, db, stop=stop)
            except Exception as exc:
                log_error(exc)
                if not isinstance(exc, (RateLimited, LoginProblem)) and now() < gate:
                    stop.wait(min(10, max(0, (gate-now()).total_seconds())))
                    continue
                key = (c["account"], str(gate.date()+DAY), c["start"], c["end"])
                pending = db.execute("SELECT state FROM attempts" + WHERE, key).fetchone()
                result = ("待确认，请在学校预约记录中核对" if pending and pending[0] == "pending"
                          else "登录、预检或预约执行失败") + f"（{type(exc).__name__}）"
            finally:
                api.conn.close()
            if result is not None and not stop.is_set():
                notify(c.get("email"), c["account"], str(gate.date()+DAY),
                       c["start"], c["end"], result)
            gate = max(gate+DAY, opening(now()))
    except Exception:
        logging.error("账号任务失败 account=%s", c["account"])
        raise
    finally:
        if db is not None:
            db.close()


def log_error(exc):
    logging.error("%s", str(exc) if isinstance(exc, (Problem, LoginProblem)) else type(exc).__name__)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(threadName)s %(message)s")
    try:
        main()
    except Exception as exc:
        log_error(exc)
        sys.exit(3 if isinstance(exc, LoginProblem) else 1)
