#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地兜底触发器：云端没发出来时，用最可靠的方式把这一轮补上。

为什么需要它
------------
GitHub 的 cron 实测存在「整段停摆」（2026-11-30 一整天零运行，11-29 只有
1 次），这种失败任何写在仓库里的代码都救不了——调度器不叫你，代码就没有
执行机会。而 `repository_dispatch` 接口本身是可靠的：实测 25 秒内必定创建
运行。所以兜底顺序是：

    1. 先查 sent.json 标记          → 已在云端发过就什么也不做
    2. 打 repository_dispatch       → 让云端自己跑（它会写标记，天然去重）
    3. 轮询标记                     → 云端跑完就结束
    4. 最后才本地发                 → 云端彻底不通时才走，并回写标记防重复

第 4 步必须回写标记，否则晚到的云端 cron 会再推一遍，变成重复推送。
2026-11-06 就踩过这个坑。

用法
----
    python3 scripts/fallback_trigger.py --stage pre
    python3 scripts/fallback_trigger.py --stage mid --no-local   # 只补云端

退出码：0 = 已送达（云端或本地）；1 = 未送达
"""

import argparse
import base64
import datetime
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OWNER, REPO = "shinning-niki", "us-share-brief"
API = f"https://api.github.com/repos/{OWNER}/{REPO}"
ENV_FILE = os.path.expanduser("~/.us-share-brief.env")
ET = ZoneInfo("America/New_York")
CN = ZoneInfo("Asia/Shanghai")

# 各阶段：本地接受的时间窗（美东）、轮询上限、等待目标时刻的余量
STAGES = {
    "pre": {"window": ("08:40", "09:40"), "poll": 5, "label": "盘前"},
    "mid": {"window": ("10:20", "12:00"), "poll": 9, "label": "盘中"},
}


def load_token():
    tok = os.environ.get("GH_PAT", "").strip()
    if tok:
        return tok
    if not os.path.exists(ENV_FILE):
        return ""
    for line in open(ENV_FILE, encoding="utf-8"):
        line = line.strip()
        if line.startswith("GH_PAT="):
            return line.split("=", 1)[1].strip()
    return ""


def call(method, url, token, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github+json",
                 "User-Agent": "fallback-trigger"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read()
            return r.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            return e.code, (json.loads(body) if body else {})
        except ValueError:
            return e.code, {"raw": body[:200].decode("utf-8", "ignore")}
    except Exception as exc:                                   # noqa: BLE001
        return 0, {"error": str(exc)}


def read_sent(token):
    """返回 (标记字典, 文件 sha)。匿名也能读，但有令牌更稳。"""
    s, d = call("GET", f"{API}/contents/data/sent.json", token)
    if s != 200 or "content" not in d:
        return None, None
    try:
        return json.loads(base64.b64decode(d["content"]).decode()), d.get("sha")
    except (ValueError, TypeError):
        return None, None


def write_sent(token, marks, sha, key, value, message):
    marks = dict(marks)
    marks[key] = value
    body = json.dumps(marks, ensure_ascii=False, indent=2)
    s, d = call("PUT", f"{API}/contents/data/sent.json", token, {
        "message": message,
        "content": base64.b64encode(body.encode()).decode(),
        "sha": sha,
        "branch": "main",
    })
    return s in (200, 201), d


def has_mark(token, key):
    marks, sha = read_sent(token)
    if marks is None:
        return None, None, None
    return (key in marks), marks, sha


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=list(STAGES), required=True)
    ap.add_argument("--no-local", action="store_true",
                    help="只补云端，云端失败也不本地发")
    ap.add_argument("--poll", type=int, default=0,
                    help="覆盖轮询上限（分钟）")
    args = ap.parse_args()

    cfg = STAGES[args.stage]
    token = load_token()
    now_et = datetime.datetime.now(ET)
    # key 与 check_done.py / mark_done.py 严格一致：盘前/盘中用美东日期，
    # 否则跨零点的补发会算出第二个 key，闸门失效导致重复推送。
    today_et = now_et.strftime("%Y-%m-%d")
    key = f"{today_et}#{args.stage}"

    print(f"[INFO] 阶段={cfg['label']} 美东 {now_et:%Y-%m-%d %H:%M}，"
          f"北京 {datetime.datetime.now(CN):%H:%M}")
    print(f"[INFO] 本次核对的标记：{key}")

    if not token:
        print(f"[WARN] 未找到令牌（{ENV_FILE}），只能匿名读、无法补发。")

    # ---- 第 1 步：云端是否已发 ----
    has, marks, sha = has_mark(token, key)
    if has is True:
        print(f"[OK] 云端已送达（{key} 存在），不做任何操作。")
        return 0
    if has is None:
        print("[WARN] 读不到 sent.json，继续按「未发」处理。")

    # ---- 时间窗检查：过了就别硬发 ----
    lo, hi = cfg["window"]
    hhmm = int(now_et.strftime("%H%M"))
    lo_v = int(lo.replace(":", ""))
    hi_v = int(hi.replace(":", ""))
    if not (lo_v <= hhmm <= hi_v):
        print(f"[SKIP] 现在美东 {now_et:%H:%M}，不在{cfg['label']}补发窗口 "
              f"（{lo}~{hi}）。补出来也是过期信息，不发。")
        return 1

    # ---- 第 2 步：让云端自己跑（最可靠，且天然去重）----
    if token:
        s, d = call("POST", f"{API}/dispatches", token, {"event_type": args.stage})
        print(f"[INFO] repository_dispatch → HTTP {s}")
        if s != 204:
            print(f"[WARN] 派发失败：{str(d)[:200]}")

        # ---- 第 3 步：轮询标记 ----
        poll = args.poll or cfg["poll"]
        deadline = time.time() + poll * 60
        step = 0
        while time.time() < deadline:
            time.sleep(20)
            step += 20
            has, _, _ = has_mark(token, key)
            if has:
                print(f"[OK] 云端补发成功（等了 {step} 秒，标记 {key} 已写入）。"
                      f"这条是云端发的，不会重复。")
                return 0
            print(f"[INFO] 已等 {step} 秒，标记还没出现…")
        print(f"[WARN] 轮询 {poll} 分钟未见标记，转本地补发。")

    if args.no_local:
        print("[FAIL] 云端没发出来，且指定了 --no-local，任务结束。")
        return 1

    # ---- 第 4 步：本地补发（最后手段）----
    print("[INFO] 本地抓数并推送…")
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "fetch_intraday.py"),
                        "--stage", args.stage],
                       cwd=ROOT, capture_output=True, text=True)
    out = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0 or "[SKIP]" in out:
        print("[FAIL] 本地也没发出来。以下是脚本输出：")
        print(out[-800:])
        return 1

    env = dict(os.environ, BARK_URL="https://api.day.app/gkcdcdfwzjww2P4XN3Pt2P")
    r2 = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "notify_intraday.py")],
                        cwd=ROOT, capture_output=True, text=True, env=env)
    print((r2.stdout or "")[-400:])
    if r2.returncode != 0:
        print("[FAIL] 推送失败：")
        print((r2.stderr or "")[-400:])
        return 1

    # 回写标记，挡住晚到的云端 cron，避免二次推送
    if token:
        has, marks, sha = has_mark(token, key)
        if has is False and sha:
            ok, d = write_sent(token, marks, sha, key, today_et,
                               f"chore: {cfg['label']}简报本地兜底补发 {key}")
            print(f"[INFO] 回写云端标记：{'成功' if ok else '失败 ' + str(d)[:120]}")
    print("[OK] 已本地补发并回写标记。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
