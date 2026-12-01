#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
美股收盘简报 · 手机推送
支持多渠道，按环境变量自动选择（配置了哪个就走哪个，可多配）：
  FEISHU_WEBHOOK   飞书群自定义机器人 webhook
  BARK_URL         Bark（iOS）基础地址，如 https://api.day.app/你的Key
  SCT_KEY          Server酱 SendKey
  PUSHPLUS_TOKEN   PushPlus token
  TG_BOT_TOKEN + TG_CHAT_ID   Telegram
  PAGE_URL         简报页面地址（默认 GitHub Pages）

读 data/brief.json，非交易日直接跳过。
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIEF = os.path.join(ROOT, "data", "brief.json")

DEFAULT_PAGE = "https://shinning-niki.github.io/us-share-brief/"
UA = "Mozilla/5.0 (compatible; USShareBriefBot/1.0)"


def post_json(url, payload, timeout=15, host=None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": UA,
    }
    # Bark 服务端按域名路由，缺 Host 头会返回 404。正常情况下 Host 由 URL
    # 自动生成；本机在境内，api.day.app 的 TLS 握手会被掐断，只能退回
    # HTTP + 真实 IP，此时必须手工补回 Host。云端不需要，默认不传。
    if host:
        headers["Host"] = host
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="ignore")


def get_url(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="ignore")


def title_of(b):
    return f"美股收盘简报 {b.get('trade_date', b.get('date', ''))}"


def build_text(b):
    """纯文本摘要：每条一行。"""
    return "\n".join(f"{it['no']}. {it['text']}" for it in (b.get("items") or []))


# --------------------------------------------------------------- 飞书
def send_feishu(url, b, page):
    items = b.get("items") or []
    md = "\n\n".join(f"**{it['no']}. {it['title']}**\n{it['text']}" for it in items)

    spx = ((b.get("indices") or {}).get("标普500") or {}).get("pct", 0)
    template = "red" if spx > 0 else ("green" if spx < 0 else "blue")

    payload = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title_of(b) + "(美东)"},
                "template": template,
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": md}},
                {"tag": "hr"},
                {"tag": "note", "elements": [
                    {"tag": "plain_text",
                     "content": f"生成于 {b.get('generated_at','')}(北京) · 数据仅供参考，不构成投资建议"}
                ]},
                {"tag": "action", "actions": [{
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "查看手机版 ↗"},
                    "url": page,
                    "type": "primary",
                }]},
            ],
        },
    }
    return post_json(url, payload)


# --------------------------------------------------------------- Bark
# 简报各维度的固定名。用于在纯文本里区分「维度」和「要闻标题」。
DIMENSIONS = {"收盘", "结构", "广度", "量能", "主线", "催化", "宏观", "指数", "板块"}


def _pct(v):
    """涨跌幅两位小数。0.00 不写成 +0.00%，写成 0.00%，避免看着像涨了。"""
    if v is None:
        return "—"
    if abs(v) < 0.005:
        return "0.00%"
    return f"{v:+.2f}%"


INDEX_ORDER = ["道琼斯", "纳斯达克", "标普500", "罗素2000", "费城半导体"]


