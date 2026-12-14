"""研讨间接口，仅使用当前账号的正式会话。"""
import http.client
import json
import logging
import re
import os
import tempfile

from cas_login import LoginProblem, renew
from pathlib import Path
from urllib.parse import urlencode

HOST = "libytj.huel.edu.cn"


def redact_response(value, secrets=()):
    if isinstance(value, dict):
        return {key: ("[REDACTED]" if any(word in str(key).lower()
                     for word in ("token", "cookie", "password", "authorization", "secret"))
                     else redact_response(item, secrets)) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_response(item, secrets) for item in value]
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[REDACTED]")
        value = re.sub(r"(?i)(token|cookie|password|authorization|secret)([\s\"']*[:=][\s\"']*)[^\s,;<>\"']+",
                       r"\1\2[REDACTED]", value)
    return value


class Problem(Exception):
    """可在日志显示的错误。"""


class RateLimited(Problem):
    pass


class Library:
    def __init__(self, config):
        self.conn = http.client.HTTPSConnection(HOST, timeout=5)
        self.config = config
        self.headers = {"lan": "1"}
        self.owner = None

    def call(self, path, query=None, body=None):
        url = "/ic-web/" + path
        if query:
            url += "?" + urlencode(query)
        headers = dict(self.headers)
        if body is not None:
            headers.update({"Content-Type": "application/json", "Origin": "https://" + HOST})
        self.conn.request("POST" if body is not None else "GET", url,
                          json.dumps(body) if body is not None else None, headers)
        response = self.conn.getresponse()
        raw = response.read()
        if path == "reserve" and body is not None:
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = raw.decode("utf-8", errors="replace")
            secrets = [self.headers.get(k, "") for k in ("token", "Cookie")]
            secrets += [part.strip().split("=", 1)[-1]
                        for part in self.headers.get("Cookie", "").split(";") if "=" in part]
            logging.getLogger("reserve_response").info("%s", json.dumps({
                "account": self.config.get("account"), "room": body.get("resvDev"),
                "http_status": response.status,
                "headers": redact_response([{key: value} for key, value in response.getheaders()], secrets),
                "response": redact_response(payload, secrets)}, ensure_ascii=False))
        if response.status == 429:
            # 当前任务结束，避免在服务端指定的等待期内重试。
            raise RateLimited("服务端限流，本轮停止，请按站点提示稍后再试")
        if response.status != 200:
            raise Problem(f"HTTP {response.status}，检查网络及登录会话")
        try:
            value = json.loads(raw)
        except ValueError:
            raise Problem("响应不是 JSON，请检查登录会话") from None
        return value

    def read(self, path, **query):
        result = self.call(path, query)
        if result["code"] != 0:
            raise Problem(f"{path} 查询失败，请检查登录状态、验证提示及预约权限")
        return result

    def login(self):
        if self.owner is not None:
            return self.owner
        session_path = Path(self.config["session_file"])
        password_path = Path(self.config.get("password_file", session_path.with_name("session.password")))
        try:
            password = password_path.read_text().rstrip("\r\n")
        except FileNotFoundError:
            raise LoginProblem("请填写私有密码文件 session.password") from None
        if not password:
            raise LoginProblem("密码文件为空")
        self.headers.pop("token", None)
        self.headers["Cookie"] = renew(self.config["account"], password, HOST)
        result = self.call("auth/userInfo")
        if result.get("code") != 0:
            raise Problem("学校身份查询失败，请检查服务状态")
        user = result.get("data") or {}
        if str(user.get("logonName")) != self.config["account"] or not user.get("token"):
            raise Problem("身份查询返回的账号或 token 无效")
        self.headers["token"] = user["token"]
        session = {"cookie": self.headers["Cookie"], "token": user["token"]}
        with tempfile.NamedTemporaryFile(mode="w", dir=session_path.parent,
                                         prefix=".session-", delete=False) as tmp:
            try:
                json.dump(session, tmp)
                tmp.flush()
                os.replace(tmp.name, session_path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        self.owner = user["accNo"]
        return self.owner

    def records(self, day):
        rows = []
        while True:
            result = self.read("reserve/resvInfo", beginDate=day, endDate=day,
                               needStatus=6, page=len(rows)//10+1, pageNum=10,
                               orderKey="gmt_create", orderModel="desc")
            page = result["data"]
            if not isinstance(page, list):
                raise Problem("预约记录格式异常")
            rows.extend(page)
            if len(rows) >= int(result["count"]):
                return rows
            if len(page) != 10:
                raise Problem("预约记录分页不完整")

    def prepare(self, day, today, owner):
        c = self.config
        if self.read("reserve/punishInfo")["data"]:
            raise Problem("账号有处罚记录，请核实预约资格")
        members = [owner]
        for member in c["members"]:
            name = member["login"] if isinstance(member, dict) else member
            rows = self.read("account/getMembers", key=name, page=1, pageNum=10)["data"]
            ids = [r["accNo"] for r in rows if str(r["logonName"]) == name]
            if isinstance(member, dict):
                ids = [r["accNo"] for r in rows if r["accNo"] == member["accNo"]]
            if len(ids) != 1 or ids[0] in members:
                raise Problem("同行成员无法唯一匹配或重复")
            members.extend(ids)
        # 使用已开放日期确认静态规则；次日能否预约由提交结果判断。
        by_id = {}
        for floor in c.get("floor_ids", [c.get("floor_id", 100455315)]):
            rows = self.read("reserve", sysKind=1, resvDates=today.strftime("%Y%m%d"),
                             page=1, pageSize=100, labIds=floor, kindId="")["data"]
            by_id.update({r["devId"]: r for r in rows})
        rooms = []
        for rid in c["rooms"]:
            r = by_id.get(rid)
            if not r or not r["minUser"] <= len(members) <= r["maxUser"]:
                continue
            length = minutes(c["end"]) - minutes(c["start"])
            rule = r["resvRule"]
            if (rule["minResvTime"] <= length <= rule["maxResvTime"]
                and any(t["openStartTime"] <= c["start"] < c["end"] <= t["openEndTime"]
                        for t in r["openTimes"])):
                rooms.append(rid)
        if not rooms:
            raise Problem("无符合人数、开放时段和预约时长的目标研讨间")
        body = dict(sysKind=1, memberKind=2, resvKind=2, resvProperty=0,
                    appAccNo=owner, resvMember=members, testName=c["purpose"],
                    memo=c["purpose"], appUrl="", captcha="", addServices=[],
                    resvBeginTime=f"{day} {c['start']}:00", resvEndTime=f"{day} {c['end']}:00")
        return rooms, body


def minutes(value):
    hour, minute = map(int, value.split(":"))
    return 60 * hour + minute
