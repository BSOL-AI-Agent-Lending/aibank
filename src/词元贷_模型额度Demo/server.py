#!/usr/bin/env python3
"""AI Bank · 给 Agent 的授信层：借模型额度（演示，全部是模拟数据，不动真钱）

用户抵押 ETH/BTC/USDC，拿到一条授信额度：能借多少 = 抵押市值 × 底层协议的最高借款比例 × 80%（和开发者平台一致，
ETH 64%、BTC 58.4%、USDC 60%）。Agent 跑任务时模型额度用完，就从这条额度里借一笔，充进用户自己的模型账户，任务不中断。
用多少借多少，按天计息；到期还款取回抵押，不还就到期按划扣授权用抵押结清；币价跌到底层协议的清算线，用抵押提前结清。
2026-11-30 起去掉了平台币（AIB）。

一个文件三种用法，只用 Python 标准库：
  python3 server.py              # 网页面板 http://localhost:8790 ，同时在 /mcp 提供 MCP（HTTP）
  python3 server.py --stdio      # MCP（stdio），给 Claude Desktop 这类本地客户端
  python3 server.py --selftest   # 跑一遍规则检查
"""
import contextlib, fcntl, json, os, random, sys, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("AIBANK_DATA", os.path.join(HERE, ".data"))
STATE_F, LOCK_F = os.path.join(DATA, "state.json"), os.path.join(DATA, "state.lock")
PORT = int(os.environ.get("AIBANK_PORT", "8790"))

# ---------------------------------------------------------------- 规则（演示值）
P = {
    "safety": 0.80,         # 只借到底层协议最高借款比例的 80%，留 20% 安全垫（和开发者平台一致）
    "warn_f": 0.90,         # 借款到「最高借款比例 × 90%」提醒补抵押（ETH 是抵押的 72%）
    "liq_penalty": 0.05,    # 被提前结清时多扣 5%
    "apr": 0.10,            # 有抵押的借款年化 10%，按天计
    "draw_fee": 0.01,       # 每借一笔收 1% 服务费
    "term_days": 30,        # 借期 30 天
    "grace_days": 3,        # 到期后宽限 3 天
    "settle_fee": 0.003,    # 用抵押还款时的换币成本
    "auto_topup_default": 20.0,
    "steps_per_hour": 30,      # 预测「还能撑多久」用：你的 Agent 每小时约跑 30 步（演示假设）
    "sim_steps_per_hour": 1.25,  # 面板里其他 Agent 的速度：每 2 小时跑 1–4 步，平均 2.5 步
    "runway_warn_hours": 8,    # 预计 8 小时内会停、又没安排好，就提前预警
}
ASSETS = ["ETH", "BTC", "USDC"]
LTV = {"ETH": 0.80, "BTC": 0.73, "USDC": 0.75}   # 底层协议（Aave）的最高借款比例
LIQ = {"ETH": 0.83, "BTC": 0.78, "USDC": 0.78}   # 底层协议的清算线：借款碰到它，用抵押提前结清
BASE_PRICES = {"ETH": 1705.0, "BTC": 98000.0, "USDC": 1.0}
SIM_NAMES = [("研究助手", "整理 40 篇论文写综述"), ("代码迁移", "把仓库迁到 TypeScript"), ("客服 Agent", "处理今天的 300 条工单"),
             ("翻译 Agent", "翻译 12 万字的白皮书"), ("交易研究", "回测 20 个策略"), ("数据清洗", "清洗 50 万行订单数据"),
             ("视频脚本", "写 30 条短视频脚本"), ("测试 Agent", "给 200 个接口补测试"), ("合同审阅", "审 80 份供应商合同"),
             ("运营助手", "生成 500 个商品描述")]


def r2(x): return round(float(x) + 1e-12, 2)
def money(x): return f"${x:,.2f}"


# ---------------------------------------------------------------- 状态：一个 JSON 文件，进程之间用文件锁
def new_account(name, kind="you", wallet=None):
    return {"name": name, "kind": kind, "wallet": wallet or {"ETH": 2.0, "BTC": 0.0, "USDC": 200.0},
            "collateral": {a: 0.0 for a in ASSETS}, "model_balance": 3.0,
            "loans": [], "auto_topup": {"on": False, "max_per_day": P["auto_topup_default"], "used_today": 0.0, "day": 0},
            "tasks": [], "alerted": False, "pace": P["sim_steps_per_hour"] if kind == "sim" else P["steps_per_hour"]}


def fresh_state():
    return {"v": 2, "day": 0.0, "prices": dict(BASE_PRICES), "accounts": {"you": new_account("你的账户")},
            "events": [], "series": [], "sim": {"running": False, "speed": 1},
            "platform": {"interest": 0.0, "fees": 0.0, "settled": 0, "liquidated": 0,
                         "tasks_saved": 0, "tasks_done": 0, "drawn_total": 0.0, "warned": 0, "prearranged": 0}}