def _verdict(b):
    """把「结构 / 广度 / 量能」三个维度压成一句判断，且不复述任何数字。

    原来的六段归因里，有五段其实在复述上面的数据行：
      结构说「费城半导体大涨」→ 收盘行已有 +2.08%
      广度说「MAG7 高出标普 1.1 个点」→ 权重股行已列全部七家
      量能说「成交额较上日放大」→ 收盘行已写「放量 249 亿」
      主线说「买盘集中通信服务、科技」→ 板块行已给强弱两极
      宏观说「美债走平、美元走强」→ 关联市场行已给读数
    读者要的是「这说明什么」，不是把数字再念一遍。所以这里只输出
    三个数据行读不出来的判断：行情性质、内部质量、量价关系。
    """
    idx = b.get("indices") or {}
    amt = b.get("amount") or {}
    mac = b.get("macro") or {}
    mag = b.get("mag7") or []

    def p(name):
        q = idx.get(name)
        return q.get("pct") if isinstance(q, dict) else None

    dj, ixic, spx = p("道琼斯"), p("纳斯达克"), p("标普500")
    clauses = []

    # 1) 行情性质：钱在进攻还是在躲
    #    必须同时看方向和差值——「道指强于纳指」在普跌里是抗跌，在普涨里才是轮动，
    #    只说差值会把「跌得少」说成「资金在买防御」
    if dj is not None and ixic is not None:
        if abs(dj) < 0.2 and abs(ixic) < 0.2:
            clauses.append("窄幅整理，多空都没拿出方向")
        elif ixic - dj > 0.8:
            if ixic > 0:
                clauses.append("成长领涨的进攻型结构，风险偏好在抬升")
            else:
                clauses.append("普跌中成长相对抗跌，属防守型的结构分化")
        elif dj - ixic > 0.8:
            if ixic < 0 and dj > 0:
                clauses.append("资金从成长撤向价值与防御，避险式轮动")
            elif dj > 0:
                clauses.append("低估值权重修复，属防守型上涨")
            else:
                clauses.append("价值跌幅小于成长，资金在撤出高估值资产")
        elif ixic > 0 and dj > 0:
            clauses.append("小幅收涨，方向感不强" if min(dj, ixic) < 0.4
                           else "普涨格局，赚钱效应有外溢")
        elif ixic < 0 and dj < 0:
            clauses.append("小幅回调，属正常波动" if max(dj, ixic) > -0.6
                           else "系统性回调，个股难有独立行情")
        else:
            clauses.append("指数分化，选方向比调仓位更重要")

    # 2) 内部质量：涨幅是不是少数大票抬出来的
    #    涨市和跌市要分开说——「广度健康」在下跌里是抛压面广，
    #    同一句话套两个方向就变成误导
    spy = (mac.get("标普500ETF") or {}).get("pct")
    rsp = (mac.get("标普等权") or {}).get("pct")
    if spy is not None and rsp is not None:
        gap = spy - rsp
        avg7 = (sum(x["pct"] for x in mag) / len(mag)) if mag else None
        heavy = avg7 is not None and spx is not None and avg7 - spx > 1.0
        down = spx is not None and spx < 0
        if gap > 0.4:
            clauses.append("跌势集中在少数权重股，多数个股跌幅有限" if down else
                           "但涨幅靠少数权重股独扛，多数成分股没跟上，扩散不足")
        elif gap < -0.4:
            clauses.append("多数个股同步下跌，抛压面较广" if down else
                           "多数个股共同推动，广度健康")
        elif heavy:
            clauses.append("七巨头是主要拖累" if down else "广度整体中性，但七巨头是主要推力")
        else:
            clauses.append("广度中性，集中度没走极端")

    # 3) 量价关系：这波涨跌有没有成交支撑
    d = amt.get("delta")
    if d is not None and spx is not None:
        if d > 0 and spx > 0:
            clauses.append("放量上攻，有增量资金参与")
        elif d > 0 and spx < 0:
            clauses.append("放量下跌，资金在真实出货，短期需时间消化")
        elif d < 0 and spx > 0:
            clauses.append("缩量上涨，持续性待放量确认")
        elif d < 0:
            clauses.append("缩量整理，多空都在观望")

    return "；".join(clauses) + "。" if clauses else ""


def _macro_view(b):
    """利率/美元的判断句（读数走【关联市场】那行，这里只留结论）。"""
    idx = b.get("indices") or {}
    spx = (idx.get("标普500") or {}).get("pct")
    mac = b.get("macro") or {}
    tlt = (mac.get("20年美债") or {}).get("pct")
    uup = (mac.get("美元") or {}).get("pct")
    gld = (mac.get("黄金") or {}).get("pct")
    parts = []
    if tlt is not None:
        if tlt < -0.3 and spx is not None and spx > 0.3:
            parts.append("利率上行却压不住股指，定价矛盾不在利率端")
        elif tlt < -0.3:
            parts.append("利率上行在压制高估值资产")
        elif tlt > 0.3:
            parts.append("利率回落，对估值是顺风")
        else:
            parts.append("利率基本走平，不是当日主要矛盾")
    if uup is not None and abs(uup) >= 0.3:
        parts.append("美元走强压制新兴市场与大宗" if uup > 0 else "美元走弱，risk-on 环境")
    if gld is not None and abs(gld) >= 0.8:
        parts.append("黄金大涨，避险或降息预期升温" if gld > 0 else "黄金回落，避险需求降温")
    return "，".join(parts) + "。" if parts else ""


def bark_body_full(b):
    """收盘简报的完整纯文本正文（不使用网页版链接）。

    结构（8 块，比原 12 块少掉的全是重复）：

      【收盘】   唯一出现点位/成交额绝对值的两行
      【定性】   性质 + 内部质量 + 量价，只给判断不给数字
      【权重股】 七家按涨幅降序
      【板块】   强弱两极
      【外围】   利率/美元的结论 + 读数
      【催化】   消息面与领涨方向的时间对齐（明确标注非因果）
      【要闻】   当日动向
      【展望】   机构观点

    2026-12-01 合并：原【结构】【广度】【量能】三段各自复述了收盘行、
    权重股行、成交额行的事实，压成一段【定性】；原【主线】与【板块】
    给出的是同一份买卖名单，删【主线】留两极；原【宏观】的判断句
    与原【关联市场】的读数合成一块【外围】。
    """
    blocks = []

    # 1. 收盘与量能：唯一出现绝对值的地方
    idx = b.get("indices") or {}
    line = " ｜ ".join(f"{k} {_pct(idx[k].get('pct'))}" for k in INDEX_ORDER if k in idx)
    if line:
        blocks.append(f"【收盘】{line}")

    amt = b.get("amount") or {}
    if amt.get("total"):
        seg = f"SPY+QQQ 成交额 {amt['total']:,.0f} 亿美元"
        d = amt.get("delta")
        if d is not None:
            word = "放量" if d > 0 else ("缩量" if d < 0 else "持平")
            seg += f"，较上日{word} {abs(d):,.0f} 亿"
        if blocks:
            blocks[-1] += f"\n{seg}"
        else:
            blocks.append(seg)

    # 2. 定性：替代原【结构】【广度】【量能】三段
    v = _verdict(b)
    if v:
        blocks.append(f"【定性】{v}")

    # 3. 权重股：全部七家，按涨幅降序（第一眼看到当日主导力量）
    mag = b.get("mag7") or []
    if mag:
        rows = sorted(mag, key=lambda x: -x["pct"])
        blocks.append("【权重股】" + " ｜ ".join(f"{i['name']} {_pct(i['pct'])}" for i in rows))

    # 4. 板块两极：中间档位对判断没有增量
    sec = b.get("sectors") or []
    if len(sec) >= 4:
        up = sorted(sec, key=lambda x: -x["pct"])[:2]
        dn = sorted(sec, key=lambda x: x["pct"])[:2]
        s = " ｜ ".join(f"{i['name']} {_pct(i['pct'])}" for i in up)
        w = " ｜ ".join(f"{i['name']} {_pct(i['pct'])}" for i in dn)
        blocks.append(f"【板块】强 {s}\n弱 {w}")

    # 5. 外围：判断句 + 读数，合成一块（原【宏观】与【关联市场】重复）
    #    读数里剥掉「标普500ETF / 标普等权」——这是广度代理，结论已在【定性】
    mac = b.get("macro") or {}
    skip = {"标普500ETF", "标普等权"}
    parts = [f"{k} {_pct(val.get('pct'))}" for k, val in mac.items()
             if k not in skip and isinstance(val, dict)]
    view = _macro_view(b)
    if view and parts:
        blocks.append(f"【外围】{view}\n{' ｜ '.join(parts)}")
    elif parts:
        blocks.append("【外围】" + " ｜ ".join(parts))
    elif view:
        blocks.append("【外围】" + view)

    # 6. 催化：六段归因里唯一不与数据行重复的一段，保留但剪掉冗长免责话术
    attr = {x.get("k"): (x.get("t") or "").strip() for x in (b.get("attribution") or [])}
    cat = attr.get("催化")
    if cat:
        cat = cat.replace("。这只是时间上的对齐，不能据此认定因果。", "（仅时间对齐，非因果）。")
        cat = cat.replace("。这只是时间上的对齐，不能据此认定因果", "（仅时间对齐，非因果）")
        blocks.append(f"【催化】{cat}")

    # 7. 当日最新动向
    #    「12月股市会上涨吗？…历史表现如何。」这类设问式标题是流量稿，
    #    标题里没有任何事实，放进简报只会稀释前两条。含问号一律不进。
    news = [n for n in (b.get("news") or [])
            if not any(q in (n.get("title") or "") for q in ("？", "?"))]
    if news:
        rows = [f"· {n.get('time','')} {n.get('title','')}".strip() for n in news[:3]]
        blocks.append("【要闻】\n" + "\n".join(rows))

    # 8. 机构观点
    ot = b.get("outlook") or []
    if ot:
        rows = [f"· {o.get('org','')}：{o.get('title','')}" for o in ot[:2]]
        blocks.append("【展望】\n" + "\n".join(rows))

    if not blocks:
        return bark_body(b)
    return "\n\n".join(blocks)