@contextlib.contextmanager
def tx(write=True):
    os.makedirs(DATA, exist_ok=True)
    with open(LOCK_F, "a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            with open(STATE_F, encoding="utf-8") as f: S = json.load(f)
        except Exception:
            S = fresh_state()
        if S.get("v") != 2: S = fresh_state()  # 旧数据带平台币、按 50% 借的口径，直接换成新的
        for A in S["accounts"].values():
            A.setdefault("pace", P["sim_steps_per_hour"] if A.get("kind") == "sim" else P["steps_per_hour"])
        S["platform"].setdefault("warned", 0); S["platform"].setdefault("prearranged", 0)
        yield S
        if write:
            tmp = STATE_F + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f: json.dump(S, f, ensure_ascii=False)
            os.replace(tmp, STATE_F)


def emit(S, acct, kind, text, amount=None):
    S["events"].append({"id": uuid.uuid4().hex[:8], "t": time.time(), "day": r2(S["day"]), "acct": acct,
                        "name": S["accounts"].get(acct, {}).get("name", acct), "kind": kind, "text": text, "amount": amount})
    S["events"] = S["events"][-400:]


class Refuse(Exception):
    def __init__(self, code, msg, hint="", **extra):
        super().__init__(msg); self.code, self.msg, self.hint, self.extra = code, msg, hint, extra


# ---------------------------------------------------------------- 计算
def coll_value(S, A): return sum(A["collateral"][a] * S["prices"][a] for a in ASSETS)
def open_loans(A, src=None): return [l for l in A["loans"] if l["status"] == "open" and (src is None or l["src"] == src)]
def owed(l): return l["principal"] + l["fee"] + l["interest"]
def secured_debt(A): return sum(owed(l) for l in open_loans(A))
def line(S, A, f): return sum(A["collateral"][a] * S["prices"][a] * f(a) for a in ASSETS)
def secured_limit(S, A): return line(S, A, lambda a: LTV[a] * P["safety"])   # 能借上限
def warn_line(S, A): return line(S, A, lambda a: LTV[a] * P["warn_f"])       # 提醒补抵押
def max_line(S, A): return line(S, A, lambda a: LTV[a])                      # 底层最高借款比例
def liq_line(S, A): return line(S, A, lambda a: LIQ[a])                      # 清算线：提前结清


def ltv(S, A):
    v = coll_value(S, A); d = secured_debt(A)
    return 0.0 if d <= 0 else (9.99 if v <= 0 else d / v)


def available(S, A):
    return r2(max(0.0, secured_limit(S, A) - secured_debt(A)) / (1 + P["draw_fee"]))


def health(S, A):
    d = secured_debt(A)
    return "safe" if d < warn_line(S, A) else "warn" if d < max_line(S, A) else "danger"


# ---------------------------------------------------------------- 还能撑多久：在额度用完之前，先把借款条件谈好
def fmt_dur(h):
    if h < 1: return f"约 {max(1, round(h * 60))} 分钟"
    if h < 48: return f"约 {h:.1f} 小时".replace(".0 小时", " 小时")
    return f"约 {h / 24:.1f} 天".replace(".0 天", " 天")


def current_task(A):
    return next((t for t in reversed(A["tasks"]) if t["status"] in ("running", "paused")), None)


def quote_for(S, A, amt):
    return {"amount_usd": r2(amt), "fee_usd": r2(amt * P["draw_fee"]), "interest_30d_usd": r2(amt * P["apr"] * 30 / 365)}


def quote_text(q):
    return f"服务费 {money(q['fee_usd'])}，30 天利息约 {money(q['interest_30d_usd'])}" if q["fee_usd"] else "不收费"


def runway(S, A, t=None):
    """按任务的消耗往前推：模型额度还能撑多久、在第几步用完、自动续额度能不能接上、会不会停、差多少。
    只算不借。往前推的规则和 run_task 一样（额度不够时按自动续额度借，每天有上限，过了零点上限重置）。"""
    t = t or current_task(A)
    if not t or t["total"] <= t["done"]:
        return {"state": "idle", "message": "现在没有在跑的任务。"}
    pace = A.get("pace", P["steps_per_hour"]); cost = t["cost"]; left = t["total"] - t["done"]
    bal0 = A["model_balance"]; bal = bal0; av0 = av = available(S, A); au = A["auto_topup"]
    cur = int(S["day"]); per_h = cost * pace
    room = max(0.0, au["max_per_day"] - (au["used_today"] if au["day"] == cur else 0.0)) if au["on"] else 0.0
    out_step = stop_step = None; out_h = stop_h = h = borrow = 0.0; reason = ""
    for i in range(left):
        d = int(S["day"] + h / 24)
        if d != cur: cur, room = d, (au["max_per_day"] if au["on"] else 0.0)
        if bal + 1e-9 < cost:
            if out_step is None: out_step, out_h = t["done"] + i + 1, h
            amt = min(cost * (left - i) - bal, room, av) if au["on"] else 0.0
            if amt <= 0 or bal + amt + 1e-9 < cost:
                stop_step, stop_h = t["done"] + i + 1, h
                reason = ("没开自动续额度" if not au["on"] else "可借额度不够" if av <= room + 1e-9
                          else f"自动续额度到了每天上限 {money(au['max_per_day'])}")
                break
            bal += amt; room -= amt; av -= amt; borrow += amt
        bal -= cost; h += 1 / pace
    empty = bal0 + 1e-9 < cost
    lasts = "已用完" if empty else fmt_dur(bal0 / per_h)
    r = {"task": t["name"], "progress": f"{t['done']}/{t['total']}", "model_balance_usd": r2(bal0), "burn_per_hour_usd": r2(per_h),
         "lasts_hours": round(bal0 / per_h, 3), "lasts": lasts, "steps_on_balance": int((bal0 + 1e-9) // cost), "steps_left": left,
         "task_still_needs_usd": r2(cost * left), "assumption": f"按这个任务每步 {money(cost)}、每小时约 {pace:g} 步估算（演示假设）"}
    if out_step is None:
        return {**r, "state": "enough", "message": f"余额 {money(bal0)} 够把「{t['name']}」跑完（还要 {left} 步，约 {money(cost * left)}），不用借。"}
    r.update({"runs_out_at_step": out_step, "runs_out_in": "现在" if empty else fmt_dur(out_h)})
    head = f"模型额度已经不够跑第 {out_step} 步" if empty else f"按现在的速度，模型额度还能撑{lasts}，在第 {out_step} 步用完"
    if stop_step is None:
        q = quote_for(S, A, borrow)
        return {**r, "state": "arranged", "will_auto_borrow_usd": r2(borrow), "quote": q,
                "message": head + f"；已经安排好了：到时按自动续额度借约 {money(borrow)}（{quote_text(q)}），任务不会停。"}
    short = r2(cost * (t["total"] - stop_step + 1) - bal)
    gap = r2(max(0.0, cost * left - bal0)); fixes = []
    if gap <= av0 + 1e-9:
        q = quote_for(S, A, gap)
        fixes.append({"do": f"现在先借好 {money(gap)}（{quote_text(q)}）", "tool": "aibank_draw", "amount_usd": gap, "quote": q})
        if not au["on"]: fixes.append({"do": "或者打开自动续额度，额度用完时自动借", "tool": "aibank_set_auto_topup"})
        elif "上限" in reason: fixes.append({"do": f"或者把每天上限调到约 {money(au['max_per_day'] + short)}", "tool": "aibank_set_auto_topup",
                                            "max_per_day_usd": r2(au["max_per_day"] + short)})
    else:
        lack = (gap - av0) * (1 + P["draw_fee"]) / (LTV["ETH"] * P["safety"])
        fixes.append({"do": f"可借额度还差约 {money(gap - av0)}：再存约 {lack / S['prices']['ETH']:.3f} ETH 当抵押（或等值的 BTC、USDC），再借",
                      "tool": "aibank_deposit_collateral"})
    when = "会停在" if stop_h <= 1e-9 else f"预计{fmt_dur(stop_h)}后停在"
    return {**r, "state": "short", "stops_at_step": stop_step, "stops_in_hours": round(stop_h, 3), "stops_in": "现在" if stop_h <= 1e-9 else fmt_dur(stop_h),
            "reason": reason, "still_short_usd": short, "gap_now_usd": gap, "fixes": fixes,
            "message": head + (f"，自动续上约 {money(borrow)} 之后" if borrow else "") +
                       f"，{when}第 {stop_step} 步（{reason}），还差约 {money(short)}。建议：{fixes[0]['do']}。"}


def runway_lane(S, A):
    """给面板任务线用的精简版：在哪里用完（金色短线）、在哪里停（珊瑚色菱形）。"""
    t = current_task(A)
    if not t or t["status"] != "running": return None
    w = runway(S, A, t)
    if w["state"] in ("idle", "enough"): return {"state": w["state"]}
    out_f = (w["runs_out_at_step"] - 1) / t["total"]
    stop_f = (w["stops_at_step"] - 1) / t["total"] if w["state"] == "short" else None
    return {"state": w["state"], "out_f": None if stop_f is not None and out_f >= stop_f else round(out_f, 4),
            "stop_f": None if stop_f is None else round(stop_f, 4), "lasts": w["lasts"]}


def acct_view(S, key):
    A = S["accounts"][key]; d = secured_debt(A); v = coll_value(S, A)
    liq_px = None
    if d > 0 and A["collateral"]["ETH"] > 0:
        other = liq_line(S, A) - A["collateral"]["ETH"] * S["prices"]["ETH"] * LIQ["ETH"]
        liq_px = r2(max(0.0, (d - other) / (A["collateral"]["ETH"] * LIQ["ETH"])))
    due = sorted(open_loans(A), key=lambda l: l["due"])
    return {"account": A["name"], "wallet": {k: round(v_, 6) for k, v_ in A["wallet"].items()},
            "collateral": {k: round(v_, 6) for k, v_ in A["collateral"].items() if v_}, "collateral_value_usd": r2(v),
            "credit": {
                "available_usd": available(S, A), "secured_limit_usd": r2(secured_limit(S, A)), "secured_owed_usd": r2(d),
                "loan_to_value_pct": round(ltv(S, A) * 100, 1), "health": health(S, A),
                "eth_price_settles_at_usd": liq_px},
            "model_account_balance_usd": r2(A["model_balance"]),
            "runway": runway(S, A),
            "auto_topup": {"on": A["auto_topup"]["on"], "max_per_day_usd": A["auto_topup"]["max_per_day"]},
            "open_loans": [{"id": l["id"], "source": "ETH/BTC/USDC 抵押", "principal_usd": r2(l["principal"]),
                            "owed_usd": r2(owed(l)), "due_in_days": round(l["due"] - S["day"], 1),
                            "for": l.get("task", "")} for l in due],
            "tasks": [{"task": t["name"], "status": t["status"], "progress": f"{t['done']}/{t['total']}", "done": t["done"], "total": t["total"],
                       "borrow_at": t.get("borrow_at")} for t in A["tasks"][-5:]],
            "demo_day": round(S["day"], 1), "prices": {k: S["prices"][k] for k in ("ETH", "BTC")}}


# ---------------------------------------------------------------- 动作
def deposit(S, key, asset, amount):
    A = S["accounts"][key]; asset = asset.upper(); amount = float(amount)
    if asset not in ASSETS: raise Refuse("asset_not_allowed", f"能抵押的是 {', '.join(ASSETS)}")
    if amount <= 0: raise Refuse("amount_invalid", "数量要大于 0")
    if amount > A["wallet"][asset] + 1e-12: raise Refuse("not_enough", f"钱包里只有 {A['wallet'][asset]} {asset}")
    A["wallet"][asset] -= amount; A["collateral"][asset] += amount
    emit(S, key, "collateral", f"存入 {amount:g} {asset} 当抵押，额度增加 {money(amount * S['prices'][asset] * LTV[asset] * P['safety'])}", r2(amount * S["prices"][asset]))
    return {"status": "deposited", "message": f"已存入 {amount:g} {asset} 当抵押。", **acct_view(S, key)}


def withdraw(S, key, asset, amount):
    A = S["accounts"][key]; asset = asset.upper(); amount = float(amount)
    if asset not in ASSETS or amount <= 0 or amount > A["collateral"].get(asset, 0) + 1e-12: raise Refuse("amount_invalid", "取回的数量不对")
    A["collateral"][asset] -= amount
    if secured_debt(A) > secured_limit(S, A) + 1e-9:
        A["collateral"][asset] += amount
        raise Refuse("would_be_undercollateralized", "取出后借款会超过能借上限", "先还一部分，或少取一些")
    A["wallet"][asset] += amount
    emit(S, key, "withdraw", f"取回 {amount:g} {asset}")
    return {"status": "withdrawn", **acct_view(S, key)}


def draw(S, key, amount, task="", auto=False):
    A = S["accounts"][key]; amount = r2(amount)
    if amount <= 0: raise Refuse("amount_invalid", "金额要大于 0")
    av = available(S, A)
    if amount > av + 1e-9:
        raise Refuse("credit_insufficient", f"可借额度只有 {money(av)}", "少借一些，或者多存抵押", available_usd=av)
    fee = r2(amount * P["draw_fee"])
    A["loans"].append({"id": "ln_" + uuid.uuid4().hex[:6], "src": "secured", "principal": amount, "fee": fee, "interest": 0.0,
                       "day": S["day"], "due": S["day"] + P["term_days"], "status": "open", "task": task})
    S["platform"]["fees"] += fee; A["model_balance"] += amount; S["platform"]["drawn_total"] += amount
    how = "自动续上" if auto else "借了"
    emit(S, key, "draw", f"{how} {money(amount)} 模型额度" + (f"（{task}）" if task else ""), amount)
    daily = r2(amount * P["apr"] / 365)
    return {"status": "drawn", "amount_usd": amount, "fee_usd": fee, "interest_per_day_usd": daily, "due_in_days": P["term_days"],
            "message": f"已借 {money(amount)}，充进你的模型账户。服务费 {money(fee)}，每天利息约 {money(daily)}，{P['term_days']} 天内还；"
                       f"到期加宽限 {P['grace_days']} 天没还，按划扣授权从抵押里扣。",
            **acct_view(S, key)}


def repay(S, key, amount="all"):
    A = S["accounts"][key]; loans = sorted(open_loans(A), key=lambda l: l["due"])
    if not loans: raise Refuse("nothing_owed", "现在没有欠款")
    total = sum(owed(l) for l in loans)
    pay = total if str(amount) == "all" else min(float(amount), total)
    if pay > A["wallet"]["USDC"] + 1e-9: raise Refuse("not_enough_usdc", f"钱包里只有 {money(A['wallet']['USDC'])} USDC，要还 {money(pay)}", "少还一些，或者用抵押还")
    left = pay
    for l in loans:
        need = owed(l)
        if left + 1e-9 >= need:
            left -= need; l["status"] = "repaid"; S["platform"]["interest"] += l["interest"]
        else:
            k = left / need; l["principal"] *= (1 - k); l["fee"] *= (1 - k); l["interest"] *= (1 - k); left = 0
        if left <= 1e-9: break
    A["wallet"]["USDC"] -= pay
    emit(S, key, "repay", f"还款 {money(pay)}", r2(pay))
    return {"status": "repaid", "paid_usd": r2(pay), "message": f"已还 {money(pay)}。" + ("欠款已还清，抵押的 ETH/BTC/USDC 都可以取回。" if not open_loans(A) else ""), **acct_view(S, key)}


def settle_with_collateral(S, key, reason="user", penalty=0.0):
    """用抵押结清欠款：按现价卖出等值的抵押，剩下的留在抵押里（用户可以取回）。"""
    A = S["accounts"][key]; sec = open_loans(A)
    if not sec: raise Refuse("nothing_owed", "现在没有欠款")
    need = sum(owed(l) for l in sec) * (1 + P["settle_fee"] + penalty); sold = {}
    for a in ["USDC", "ETH", "BTC"]:
        if need <= 1e-9: break
        val = A["collateral"][a] * S["prices"][a]
        if val <= 0: continue
        take = min(val, need); q = take / S["prices"][a]
        A["collateral"][a] -= q; sold[a] = round(q, 6); need -= take
    shortfall = r2(max(0.0, need))
    for l in sec: l["status"] = "settled"; S["platform"]["interest"] += l["interest"]
    if reason == "liquidation": S["platform"]["liquidated"] += 1
    else: S["platform"]["settled"] += 1
    txt = {"user": "用抵押还清欠款", "due": "到期未还，按划扣授权用抵押结清", "liquidation": "币价跌到清算线，抵押提前结清"}[reason]
    emit(S, key, "settle" if reason != "liquidation" else "liquidation",
         txt + "：卖出 " + "、".join(f"{v:g} {k}" for k, v in sold.items()) + (f"，还差 {money(shortfall)}" if shortfall else ""))
    return {"status": "settled", "sold": sold, "shortfall_usd": shortfall,
            "message": txt + "。剩下的抵押还在你名下，可以取回。", **acct_view(S, key)}


def set_auto(S, key, on, max_per_day=None):
    A = S["accounts"][key]; A["auto_topup"]["on"] = bool(on)
    if max_per_day is not None:
        if float(max_per_day) <= 0: raise Refuse("amount_invalid", "每天上限要大于 0")
        A["auto_topup"]["max_per_day"] = r2(max_per_day)
    emit(S, key, "rule", ("打开" if on else "关闭") + f"自动续额度，每天最多 {money(A['auto_topup']['max_per_day'])}")
    return {"status": "ok", **acct_view(S, key)}


def run_task(S, key, task, steps=10, cost=1.5):
    """模拟 Agent 跑任务：每一步花一点模型额度。额度不够时，开了自动续额度就自动借，没开就停下。"""
    A = S["accounts"][key]; steps, cost = int(steps), float(cost)
    if steps <= 0 or steps > 200 or cost <= 0: raise Refuse("amount_invalid", "步数 1–200，每步花费要大于 0")
    t = next((x for x in A["tasks"] if x["name"] == task and x["status"] != "done"), None)
    if not t:
        t = {"name": task, "total": steps, "done": 0, "cost": cost, "status": "running", "saved": False}; A["tasks"].append(t)
    t["status"] = "running"
    fc = runway(S, A, t)  # 开跑前先预测：会不会停、差多少，把借款条件先摆出来
    log = ["开跑前预测：" + fc["message"]]
    if fc["state"] == "short" and not t.get("warned"):
        t["warned"] = True; S["platform"]["warned"] += 1
        emit(S, key, "runway", f"「{task}」开跑前预测：预计停在第 {fc['stops_at_step']} 步（{fc['reason']}），还差约 {money(fc['still_short_usd'])}")
    while t["done"] < t["total"]:
        if A["model_balance"] + 1e-9 < t["cost"]:
            need = r2(max(t["cost"] * (t["total"] - t["done"]) - A["model_balance"], 0.01))
            au = A["auto_topup"]
            if au["day"] != int(S["day"]): au["day"], au["used_today"] = int(S["day"]), 0.0
            room = r2(min(need, au["max_per_day"] - au["used_today"], available(S, A))) if au["on"] else 0
            if room >= t["cost"] - A["model_balance"] - 1e-9 and room > 0:
                draw(S, key, room, task, auto=True); au["used_today"] += room
                if not t["saved"]: t["saved"] = True; S["platform"]["tasks_saved"] += 1; t["borrow_at"] = t["done"]
                log.append(f"第 {t['done'] + 1} 步额度用完，自动借了 {money(room)}，接着跑")
                continue
            t["status"] = "paused"
            emit(S, key, "paused", f"「{task}」第 {t['done'] + 1} 步额度用完，停下了")
            return {"status": "paused", "task": task, "progress": f"{t['done']}/{t['total']}", "need_usd": need, "forecast_before_start": fc,
                    "message": f"任务跑到第 {t['done'] + 1}/{t['total']} 步，模型额度用完了，还差约 {money(need)}。" +
                               (" 可借额度也不够，要先存 ETH/BTC/USDC 或抵押平台币。" if available(S, A) <= 0 else
                                f" 今天自动续额度已经用到上限 {money(au['max_per_day'])}，可以手动借一笔（aibank_draw），或者调高每天上限。" if au["on"] else
                                " 可以用 aibank_draw 借一笔接着跑，或者打开自动续额度。"),
                    "log": log, **acct_view(S, key)}
        A["model_balance"] -= t["cost"]; t["done"] += 1
    t["status"] = "done"; S["platform"]["tasks_done"] += 1
    emit(S, key, "done", f"「{task}」完成" + ("（中途自动续了额度，没有中断）" if t["saved"] else ""))
    return {"status": "done", "task": task, "progress": f"{t['done']}/{t['total']}", "log": log, "forecast_before_start": fc,
            "message": "任务完成。" + ("中途额度用完时自动借了额度，没有中断。" if t["saved"] else ""), **acct_view(S, key)}


# ---------------------------------------------------------------- 时间、价格（演示控制）
def advance(S, days):
    """时间往前走：计利息、到期处理、按价格检查清算。"""
    steps = max(1, int(days * 4)); dt = days / steps
    for _ in range(steps):
        S["day"] += dt
        for key, A in S["accounts"].items():
            for l in open_loans(A): l["interest"] += (l["principal"] + l["fee"]) * P["apr"] / 365 * dt
            if any(S["day"] > l["due"] + P["grace_days"] for l in open_loans(A)): settle_with_collateral(S, key, "due")
            check_ltv(S, key)
    snapshot(S)


def check_ltv(S, key):
    A = S["accounts"][key]
    d = secured_debt(A)
    if d <= 0: A["alerted"] = False; return
    if d >= liq_line(S, A): settle_with_collateral(S, key, "liquidation", P["liq_penalty"]); A["alerted"] = False
    elif d >= warn_line(S, A) and not A["alerted"]:
        A["alerted"] = True; emit(S, key, "warn", f"借款已到抵押的 {ltv(S, A) * 100:.0f}%，碰到底层清算线（ETH 83%）会用抵押提前结清，建议补抵押")


def shock(S, asset, pct):
    S["prices"][asset] = r2(S["prices"][asset] * (1 + pct / 100))
    emit(S, "platform", "price", f"{asset} {'跌' if pct < 0 else '涨'} {abs(pct):g}%，现价 {money(S['prices'][asset])}")
    for k in list(S["accounts"]): check_ltv(S, k)
    snapshot(S)


def snapshot(S):
    tot = platform_totals(S)
    S["series"].append({"day": round(S["day"], 2), "outstanding": tot["outstanding"], "collateral": tot["collateral"]})
    S["series"] = S["series"][-240:]


def platform_totals(S):
    accts = S["accounts"].values()
    return {"outstanding": r2(sum(secured_debt(A) for A in accts)), "collateral": r2(sum(coll_value(S, A) for A in accts)),
            "tasks_running": sum(1 for A in accts for t in A["tasks"] if t["status"] == "running"),
            "health": {h: sum(1 for A in accts if secured_debt(A) > 0 and health(S, A) == h) for h in ("safe", "warn", "danger")},
            "accounts": len(S["accounts"])}


# ---------------------------------------------------------------- 演示里的其他用户（给面板用）
def sim_seed(S, n=10):
    rnd = random.Random(7)
    for i, (nm, task) in enumerate(SIM_NAMES[:n]):
        k = f"sim{i}"
        if k in S["accounts"]: continue
        tight = i in (3, 7)  # 两个抵押很少、借得满的账户，用来演示币价下跌时的提醒和结清
        A = new_account(nm if nm.endswith("Agent") else nm + " Agent", "sim", {"ETH": 0.07 if tight else rnd.choice([0.5, 1, 2, 3]), "BTC": 0 if tight else rnd.choice([0, 0, 0.02, 0.05]),
                                              "USDC": 0 if tight else rnd.choice([50, 100, 300])})
        S["accounts"][k] = A
        a = "BTC" if A["wallet"]["BTC"] else "ETH"; deposit(S, k, a, A["wallet"][a])
        A["auto_topup"]["on"] = True; A["auto_topup"]["max_per_day"] = rnd.choice([20, 40, 80])
        A["model_balance"] = rnd.choice([2, 4, 6])
        if tight: draw(S, k, r2(available(S, A) * 0.92), task, auto=True)  # 一开始就借得比较满
        A["tasks"].append({"name": task, "total": rnd.randint(40, 120), "done": 0, "cost": rnd.choice([0.4, 0.8, 1.2]), "status": "running", "saved": False})
    snapshot(S)


def sim_tick(S):
    """面板演示：每一跳 = 2 小时。其他用户的 Agent 跑任务，额度用完时自动续上。"""
    rnd = random.Random()
    for k, A in S["accounts"].items():
        if A["kind"] != "sim": continue
        # 主人的日常：快到期的借款多数会转 USDC 进来按时还（少数拖到到期，用抵押结清）；抵押少了会补一些
        ls = open_loans(A)
        if ls and min(l["due"] for l in ls) - S["day"] < 2 and rnd.random() < 0.08:
            A["wallet"]["USDC"] += sum(owed(l) for l in ls) + 0.01; repay(S, k, "all")
        if not open_loans(A) and available(S, A) < 15 and rnd.random() < 0.25:
            q = rnd.choice([0.3, 0.5, 1.0]); A["wallet"]["ETH"] += q; deposit(S, k, "ETH", q)
            emit(S, k, "topup_coll", f"主人补了 {q:g} ETH 抵押，额度恢复")
        t = next((x for x in A["tasks"] if x["status"] == "running"), None)
        if not t:
            nm, task = SIM_NAMES[int(k[3:]) % len(SIM_NAMES)]
            t = {"name": task, "total": rnd.randint(40, 120), "done": 0, "cost": rnd.choice([0.4, 0.8, 1.2]), "status": "running", "saved": False}
            A["tasks"].append(t); A["tasks"] = A["tasks"][-6:]
        for _ in range(rnd.randint(1, 4)):
            if t["done"] >= t["total"]: break
            if A["model_balance"] < t["cost"]:
                au = A["auto_topup"]
                if au["day"] != int(S["day"]): au["day"], au["used_today"] = int(S["day"]), 0.0
                amt = r2(min(rnd.choice([10, 15, 20, 30]), au["max_per_day"] - au["used_today"], available(S, A)))
                if amt >= t["cost"]:
                    draw(S, k, amt, t["name"], auto=True); au["used_today"] += amt
                    if not t["saved"]: t["saved"] = True; S["platform"]["tasks_saved"] += 1
                else:
                    if t["status"] != "paused": emit(S, k, "paused", f"「{t['name']}」额度用完，" + ("今天自动续额度已到上限，" if available(S, A) >= t["cost"] else "可借额度也用完了，") + "停下了")
                    t["status"] = "paused"; break
            A["model_balance"] -= t["cost"]; t["done"] += 1
        if t["done"] >= t["total"] and t["status"] == "running":
            t["status"] = "done"; S["platform"]["tasks_done"] += 1
            emit(S, k, "done", f"「{t['name']}」完成" + ("，中途自动续了额度" if t["saved"] else ""))
            if open_loans(A) and rnd.random() < 0.5 and A["wallet"]["USDC"] > 0:
                try: repay(S, k, min(A["wallet"]["USDC"], sum(owed(l) for l in open_loans(A))))
                except Refuse: pass
        if t["status"] == "paused" and available(S, A) > 5: t["status"] = "running"
        if t["status"] == "running" and not t.get("warned"):
            w = runway(S, A, t)
            if w["state"] == "short" and w["stops_in_hours"] <= P["runway_warn_hours"]:
                t["warned"] = True; S["platform"]["warned"] += 1
                emit(S, k, "runway", f"「{t['name']}」" + ("额度不够了，会停在" if w["stops_in"] == "现在" else f"预计{w['stops_in']}后停在") + f"第 {w['stops_at_step']} 步（{w['reason']}），还差约 {money(w['still_short_usd'])}")
                # 演示：多数主人收到预警后，提前把每天上限调高；可借额度本身不够的，调上限也没用
                if "上限" in w["reason"] and rnd.random() < 0.7:
                    A["auto_topup"]["max_per_day"] = r2(A["auto_topup"]["max_per_day"] + w["still_short_usd"])
                    if runway(S, A, t)["state"] != "short":
                        S["platform"]["prearranged"] += 1
                        emit(S, k, "rule", f"主人收到预警，提前把每天上限调到 {money(A['auto_topup']['max_per_day'])}：任务不会停")
    advance(S, 1 / 12)


def sim_loop():
    while True:
        time.sleep(1.0)
        try:
            with tx() as S:
                if S["sim"].get("running"):
                    for _ in range(int(S["sim"].get("speed", 1))): sim_tick(S)
        except Exception as e:
            print("sim error:", e, file=sys.stderr)



# ---------------------------------------------------------------- 真实数据（给「流程可视化」用）
# 来源：①对话连接器 aibank-live 的签名请求（requests.json）；②开发者平台 Demo 上报的操作（正式环境的真实交易、沙盒里的每一步）；
#      ③按钱包地址读 Arbitrum 主网上的余额和 Aave、Morpho 仓位；交易状态按链上回执核对。全部只读。
LIVE_REQ = os.path.join(HERE, "..", "词元贷_真实接入", "对话连接器", "requests.json")
INGEST_F = os.path.join(DATA, "live_events.json")
CHAIN_RPC = {42161: os.environ.get("AIBANK_RPC", "https://arb1.arbitrum.io/rpc"), 8453: "https://mainnet.base.org", 10: "https://mainnet.optimism.io"}
ARB = {"usdc": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831", "weth": "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1", "ausdc": "0x724dc807b04555b71ed48a6896b6F41593b8C637",
       "aweth": "0xe50fA9b3c56FfB159cB0FCA61F5c9D750e8128c8", "vdebt": "0xf611aEb5013fD2c0511c9CD55c7dc5C1140741A6", "morpho": "0x6c247b1F6182318877311737BaC0844bAa518F5e"}
MORPHO_MID = "0xca83d02be579485cc10945c9597a6141e772f1cf0e0aa28d09a327b6cbd8642c"
VAULTS = [("Gauntlet USDC Prime", "0x7c574174DA4b2be3f705c6244B4BfA0815a8B3Ed"), ("Gauntlet USDC Core", "0x7e97fa6893871A2751B5fE961978DCCb2c201E65")]
OK_ORIGINS = {"http://localhost:8842", "http://127.0.0.1:8842", "http://localhost:8790", "http://127.0.0.1:8790"}
LIVE = {"snapshot": None, "receipts": {}, "updated": 0, "error": None}
_ilock = threading.Lock()


def _rpc(method, params, chain=42161):
    import urllib.request
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(CHAIN_RPC[chain], body, {"Content-Type": "application/json", "User-Agent": "aibank-live/0.2"})
    r = json.loads(urllib.request.urlopen(req, timeout=15).read())
    if "error" in r: raise RuntimeError(r["error"].get("message"))
    return r["result"]


def _enc(sel, *a): return sel + "".join((x[2:].lower() if isinstance(x, str) else format(int(x), "x")).rjust(64, "0") for x in a)
def _w(h, i=0): return int(h[2 + i * 64: 2 + (i + 1) * 64], 16)
def _call(to, data): return _rpc("eth_call", [{"to": to, "data": data}, "latest"])


def read_requests():
    try:
        with open(LIVE_REQ, encoding="utf-8") as f: d = json.load(f)
    except Exception: return {"requests": [], "me": None}
    rs = sorted(d.get("requests", {}).values(), key=lambda r: r.get("created", 0), reverse=True)[:30]
    me = d.get("me") or next((r.get("address") for r in rs if r.get("address")), None)
    return {"requests": [{k: r.get(k) for k in ("id", "action", "summary", "why", "status", "txs", "created", "usd", "confirm", "params", "signer", "address")} for r in rs], "me": me}


def read_agent():
    try:
        with open(os.path.join(os.path.dirname(LIVE_REQ), "agent.json"), encoding="utf-8") as f: a = json.load(f)
        return {"address": a.get("address"), "main": a.get("main")}
    except Exception: return None


def read_ingest():
    try:
        with open(INGEST_F, encoding="utf-8") as f: return json.load(f)
    except Exception: return []


def add_ingest(ev):
    with _ilock:
        evs = read_ingest(); evs.append(ev); evs = evs[-300:]
        os.makedirs(DATA, exist_ok=True); tmp = INGEST_F + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f: json.dump(evs, f, ensure_ascii=False)
        os.replace(tmp, INGEST_F)


def live_address():
    for e in reversed(read_ingest()):
        if e.get("address"): return e["address"]
    return read_requests().get("me")


def snapshot_chain(me):
    b = lambda t: _w(_call(t, _enc("0x70a08231", me)))
    pos = _call(ARB["morpho"], _enc("0x93c52062", MORPHO_MID, me)); mk = _call(ARB["morpho"], _enc("0x5c60e39a", MORPHO_MID))
    bs, tba, tbs = _w(pos, 1), _w(mk, 2), _w(mk, 3)
    vaults = []
    for nm, a in VAULTS:
        sh = b(a); vaults.append({"name": nm, "usdc": (_w(_call(a, _enc("0x07a2d13a", sh))) / 1e6) if sh else 0.0})
    return {"address": me, "eth": int(_rpc("eth_getBalance", [me, "latest"]), 16) / 1e18, "usdc": b(ARB["usdc"]) / 1e6, "weth": b(ARB["weth"]) / 1e18,
            "aave": {"deposit_usdc": b(ARB["ausdc"]) / 1e6, "collateral_weth": b(ARB["aweth"]) / 1e18, "debt_usdc": b(ARB["vdebt"]) / 1e6},
            "morpho": {"collateral_weth": _w(pos, 2) / 1e18, "debt_usdc": (-(-bs * (tba + 1) // (tbs + 10 ** 6)) / 1e6) if bs else 0.0, "vaults": vaults},
            "t": time.time()}


def live_loop():
    while True:
        try:
            me = live_address()
            if me: LIVE["snapshot"] = snapshot_chain(me)
            hashes = []
            for r in read_requests()["requests"]:
                for t in r.get("txs") or []: hashes.append((t["hash"], int(t.get("chain") or 42161)))
            for e in read_ingest():
                if e.get("hash"): hashes.append((e["hash"], int(e.get("chain") or 42161)))
            for h, ch in hashes[-60:]:
                if LIVE["receipts"].get(h) in ("成功", "失败") or ch not in CHAIN_RPC: continue
                rc = _rpc("eth_getTransactionReceipt", [h], ch)
                LIVE["receipts"][h] = "未上链" if not rc else ("成功" if rc["status"] == "0x1" else "失败")
            LIVE["updated"], LIVE["error"] = time.time(), None
        except Exception as e:
            LIVE["error"] = str(e)[:120]
        time.sleep(8)


# ---------------------------------------------------------------- MCP 工具
NUM, STR = {"type": "number"}, {"type": "string"}
TOOLS = [
    ("aibank_status", "查看 AI Bank 账户：ETH/BTC/USDC 抵押、可借的模型额度、欠款、模型账户余额、自动续额度设置、风险。演示数据。", {}, [], True),
    ("aibank_runway", "只看不借：按任务的消耗算模型额度还能撑多久、在第几步用完、自动续额度能不能接上、会不会停、差多少，以及现在把这笔借好要花多少。"
                      "不填参数就看正在跑的任务；填 steps 和 cost_per_step_usd 就预测一个还没开始的任务。跑长任务前先用它。",
     {"task": STR, "steps": NUM, "cost_per_step_usd": NUM}, [], True),
    ("aibank_quote", "问条件，不借钱：存多少抵押能借多少、借一笔要多少服务费和利息。", {"amount_usd": NUM, "collateral_asset": STR, "collateral_amount": NUM}, [], True),
    ("aibank_deposit_collateral", "把钱包里的加密资产存进来当抵押（ETH、BTC、USDC），增加可借额度。演示钱包，不动真钱。", {"asset": STR, "amount": NUM}, ["asset", "amount"], False),
    ("aibank_draw", "借一笔模型额度，充进用户自己的模型账户。收 1% 服务费，年化 10% 按天计息，30 天内还；到期加 3 天宽限没还，按划扣授权从抵押里扣。", {"amount_usd": NUM, "task": STR}, ["amount_usd"], False),
    ("aibank_set_auto_topup", "打开或关闭自动续额度：任务跑到一半额度用完时自动借一笔，每天不超过上限。", {"on": {"type": "boolean"}, "max_per_day_usd": NUM}, ["on"], False),
    ("aibank_run_task", "（演示）模拟 Agent 跑一个任务：每一步花一点模型额度，额度用完时按设置自动续上或停下。", {"task": STR, "steps": NUM, "cost_per_step_usd": NUM}, ["task"], False),
    ("aibank_repay", "用钱包里的 USDC 还款。amount_usd 不填就是全部还清。", {"amount_usd": NUM}, [], False),
    ("aibank_repay_with_collateral", "用 ETH/BTC/USDC 抵押还款：按现价卖出等值的抵押结清欠款，剩下的抵押还在名下。", {}, [], False),
    ("aibank_withdraw_collateral", "取回抵押。有欠款时，取出后借款不能超过能借上限。", {"asset": STR, "amount": NUM}, ["asset", "amount"], False),
]


def call_tool(name, args, key="you"):
    args = args or {}
    with tx() as S:
        if key not in S["accounts"]: S["accounts"][key] = new_account("你的账户")
        if name == "aibank_status": return {"ok": True, **acct_view(S, key), "rules": {"能借多少": "抵押市值 × 底层协议最高借款比例 × 80%（ETH 64%、BTC 58.4%、USDC 60%）", "提醒补抵押": "借款到抵押的 72%（ETH）", "提前结清": "碰到底层清算线（ETH 83%），用抵押结清并多扣 5%", "年化": "10%，按天计", "服务费": "1%/笔", "借期": "30 天，宽限 3 天", "到期没还": "按划扣授权从抵押里扣"}}
        if name == "aibank_runway":
            A = S["accounts"][key]; nm = args.get("task") or ""
            t = next((x for x in A["tasks"] if x["name"] == nm and x["status"] != "done"), None) if nm else None
            if not t and args.get("steps"):
                st, c = int(args["steps"]), float(args.get("cost_per_step_usd", 1.5))
                if st <= 0 or st > 200 or c <= 0: raise Refuse("amount_invalid", "步数 1–200，每步花费要大于 0")
                t = {"name": nm or "计划中的任务", "total": st, "done": 0, "cost": c, "status": "planned"}
            return {"ok": True, **runway(S, A, t)}
        if name == "aibank_quote":
            A = S["accounts"][key]; extra = 0.0
            if args.get("collateral_asset") and args.get("collateral_amount"):
                ca = str(args["collateral_asset"]).upper()
                extra = float(args["collateral_amount"]) * S["prices"].get(ca, 0) * LTV.get(ca, 0) * P["safety"]
            amt = float(args.get("amount_usd") or 0)
            return {"ok": True, "available_now_usd": available(S, A), "available_after_deposit_usd": r2(available(S, A) + extra / (1 + P["draw_fee"])),
                    "if_borrow": None if not amt else quote_for(S, A, amt)}
        if name == "aibank_deposit_collateral": r = deposit(S, key, args["asset"], args["amount"])
        elif name == "aibank_withdraw_collateral": r = withdraw(S, key, args["asset"], args["amount"])
        elif name == "aibank_draw": r = draw(S, key, args["amount_usd"], args.get("task", ""))
        elif name == "aibank_set_auto_topup": r = set_auto(S, key, args["on"], args.get("max_per_day_usd"))
        elif name == "aibank_run_task": r = run_task(S, key, args["task"], args.get("steps", 10), args.get("cost_per_step_usd", 1.5))
        elif name == "aibank_repay": r = repay(S, key, args.get("amount_usd", "all"))
        elif name == "aibank_repay_with_collateral": r = settle_with_collateral(S, key, "user")
        else: raise Refuse("unknown_tool", f"没有这个工具：{name}")
        snapshot(S)
        return {"ok": True, **r}


INSTRUCTIONS = ("AI Bank（演示）——给 Agent 的授信层：用户抵押 ETH/BTC/USDC 拿授信额度（按底层协议最高借款比例的 80% 借，ETH 是市值的 64%），Agent 跑任务时模型额度用完就借一笔，充进用户自己的模型账户，任务不中断。"
                "全部是演示数据，不动真钱。跑长任务前先用 aibank_runway 看额度还能撑多久、会不会停；会停就在额度用完之前把条件告诉用户（借多少、服务费、利息），而不是等任务停了再说。"
                "借款前先用 aibank_status 或 aibank_quote 把条件告诉用户；借钱、存抵押、用抵押还款都要用户明确同意后再做。")


def mcp_handle(msg, key="you"):
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None: return None  # 通知，不回
    def ok(res): return {"jsonrpc": "2.0", "id": mid, "result": res}
    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "aibank-model-credit", "version": "0.1.0"}, "instructions": INSTRUCTIONS})
    if method == "ping": return ok({})
    if method == "tools/list":
        return ok({"tools": [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, "required": req, "additionalProperties": False},
                              "annotations": {"readOnlyHint": ro, "destructiveHint": not ro, "openWorldHint": False}} for n, d, p, req, ro in TOOLS]})
    if method == "tools/call":
        try:
            res = call_tool(params.get("name"), params.get("arguments"), key); err = False
        except Refuse as e:
            res = {"ok": False, "error": {"code": e.code, "message": e.msg, "hint": e.hint, **e.extra}}; err = True
        except (KeyError, ValueError, TypeError) as e:
            res = {"ok": False, "error": {"code": "bad_arguments", "message": f"参数不对：{e}"}}; err = True
        return ok({"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}], "structuredContent": res, "isError": err})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def run_stdio():
    for line in sys.stdin:
        line = line.strip()
        if not line: continue
        try: msg = json.loads(line)
        except Exception: continue
        msgs = msg if isinstance(msg, list) else [msg]
        out = [r for r in (mcp_handle(m) for m in msgs) if r]
        if out:
            sys.stdout.write(json.dumps(out if isinstance(msg, list) else out[0], ensure_ascii=False) + "\n"); sys.stdout.flush()


# ---------------------------------------------------------------- 网页面板 + HTTP MCP
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            with open(os.path.join(HERE, "dashboard.html"), "rb") as f: return self.send(200, f.read(), "text/html; charset=utf-8")
        if p == "/api/state":
            with tx(write=False) as S:
                return self.send(200, {"day": S["day"], "prices": S["prices"], "platform": S["platform"], "totals": platform_totals(S),
                                       "series": S["series"][-120:], "events": S["events"][-60:], "sim": S["sim"], "you": acct_view(S, "you"),
                                       "accounts": [{"key": k, "name": A["name"], "kind": A["kind"], "health": health(S, A), "ltv": round(ltv(S, A) * 100, 1),
                                                     "owed": r2(secured_debt(A)), "collateral": r2(coll_value(S, A)), "model": r2(A["model_balance"]),
                                                     "rw": runway_lane(S, A),
                                                     "task": next(({"name": t["name"], "done": t["done"], "total": t["total"], "status": t["status"]} for t in reversed(A["tasks"])), None)}
                                                    for k, A in S["accounts"].items()], "rules": P})
        if p == "/api/live":
            return self.send(200, {**read_requests(), "agent": read_agent(), "ingest": read_ingest()[-120:], "snapshot": LIVE["snapshot"], "receipts": LIVE["receipts"],
                                   "updated": LIVE["updated"], "error": LIVE["error"]})
        if p == "/mcp": return self.send(405, {"error": "use POST"}, extra={"Allow": "POST"})
        self.send(404, {"error": "not found"})

    def do_OPTIONS(self):
        o = self.headers.get("Origin")
        self.send(204, b"", "text/plain", extra={"Access-Control-Allow-Origin": o, "Access-Control-Allow-Methods": "POST", "Access-Control-Allow-Headers": "Content-Type"} if o in OK_ORIGINS else {})

    def do_POST(self):
        p = self.path.split("?")[0]
        n = int(self.headers.get("Content-Length") or 0)
        if n > 20000: return self.send(413, {"error": "too big"})
        try: body = json.loads(self.rfile.read(n) or b"{}")
        except Exception: return self.send(400, {"error": "bad json"})
        if p == "/api/ingest":  # 开发者平台 Demo 上报：只收本机页面发来的，字段逐个清洗
            o = self.headers.get("Origin")
            if o and o not in OK_ORIGINS: return self.send(403, {"error": "origin"})
            ev = {"t": time.time(), "src": "web", "mode": "live" if body.get("mode") == "live" else "test",
                  "kind": str(body.get("kind", "event"))[:20], "label": str(body.get("label", ""))[:120], "status": str(body.get("status", ""))[:12],
                  "why": str(body.get("why", ""))[:240], "proto": str(body.get("proto", ""))[:40], "type": str(body.get("type", ""))[:40]}
            h = str(body.get("hash", ""))
            if len(h) == 66 and h.startswith("0x"): ev["hash"] = h
            a = str(body.get("address", ""))
            if len(a) == 42 and a.startswith("0x"): ev["address"] = a
            add_ingest(ev)
            return self.send(200, {"ok": True}, extra={"Access-Control-Allow-Origin": o} if o in OK_ORIGINS else {})
        if p == "/mcp":
            msgs = body if isinstance(body, list) else [body]
            out = [r for r in (mcp_handle(m) for m in msgs) if r]
            if not out: return self.send(202, b"", "text/plain")
            return self.send(200, out if isinstance(body, list) else out[0], extra={"Mcp-Session-Id": "aibank-demo"})
        if p == "/api/demo":
            act = body.get("action")
            with tx() as S:
                if act == "play": sim_seed(S); S["sim"]["running"] = True; emit(S, "platform", "sim", "开始演示：10 个 Agent 在跑任务")
                elif act == "pause": S["sim"]["running"] = False
                elif act == "speed": S["sim"]["speed"] = max(1, min(6, int(body.get("value", 1))))
                elif act == "shock": shock(S, body.get("asset", "ETH"), float(body.get("pct", -30)))
                elif act == "recover": shock(S, "ETH", (BASE_PRICES["ETH"] / S["prices"]["ETH"] - 1) * 100); shock(S, "BTC", (BASE_PRICES["BTC"] / S["prices"]["BTC"] - 1) * 100)
                elif act == "advance": advance(S, float(body.get("days", 30)))
                elif act == "reset":
                    S.clear(); S.update(fresh_state()); snapshot(S)
                elif act == "clear_web":
                    with _ilock:
                        with open(INGEST_F, "w", encoding="utf-8") as f: json.dump([], f)
                else: return self.send(400, {"error": "unknown action"})
            return self.send(200, {"ok": True})
        if p == "/api/tool":  # 面板上「你的账户」的按钮，走和 MCP 同一套工具
            try: return self.send(200, call_tool(body.get("name"), body.get("arguments") or {}))
            except Refuse as e: return self.send(200, {"ok": False, "error": {"code": e.code, "message": e.msg, "hint": e.hint}})
        self.send(404, {"error": "not found"})


def selftest():
    import tempfile
    global STATE_F, LOCK_F
    d = tempfile.mkdtemp(); STATE_F, LOCK_F = os.path.join(d, "s.json"), os.path.join(d, "s.lock")
    n = [0, 0]
    def ok(c, m):
        n[0] += 1
        if not c: n[1] += 1; print("FAIL:", m)
    def T(name, **a):
        r = mcp_handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": a}})
        return r["result"]["structuredContent"]
    def reset():
        with tx() as S: S.clear(); S.update(fresh_state())
    r = mcp_handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}); ok(r["result"]["serverInfo"]["name"] == "aibank-model-credit", "init")
    tools = mcp_handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
    ok(len(tools) == len(TOOLS) and not any("stake" in t["name"] for t in tools), "list, no platform token tool")
    ok(mcp_handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None, "notification no reply")
    s = T("aibank_status"); ok(s["credit"]["available_usd"] == 0 and s["model_account_balance_usd"] == 3 and "AIB" not in s["wallet"], "fresh, no AIB in wallet")
    ok(T("aibank_draw", amount_usd=10)["error"]["code"] == "credit_insufficient", "no credit")
    ok(T("aibank_runway")["state"] == "idle", "runway idle")
    w = T("aibank_runway", steps=10, cost_per_step_usd=1.5)
    ok(w["state"] == "short" and w["stops_at_step"] == 3 and w["lasts"] == "约 4 分钟" and w["reason"] == "没开自动续额度" and w["gap_now_usd"] == 12
       and w["fixes"][0]["tool"] == "aibank_deposit_collateral", "runway planned short: %s" % w.get("message"))
    ok("0.011 ETH" in w["fixes"][0]["do"], "suggest ETH by 64%%: %s" % w["fixes"][0]["do"])  # 12 × 1.01 / (1705 × 0.64) = 0.0111
    r = T("aibank_run_task", task="写报告", steps=10, cost_per_step_usd=1.5); ok(r["status"] == "paused" and r["progress"] == "2/10", "paused " + str(r.get("progress")))
    ok(r["forecast_before_start"]["stops_at_step"] == 3, "forecast matches actual stop")
    # 额度 = 市值 × 最高借款比例 × 80%
    T("aibank_deposit_collateral", asset="ETH", amount=1); s = T("aibank_status")
    ok(s["credit"]["secured_limit_usd"] == 1091.2 and abs(s["credit"]["available_usd"] - 1091.2 / 1.01) < 0.01, "ETH 64%%: %s" % s["credit"]["secured_limit_usd"])
    q = T("aibank_quote", collateral_asset="BTC", collateral_amount=0.01); ok(abs(q["available_after_deposit_usd"] - q["available_now_usd"] - 98000 * 0.01 * 0.73 * 0.8 / 1.01) < 0.02, "BTC 58.4%")
    ok(T("aibank_deposit_collateral", asset="DOGE", amount=1)["error"]["code"] == "asset_not_allowed", "asset")
    ok(T("aibank_deposit_collateral", asset="ETH", amount=5)["error"]["code"] == "not_enough", "wallet")
    r = T("aibank_draw", amount_usd=80, task="写报告"); ok(r["fee_usd"] == 0.8 and r["amount_usd"] == 80 and "划扣授权" in r["message"], "draw 80, fee 1%%")
    r = T("aibank_run_task", task="写报告"); ok(r["status"] == "done", "resume done")
    T("aibank_set_auto_topup", on=True, max_per_day_usd=20)
    w = T("aibank_runway", task="长任务", steps=120, cost_per_step_usd=1)
    r = T("aibank_run_task", task="长任务", steps=120, cost_per_step_usd=1); ok(r["status"] == "paused" and len(r["log"]) >= 1, "auto cap per day: %s %s" % (r["status"], r.get("progress")))
    ok(w["state"] == "short" and "上限" in w["reason"] and w["stops_at_step"] == r["forecast_before_start"]["stops_at_step"] == int(r["progress"].split("/")[0]) + 1, "runway predicts cap stop: %s %s" % (w.get("stops_at_step"), r.get("progress")))
    ok(any(f.get("max_per_day_usd") for f in w["fixes"]), "fix suggests raising cap")
    with tx() as S: ok(sum(1 for e in S["events"] if e["kind"] == "runway") == 2, "runway warned once per task")
    with tx() as S: advance(S, 1)
    r = T("aibank_run_task", task="长任务"); ok(r["status"] in ("done", "paused"), "next day continues")
    s = T("aibank_status"); ok(s["credit"]["secured_owed_usd"] > 30, "interest accrued")
    ok(T("aibank_withdraw_collateral", asset="ETH", amount=1)["error"]["code"] == "would_be_undercollateralized", "withdraw blocked")
    ok(T("aibank_unknown")["error"]["code"] == "unknown_tool", "unknown tool")
    ok(T("aibank_stake_token", amount=100)["error"]["code"] == "unknown_tool", "platform token removed")
    r = T("aibank_repay", amount_usd=10); ok(r["ok"] and r["paid_usd"] == 10, "partial repay")
    with tx() as S: S["accounts"]["you"]["wallet"]["USDC"] = 5.0
    ok(T("aibank_repay")["error"]["code"] == "not_enough_usdc", "repay all with too little USDC")
    r = T("aibank_repay_with_collateral"); ok(r["status"] == "settled" and not r["open_loans"], "settle")
    r = T("aibank_withdraw_collateral", asset="ETH", amount=0.5); ok(r["ok"], "withdraw after settle")
    # 价格下跌：72% 提醒，碰到清算线 83% 提前结清
    reset(); T("aibank_deposit_collateral", asset="ETH", amount=1); T("aibank_draw", amount_usd=900)
    with tx() as S: shock(S, "ETH", -30); w = [e for e in S["events"] if e["kind"] == "warn"]; h = health(S, S["accounts"]["you"])
    ok(len(w) == 1 and h == "warn" and open_loans(S["accounts"]["you"]), "warn between 72%% and 83%%")
    with tx() as S: shock(S, "ETH", -12); L = [e for e in S["events"] if e["kind"] == "liquidation"]
    ok(len(L) == 1 and not open_loans(S["accounts"]["you"]), "settled at 83%% liquidation line")
    # 到期：宽限期内不动，过了宽限按划扣授权用抵押结清
    reset(); T("aibank_deposit_collateral", asset="ETH", amount=1); T("aibank_draw", amount_usd=100)
    with tx() as S: advance(S, 32); ok(open_loans(S["accounts"]["you"]), "grace still open")
    with tx() as S: advance(S, 2); ok(not open_loans(S["accounts"]["you"]) and any(e["kind"] == "settle" for e in S["events"]), "auto settle after grace")
    # 还能撑多久：安排好了 / 够用
    reset(); T("aibank_deposit_collateral", asset="ETH", amount=1); T("aibank_set_auto_topup", on=True, max_per_day_usd=100)
    w = T("aibank_runway", steps=20, cost_per_step_usd=1)
    ok(w["state"] == "arranged" and w["runs_out_at_step"] == 4 and w["will_auto_borrow_usd"] == 17 and w["quote"]["fee_usd"] == 0.17, "runway arranged: %s" % w.get("message"))
    ok(T("aibank_runway", steps=2, cost_per_step_usd=1)["state"] == "enough", "runway enough")
    ok(T("aibank_runway", steps=0)["state"] == "idle" and T("aibank_runway", steps=500, cost_per_step_usd=1)["error"]["code"] == "amount_invalid", "runway args")
    r = T("aibank_run_task", task="安排好的", steps=20, cost_per_step_usd=1); ok(r["status"] == "done", "arranged task finishes")
    # 演示脚本里的那一段：存 0.5 ETH，60 步 × 1.5，自动续额度每天 100
    reset(); T("aibank_deposit_collateral", asset="ETH", amount=0.5); T("aibank_set_auto_topup", on=True, max_per_day_usd=100)
    r = T("aibank_run_task", task="把仓库迁到 TypeScript", steps=60, cost_per_step_usd=1.5)
    ok(r["status"] == "done" and abs(r["credit"]["secured_owed_usd"] - 87.87) < 0.01, "demo script numbers: %s" % r["credit"]["secured_owed_usd"])
    # 旧数据（带平台币、v1）直接换成新的
    with tx() as S: S["v"] = 1; S["accounts"]["you"]["staked"] = 500
    s = T("aibank_status"); ok(s["ok"] and s["credit"]["secured_owed_usd"] == 0 and "staked_AIB" not in s, "old v1 state replaced")
    # 面板模拟：跑很久也一直有任务在跑（主人会按时还、会补抵押）
    with tx() as S:
        S.clear(); S.update(fresh_state()); sim_seed(S)
        for _ in range(60): sim_tick(S)
        tot = platform_totals(S); ok(S["platform"]["tasks_saved"] > 0 and tot["outstanding"] > 0 and S["platform"]["fees"] > 0, "sim runs: %s" % S["platform"])
        for _ in range(3000): sim_tick(S)   # 约 250 天
        tot = platform_totals(S)
        ok(tot["tasks_running"] >= 4, "still running after ~250 days: %s running, day %.0f" % (tot["tasks_running"], S["day"]))
        ok(S["platform"]["tasks_done"] > 100, "many done: %s" % S["platform"])
        bad = [A for A in S["accounts"].values() if any(v < -1e-9 for v in list(A["wallet"].values()) + list(A["collateral"].values())) or A["model_balance"] < -1e-9]
        ok(not bad, "no negative balances")
        lanes = [runway_lane(S, A) for A in S["accounts"].values()]
        ok(all(l is None or l["state"] in ("enough", "arranged", "short") for l in lanes), "runway lanes")
        ok(S["platform"]["warned"] >= S["platform"]["prearranged"] >= 0, "warn counters: %s" % S["platform"])
    print(("FAILED %d / %d" % (n[1], n[0])) if n[1] else ("ALL PASS %d checks" % n[0]))
    sys.exit(1 if n[1] else 0)


def main():
    if "--selftest" in sys.argv: return selftest()
    if "--stdio" in sys.argv: return run_stdio()
    with tx() as S:
        if not S["series"]: snapshot(S)
    threading.Thread(target=sim_loop, daemon=True).start()
    threading.Thread(target=live_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    print(f"AI Bank 演示已启动：面板 http://localhost:{PORT}  ·  MCP http://localhost:{PORT}/mcp", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