def bark_body(b):
    """兜底正文：当 brief.json 缺 sections（只有 items）时使用。

    条目按 tag 分流，不按 title 猜：

      · 指数 / 结构 / 广度… 是「维度」，text 是结论，标题就是维度名，加【】突出
      · 要闻的 title 是原文标题的译文、且在 fetch_brief 里被硬截到 24 字，
        与 text（完整译文）说的是同一件事。两者拼在一起会出现
        「甲骨文申请出售200亿美元…甲骨文周一提交了发行新股」这种重复，
        所以只取 text
      · 展望的 text 自带媒体来源（CNBC · 科技：…），直接输出
    """
    out = []
    for it in (b.get("items") or []):
        t = (it.get("text") or "").strip()
        if not t:
            continue
        tag = (it.get("tag") or "").strip()
        title = (it.get("title") or "").strip()
        if tag == "指数" or title in DIMENSIONS:
            out.append(f"【{title or tag}】{t}")
        elif tag == "展望":
            out.append(f"【展望】{t}")
        else:
            out.append(f"· {t}")
    return "\n\n".join(out)


def send_bark(base, b, page):
    """POST 推送，简报全文随消息下发。

    为什么不再用 GET + url 参数带跳转链接：

      GitHub Pages 的 185.199.108-111.153 在国内时断时续（DNS 能解析，
      链路时通时不通）。而 Bark 消息一旦带 url，iOS 点击通知是直接跳
      浏览器——等于把「看简报」这件事绑死在一条不可靠的路上，链接不通
      时用户既看不到内容也退不回来。

    改为正文随推送下发后，点通知是在 Bark 内展开，内容在收到推送的
    那一刻就已经落到设备上，展开不再发起任何网络请求。

    2026-12-01 起网页版链接整体取消：页面内容已按同样结构搬进正文
    （指数/量能、六段归因、板块两极、七巨头、宏观、要闻、展望）。
    留一个国内时通时不通的链接，只会让人误以为「内容在别处」。
    """
    base = base.rstrip("/")
    text = bark_body_full(b)
    payload = {
        "title": f"美股收盘 {b.get('trade_date', '')}",
        "body": text,
        "group": "美股简报",
        "isArchive": 1,
    }
    # BARK_URL 形如 https://api.day.app/<device_key>，POST 端点要取 origin + /push，
    # device_key 放进 JSON。自建 Bark 同样适用。
    origin, _, key = base.rpartition("/")
    if not origin.startswith("http"):
        origin, key = base, ""
    if key:
        payload["device_key"] = key
    return post_json(origin + "/push", payload,
                     host=os.environ.get("BARK_HOST") or None)


# --------------------------------------------------------------- Server酱
def send_sct(key, b, page):
    url = f"https://sctapi.ftqq.com/{key}.send"
    data = urllib.parse.urlencode({
        "title": title_of(b),
        "desp": build_text(b) + f"\n\n[查看手机版]({page})",
    }).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={
        "Content-Type": "application/x-www-form-urlencoded", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read().decode("utf-8", errors="ignore")


# --------------------------------------------------------------- PushPlus
def send_pushplus(token, b, page):
    payload = {
        "token": token,
        "title": title_of(b),
        "content": build_text(b) + f"<br><br><a href='{page}'>查看手机版</a>",
        "template": "html",
    }
    return post_json("https://www.pushplus.plus/send", payload)


# --------------------------------------------------------------- Telegram
def send_telegram(token, chat_id, b, page):
    text = f"*{title_of(b)}*\n\n" + build_text(b) + f"\n\n[查看手机版]({page})"
    payload = {"chat_id": chat_id, "text": text,
               "parse_mode": "Markdown", "disable_web_page_preview": False}
    return post_json(f"https://api.telegram.org/bot{token}/sendMessage", payload)


def main():
    if not os.path.exists(BRIEF):
        print("[SKIP] 没有 brief.json")
        return 0
    with open(BRIEF, "r", encoding="utf-8") as f:
        b = json.load(f)

    if not b.get("is_trading_day"):
        print(f"[SKIP] 非交易日，不推送（{b.get('reason','')}）")
        return 0

    page = os.environ.get("PAGE_URL", DEFAULT_PAGE)
    sent, failed = [], []
    channels = []

    if os.environ.get("FEISHU_WEBHOOK"):
        channels.append(("飞书", lambda: send_feishu(os.environ["FEISHU_WEBHOOK"], b, page)))
    if os.environ.get("BARK_URL"):
        channels.append(("Bark", lambda: send_bark(os.environ["BARK_URL"], b, page)))
    if os.environ.get("SCT_KEY"):
        channels.append(("Server酱", lambda: send_sct(os.environ["SCT_KEY"], b, page)))
    if os.environ.get("PUSHPLUS_TOKEN"):
        channels.append(("PushPlus", lambda: send_pushplus(os.environ["PUSHPLUS_TOKEN"], b, page)))
    if os.environ.get("TG_BOT_TOKEN") and os.environ.get("TG_CHAT_ID"):
        channels.append(("Telegram",
                         lambda: send_telegram(os.environ["TG_BOT_TOKEN"],
                                               os.environ["TG_CHAT_ID"], b, page)))

    if not channels:
        # 以前这里 return 0，Secret 一旦丢失（或从没写进仓库），工作流会
        # 显示绿色成功但什么都没送出去。没送出去就是失败，必须报错。
        print("[ERR] 未配置任何推送渠道，简报没有送达任何地方。", file=sys.stderr)
        print("      请至少配置 FEISHU_WEBHOOK / BARK_URL / SCT_KEY / PUSHPLUS_TOKEN 之一。",
              file=sys.stderr)
        return 1

    for name, fn in channels:
        try:
            resp = fn()
            sent.append(name)
            print(f"[OK] {name} 推送成功 {str(resp)[:120]}")
        except Exception as e:
            failed.append(name)
            print(f"[ERR] {name} 推送失败: {e}", file=sys.stderr)
        time.sleep(0.5)

    print(f"[DONE] 成功 {len(sent)} / 失败 {len(failed)}")
    if failed and not sent:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
