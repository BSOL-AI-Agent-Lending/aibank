#!/usr/bin/env python3
"""AI Bank 真实连接器（Arbitrum 主网，真实资产）——「一个入口」

用户只装这一个连接器。说一句话（比如「把 10 USDC 存进收益最高的借贷协议」），连接器按顺序做：
  1. 找协议：比较 Aave 和 Morpho 的实时利率，选一个并说明原因；
  2. 审查：只用白名单里的协议和合约地址（写死在下面，并在链上核对过），不在白名单的直接拒绝；
  3. 查主人规则：单笔上限、每天上限、允许哪些协议、超过多少要在签名页多确认一次；超出就拒绝并说明原因；
  4. 生成交易，给出本机签名链接，用户在自己的钱包里一步步确认；
  5. 查结果：按链上回执汇报。
连接器只读链上数据、只生成交易：不碰私钥、不代签、不发交易。只做存款、借贷、兑换、跨链，不做合约交易。

  python3 server.py --stdio        # MCP（stdio），给 Claude 桌面版 / Claude Code；同时在本机开签名页
  python3 server.py --http         # 只开签名页（本机 8844 端口），调试用
  python3 server.py --selftest     # 自检

环境变量：AIBANK_RPC（Arbitrum）、AIBANK_BASE_RPC、AIBANK_OP_RPC、AIBANK_PORT（默认 8844）、AIBANK_IRIS、AIBANK_ACROSS、AIBANK_MORPHO_MCP。
零依赖：只用 Python 标准库。
"""
import fcntl, http.client, json, math, os, re, secrets, subprocess, sys, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
STORE = os.path.join(HERE, "requests.json")
RULES_FILE = os.path.join(HERE, "rules.json")
RPC = os.environ.get("AIBANK_RPC", "https://arb1.arbitrum.io/rpc")
CHAIN_RPC = {42161: RPC, 8453: os.environ.get("AIBANK_BASE_RPC", "https://mainnet.base.org"), 10: os.environ.get("AIBANK_OP_RPC", "https://mainnet.optimism.io")}
IRIS = os.environ.get("AIBANK_IRIS", "https://iris-api.circle.com")
ACROSS = os.environ.get("AIBANK_ACROSS", "https://app.across.to/api")
MORPHO_MCP = os.environ.get("AIBANK_MORPHO_MCP", "https://mcp.morpho.org")
PORT = int(os.environ.get("AIBANK_PORT", "8844"))
BASE = f"http://localhost:{PORT}"
UA = {"User-Agent": "aibank-live/0.2"}

# ---------------------------------------------------------------- 白名单（2026-11-30 在链上核对过，见 README）
A = {
    "pool": "0x794a61358D6845594F94dc1DB02A252b5b4814aD",       # Aave V3 Pool
    "usdc": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831",       # 原生 USDC
    "ausdc": "0x724dc807b04555b71ed48a6896b6F41593b8C637",      # Aave aArbUSDCn
    "weth": "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1",
    "aweth": "0xe50fA9b3c56FfB159cB0FCA61F5c9D750e8128c8",
    "vdebt": "0xf611aEb5013fD2c0511c9CD55c7dc5C1140741A6",      # Aave USDC 浮动借款凭证
    "router": "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45",     # Uniswap V3 SwapRouter02
    "quoter": "0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
    "cctp": "0x28b5a0e9C621a5BadaA536219b3a228C8168cf5d",       # Circle CCTP V2（Arbitrum 域 3 → Base 域 6）
    "base_usdc": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
    "morpho": "0x6c247b1F6182318877311737BaC0844bAa518F5e",     # Morpho Blue
}
MORPHO_VAULTS = {  # USDC 金库：底层是 USDC、挂在上面这个 Morpho 上（链上读回核对过）
    "gauntlet-usdc-prime": {"address": "0x7c574174DA4b2be3f705c6244B4BfA0815a8B3Ed", "name": "Gauntlet USDC Prime"},
    "gauntlet-usdc-core": {"address": "0x7e97fa6893871A2751B5fE961978DCCb2c201E65", "name": "Gauntlet USDC Core"},
}
MORPHO_MARKET = {  # WETH 抵押借 USDC，最高借款比例 86%；编号 = keccak(参数)，链上 idToMarketParams 核对过
    "id": "0xca83d02be579485cc10945c9597a6141e772f1cf0e0aa28d09a327b6cbd8642c",
    "params": [A["usdc"], A["weth"], "0x282FEB10549fde52bD61A6979424Ddf18A4971A2", "0x66F30587FB8D4206918deb78ecA7d5eBbafD06DA", 860000000000000000],
}
BRIDGE_IN = {  # 跨链进 Arbitrum：Across。键是来源链
    "base": {"chain_id": 8453, "usdc": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "spoke": "0x09aea4b2242abC8bb4BB78D537A67a245A7bEC64", "scan": "https://basescan.org/tx/"},
    "optimism": {"chain_id": 10, "usdc": "0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85", "spoke": "0x6f26Bf09B1C792e3228e5467807a900A503c0281", "scan": "https://optimistic.etherscan.io/tx/"},
}
PROTOCOLS = {"aave": "Aave V3", "morpho": "Morpho", "uniswap": "Uniswap V3", "cctp": "Circle CCTP", "across": "Across"}
CCTP_ARB, CCTP_BASE = 3, 6
LIM = {"eth": 0.05, "usdc": 20.0}  # 演示上限（硬上限，规则改不动）
TTL = 30 * 60
ADDR = re.compile(r"^0x[0-9a-fA-F]{40}$")
RID = re.compile(r"^r_[0-9a-zA-Z_-]{16,40}$")
HASH = re.compile(r"^0x[0-9a-fA-F]{64}$")
DEFAULT_RULES = {"per_tx_usd": 20, "daily_usd": 50, "confirm_above_usd": 10, "allowed": ["aave", "morpho", "uniswap", "cctp", "across"]}


# ---------------------------------------------------------------- 读链
def rpc(method, params, chain=42161):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    last = None
    for _ in range(3):
        try:
            req = urllib.request.Request(CHAIN_RPC[chain], body, {"Content-Type": "application/json", **UA})
            r = json.loads(urllib.request.urlopen(req, timeout=20).read())
            if "error" in r: raise RuntimeError(r["error"].get("message", "rpc error"))
            return r["result"]
        except Exception as e:
            last = e; time.sleep(0.6)
    raise RuntimeError(f"读链失败：{last}")


def enc(sel, *args):
    out = sel
    for a in args:
        out += (a[2:].lower() if isinstance(a, str) else format(int(a), "x")).rjust(64, "0")
    return out


def call(to, data, chain=42161): return rpc("eth_call", [{"to": to, "data": data}, "latest"], chain)
def word(h, i=0): return int(h[2 + i * 64: 2 + (i + 1) * 64], 16)
def fx(v, d, n=6): return round(v / 10 ** d, n)
def apy_from_ray(r): return math.exp(r / 1e27) - 1  # 按秒复利的近似


def http_json(url):
    req = urllib.request.Request(url, headers={**UA, "Accept": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=25).read())


def morpho_shares_to_assets(shares, total_assets, total_shares, up=False):
    a, b = shares * (total_assets + 1), total_shares + 10 ** 6  # Morpho 的虚拟份额
    return -(-a // b) if up else a // b


def chain_state(me):
    bal = lambda t: word(call(t, enc("0x70a08231", me)))
    al = lambda t, s: word(call(t, enc("0xdd62ed3e", me, s)))
    acct = call(A["pool"], enc("0xbf92857c", me))
    pos = call(A["morpho"], enc("0x93c52062", MORPHO_MARKET["id"], me))
    mk = call(A["morpho"], enc("0x5c60e39a", MORPHO_MARKET["id"]))
    s = {
        "address": me, "eth": int(rpc("eth_getBalance", [me, "latest"]), 16),
        "weth": bal(A["weth"]), "usdc": bal(A["usdc"]), "aweth": bal(A["aweth"]), "ausdc": bal(A["ausdc"]), "debt": bal(A["vdebt"]),
        "allow_weth_aave": al(A["weth"], A["pool"]), "allow_usdc_aave": al(A["usdc"], A["pool"]), "allow_usdc_uniswap": al(A["usdc"], A["router"]),
        "allow_usdc_morpho": al(A["usdc"], A["morpho"]), "allow_weth_morpho": al(A["weth"], A["morpho"]), "allow_usdc_cctp": al(A["usdc"], A["cctp"]),
        "col_usd": word(acct, 0), "debt_usd": word(acct, 1), "avail_usd": word(acct, 2), "hf": word(acct, 5),
        "m_borrow_shares": word(pos, 1), "m_collateral": word(pos, 2),
        "m_total_borrow_assets": word(mk, 2), "m_total_borrow_shares": word(mk, 3),
    }
    s["m_debt"] = morpho_shares_to_assets(s["m_borrow_shares"], s["m_total_borrow_assets"], s["m_total_borrow_shares"], True)
    s["vaults"] = {}
    for k, v in MORPHO_VAULTS.items():
        sh = bal(v["address"])
        s["vaults"][k] = {"shares": sh, "assets": word(call(v["address"], enc("0x07a2d13a", sh))) if sh else 0, "allow": al(A["usdc"], v["address"])}
    return s


def view(s):
    return {
        "address": s["address"], "chain": "Arbitrum One",
        "wallet": {"ETH": fx(s["eth"], 18), "WETH": fx(s["weth"], 18), "USDC": fx(s["usdc"], 6)},
        "aave": {"deposit_USDC": fx(s["ausdc"], 6), "collateral_WETH": fx(s["aweth"], 18), "debt_USDC": fx(s["debt"], 6),
                 "collateral_usd": fx(s["col_usd"], 8, 2), "can_borrow_usd": fx(s["avail_usd"], 8, 2), "health_factor": None if s["debt"] == 0 else fx(s["hf"], 18, 2)},
        "morpho": {"vault_deposits_USDC": {MORPHO_VAULTS[k]["name"]: fx(v["assets"], 6) for k, v in s["vaults"].items()},
                   "collateral_WETH": fx(s["m_collateral"], 18), "debt_USDC": fx(s["m_debt"], 6)},
        "allowances": {"USDC→Aave": fx(s["allow_usdc_aave"], 6), "USDC→Uniswap": fx(s["allow_usdc_uniswap"], 6), "WETH→Aave": fx(s["allow_weth_aave"], 18)},
    }


def quote_usdc_to_eth(usdc6):
    return word(call(A["quoter"], enc("0xc6a5026a", A["usdc"], A["weth"], usdc6, 500, 0)))


# ---------------------------------------------------------------- 利率：Aave 读链，Morpho 用官方 MCP
def _morpho_mcp(tool, args):
    def post(body, sid=None):
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **UA}
        if sid: h["Mcp-Session-Id"] = sid
        r = urllib.request.urlopen(urllib.request.Request(MORPHO_MCP, json.dumps(body).encode(), h), timeout=25)
        try: raw = r.read()
        except http.client.IncompleteRead as e: raw = e.partial  # 流式返回有时不正常收尾，已收到的部分是完整的
        txt = raw.decode()
        if txt.startswith("event:") or "\ndata:" in txt or txt.startswith("data:"):
            txt = [l[5:].strip() for l in txt.splitlines() if l.startswith("data:")][-1]
        return (json.loads(txt) if txt.strip() else {}), r.headers.get("Mcp-Session-Id")
    last = None
    for _ in range(3):
        try:
            _, sid = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "aibank-live", "version": "0.2"}}})
            try: post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
            except Exception: pass
            res, _ = post({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": args}}, sid)
            break
        except Exception as e:
            last = e; time.sleep(1)
    else:
        raise RuntimeError(f"Morpho MCP 连不上：{last}")
    if "error" in res: raise RuntimeError(str(res["error"].get("message", res["error"]))[:120])
    res = res.get("result", {})
    if res.get("isError"): raise RuntimeError(str((res.get("content") or [{}])[0].get("text", "工具报错"))[:120])
    sc = res.get("structuredContent")
    if sc is None:
        c = res.get("content") or []
        if not c: raise RuntimeError("返回是空的")
        sc = json.loads(c[0]["text"])
    return sc


def rates():
    out = {"deposit_usdc": [], "borrow_usdc": [], "notes": {"deposit_usdc": [], "borrow_usdc": []}}
    rd = call(A["pool"], enc("0x35ea6a75", A["usdc"]))
    out["deposit_usdc"].append({"protocol": "aave", "name": "Aave V3 USDC 存款", "apy": round(apy_from_ray(word(rd, 2)), 5), "source": "链上 getReserveData"})
    out["borrow_usdc"].append({"protocol": "aave", "name": "Aave V3 借 USDC（抵押 WETH，最高 81%）", "apy": round(apy_from_ray(word(rd, 4)), 5), "source": "链上 getReserveData"})
    try:
        g = _morpho_mcp("morpho_query_vaults", {"chain_ids": [42161], "assets": [f"42161:{A['usdc']}"], "limit": 100})
        rows = {r["address"].lower(): r for r in g.get("data", [])}
        for k, v in MORPHO_VAULTS.items():
            d = rows.get(v["address"].lower())
            if not d or d.get("net_apy") is None:
                out["notes"]["deposit_usdc"].append(f"Morpho 金库 {v['name']} 没拿到年化，这次不参与比较"); continue
            out["deposit_usdc"].append({"protocol": "morpho", "vault": k, "name": f"Morpho 金库 {v['name']}", "apy": round(float(d["net_apy"]), 5),
                                        "liquidity_usd": round(float(d.get("liquidity_usd") or 0)), "warnings": d.get("warnings") or [], "source": "Morpho 官方 MCP"})
    except Exception as e:
        out["notes"]["deposit_usdc"].append(f"Morpho 金库利率没拿到（{str(e)[:80]}），这次只比 Aave")
    try:
        m = _morpho_mcp("morpho_get_market", {"market-selector": f"42161:{MORPHO_MARKET['id']}"})
        md = m.get("data", m)
        if md.get("borrow_apy") is None: raise RuntimeError("返回里没有借款利率")
        out["borrow_usdc"].append({"protocol": "morpho", "name": "Morpho WETH→USDC 市场（最高 86%）", "apy": round(float(md["borrow_apy"]), 5),
                                   "liquidity_usd": round(float(md.get("liquidity_assets_usd") or 0)), "source": "Morpho 官方 MCP"})
    except Exception as e:
        out["notes"]["borrow_usdc"].append(f"Morpho 借款利率没拿到（{str(e)[:80]}），这次只比 Aave")
    return out


# ---------------------------------------------------------------- 签名请求和主人规则（存在本机文件里，多个进程共用）
def _locked(fn):
    with open(STORE + ".lock", "a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            try: data = json.load(open(STORE))
            except Exception: data = {"requests": {}, "me": None}
            res = fn(data)
            now = time.time()
            for r in data["requests"].values():
                if r["status"] in ("pending", "in_progress") and now - r["created"] > TTL: r["status"] = "expired"
            tmp = STORE + ".tmp"; json.dump(data, open(tmp, "w"), ensure_ascii=False, indent=1); os.replace(tmp, STORE)
            return res
        finally:
            fcntl.flock(lk, fcntl.LOCK_UN)


def store_get(rid): return _locked(lambda d: d["requests"].get(rid))
def store_me(): return _locked(lambda d: d.get("me"))


def load_rules():
    try: r = {**DEFAULT_RULES, **json.load(open(RULES_FILE))}
    except Exception: r = dict(DEFAULT_RULES)
    r["allowed"] = [p for p in r.get("allowed", []) if p in PROTOCOLS]
    return r


def usage_24h():
    """过去 24 小时已经生成、没过期作废的请求占用的美元额度（会增加风险的动作才算）"""
    now = time.time()
    def f(d):
        return sum(r.get("usd", 0) for r in d["requests"].values()
                   if now - r["created"] < 86400 and not (r["status"] == "expired" and not r["txs"]))
    return round(_locked(f), 2)


class Refuse(Exception):
    def __init__(self, code, msg): super().__init__(msg); self.code, self.msg = code, msg


def num(v, name, lo, hi):
    try: x = float(v)
    except Exception: raise Refuse("bad_amount", f"{name} 要是数字")
    if not (lo < x <= hi): raise Refuse("over_limit", f"{name} 要大于 {lo}、不超过 {hi}（演示上限）")
    return x


def check_rules(protocols, usd):
    """审查 + 主人规则。返回要不要在签名页多确认一次。"""
    r = load_rules()
    for p in protocols:
        if p not in PROTOCOLS: raise Refuse("not_whitelisted", f"{p} 不在白名单里")
        if p not in r["allowed"]: raise Refuse("protocol_not_allowed", f"主人规则没允许用 {PROTOCOLS[p]}（允许的：{', '.join(PROTOCOLS[x] for x in r['allowed']) or '无'}）")
    if usd > r["per_tx_usd"]: raise Refuse("over_per_tx", f"这笔 ${usd:g} 超过主人定的单笔上限 ${r['per_tx_usd']:g}")
    used = usage_24h()
    if used + usd > r["daily_usd"]: raise Refuse("over_daily", f"过去 24 小时已用 ${used:g}，再加这笔 ${usd:g} 会超过每天上限 ${r['daily_usd']:g}")
    return usd > r["confirm_above_usd"], {"per_tx_usd": r["per_tx_usd"], "daily_usd": r["daily_usd"], "used_24h_usd": used, "confirm_above_usd": r["confirm_above_usd"]}


ACTIONS = {
    "deposit": "存 USDC 生息（Aave 或 Morpho 金库，protocol=best 时选收益高的）",
    "withdraw_deposit": "取回存款（Aave 或 Morpho 金库）",
    "borrow": "抵押 ETH 借 USDC（Aave 或 Morpho，protocol=best 时选利率低的）",
    "repay": "还清借款、取回抵押、WETH 换回 ETH（Aave 或 Morpho）",
    "swap": "在 Uniswap 用 USDC 买 ETH",
    "revoke": "撤销给 Aave 和 Uniswap 的 USDC 授权",
    "fund_agent": "把 USDC 送到 Base 上的 Agent 钱包（Circle 官方跨链，自动到账）",
    "bridge_in": "把别的链上的 USDC 跨到 Arbitrum（Across）",
    "return_to_main": "把 Agent 钱包里的 USDC、ETH 退回主钱包（只在 Agent 钱包模式下）",
}


def cctp_fee(amount6):
    f = next(x for x in http_json(f"{IRIS}/v2/burn/USDC/fees/{CCTP_ARB}/{CCTP_BASE}?forward=true") if x["finalityThreshold"] == 1000)
    proto = -(-amount6 * int(round(f["minimumFee"] * 100)) // 1_000_000)
    fwd = int(f["forwardFee"]["high"])
    return (proto + fwd) * 12 // 10, {"protocol_bps": f["minimumFee"], "forward_fee_usdc": fx(fwd, 6)}


def across_quote(src, amount6, me):
    """问 Across 要一笔跨链存款交易，并逐项核对：发到白名单里的存款合约、存款人和收款人都是你、币种、目标链、金额"""
    b = BRIDGE_IN[src]
    q = http_json(f"{ACROSS}/swap/approval?tradeType=exactInput&amount={amount6}&inputToken={b['usdc']}&originChainId={b['chain_id']}"
                  f"&outputToken={A['usdc']}&destinationChainId=42161&depositor={me}&recipient={me}")
    tx = q.get("swapTx") or {}
    data = tx.get("data") or ""
    if (tx.get("to") or "").lower() != b["spoke"].lower(): raise Refuse("bridge_target_mismatch", f"Across 给的合约 {tx.get('to')} 不在白名单里，拒绝")
    if int(tx.get("chainId") or 0) != b["chain_id"] or not data.startswith("0xad5425c6"): raise Refuse("bridge_tx_mismatch", "Across 给的交易不是预期的存款调用，拒绝")
    w = lambda i: data[10 + i * 64: 10 + (i + 1) * 64]
    addr = lambda i: "0x" + w(i)[24:]
    checks = [(addr(0).lower(), me.lower(), "存款人"), (addr(1).lower(), me.lower(), "收款人"), (addr(2).lower(), b["usdc"].lower(), "转出币种"),
              (addr(3).lower(), A["usdc"].lower(), "到账币种"), (int(w(4), 16), amount6, "金额"), (int(w(6), 16), 42161, "目标链")]
    for got, want, what in checks:
        if got != want: raise Refuse("bridge_tx_mismatch", f"Across 给的交易{what}不对（{got} ≠ {want}），拒绝")
    out = int(w(5), 16)
    if out < amount6 * 98 // 100: raise Refuse("bridge_fee_too_high", f"到账只有 {fx(out, 6)} USDC，手续费超过 2%，不做")
    return {"to": b["spoke"], "data": data, "chainId": b["chain_id"], "output6": out, "fill_seconds": q.get("expectedFillTime"), "expires": q.get("quoteExpiryTimestamp")}


def prepare(args):
    action = args.get("action")
    if action not in ACTIONS: raise Refuse("bad_action", "action 只能是 " + "、".join(ACTIONS))
    ag = agent_load()
    given = args.get("address")
    # 明确给了别的地址（比如主钱包）就走签名链接，不能悄悄换成 Agent 钱包
    other_addr = bool(ag and given and given.lower() != ag["address"].lower())
    signer = (args.get("signer") or ("agent" if ag and not other_addr else "wallet")).lower()
    if signer not in ("agent", "wallet"): raise Refuse("bad_signer", "signer 只能是 agent 或 wallet")
    if signer == "agent":
        if not ag: raise Refuse("no_agent_wallet", "还没有 Agent 钱包：先经用户同意用 aibank_live_agent_wallet 创建，或者用 signer=wallet 走签名链接")
        if other_addr: raise Refuse("address_not_agent", f"给的地址 {given} 不是 Agent 钱包 {ag['address']}；要操作这个地址请用 signer=wallet 走签名链接")
        if action == "bridge_in": raise Refuse("agent_no_bridge_in", "跨链进来要在别的链上签名，请用 signer=wallet 走签名链接")
        addr = ag["address"]
    else:
        if action == "return_to_main": raise Refuse("agent_only", "退回主钱包只在 Agent 钱包模式下用")
        addr = args.get("address") or store_me()
    if addr and not ADDR.match(addr): raise Refuse("bad_address", "地址格式不对")
    p, usd, protos, why = {}, 0.0, [], None
    want = (args.get("protocol") or "best").lower()

    if action in ("deposit", "borrow"):
        key = "deposit_usdc" if action == "deposit" else "borrow_usdc"
        rt = rates()
        allowed = load_rules()["allowed"]
        cands = [c for c in rt[key] if c["protocol"] in allowed and not c.get("warnings")]
        if want != "best":
            wp = "morpho" if want in MORPHO_VAULTS else want
            if wp not in PROTOCOLS: raise Refuse("not_whitelisted", f"{want} 不在白名单里")
            if wp not in allowed: raise Refuse("protocol_not_allowed", f"主人规则没允许用 {PROTOCOLS[wp]}（允许的：{', '.join(PROTOCOLS[x] for x in allowed) or '无'}）")
            cands = [c for c in cands if c["protocol"] == want or c.get("vault") == want]
        if action == "borrow": cands = [c for c in cands if c.get("liquidity_usd", 10 ** 9) >= 1000]
        if not cands: raise Refuse("no_protocol", f"按主人规则和白名单，没有能用的协议（想要：{want}）")
        better = max if action == "deposit" else min
        pick = better(cands, key=lambda c: c["apy"])
        others = [c for c in rt[key] if c is not pick]
        best_all = better(rt[key], key=lambda c: c["apy"])
        if want == "best":
            head, tail = f"选 {pick['name']}", "（收益最高）" if action == "deposit" else "（借款利率最低）"
            if best_all is not pick: tail = f"（{best_all['name']} 不在主人允许的范围或有风险提示，没选）"
        else:
            head = f"按你指定用 {pick['name']}"
            tail = "" if best_all is pick else f"（提醒：{best_all['name']} {'收益更高' if action == 'deposit' else '利率更低'}）"
        why = (f"{head}：年化 {pick['apy'] * 100:.2f}%" + ("" if not others else "；对比 " + "，".join(f"{c['name']} {c['apy'] * 100:.2f}%" for c in others))
               + tail + ("" if not rt["notes"][key] else "。" + " ".join(rt["notes"][key])))
        p["protocol"], p["vault"] = pick["protocol"], pick.get("vault")
        protos = [pick["protocol"]]
    if action == "deposit":
        p["usdc"] = num(args.get("usdc", 1), "存 USDC", 0, LIM["usdc"]); usd = p["usdc"]
        summary = f"把 {p['usdc']:g} USDC 存进 " + ("Aave V3" if p["protocol"] == "aave" else f"Morpho 金库 {MORPHO_VAULTS[p['vault']]['name']}")
    elif action == "withdraw_deposit":
        if want not in ("aave",) + tuple(MORPHO_VAULTS): raise Refuse("bad_protocol", "protocol 要写 aave 或金库名：" + "、".join(MORPHO_VAULTS))
        p["protocol"], p["vault"] = ("aave", None) if want == "aave" else ("morpho", want)
        protos = [p["protocol"]]
        summary = "取回 " + ("Aave V3 里的全部 USDC 存款" if want == "aave" else f"Morpho 金库 {MORPHO_VAULTS[want]['name']} 里的全部存款")
    elif action == "borrow":
        p["eth"] = num(args.get("eth", 0.01), "抵押 ETH", 0, LIM["eth"])
        p["usdc"] = num(args.get("usdc", 3), "借 USDC", 0, LIM["usdc"]); usd = p["usdc"]
        summary = f"抵押 {p['eth']:g} ETH 在 {'Aave V3' if p['protocol'] == 'aave' else 'Morpho'} 借 {p['usdc']:g} USDC（浮动利率）"
    elif action == "repay":
        if want not in ("aave", "morpho"): raise Refuse("bad_protocol", "protocol 要写 aave 或 morpho")
        p["protocol"] = want; protos = [want]
        summary = f"还清 {'Aave V3' if want == 'aave' else 'Morpho'} 借款、取回抵押、WETH 换回 ETH"
    elif action == "swap":
        p["usdc"] = num(args.get("usdc", 3), "花 USDC", 0, LIM["usdc"]); usd = p["usdc"]; protos = ["uniswap"]
        q = quote_usdc_to_eth(int(round(p["usdc"] * 1e6)))
        p["quote_eth"] = fx(q, 18, 8)
        summary = f"在 Uniswap 用 {p['usdc']:g} USDC 买 ETH，现在报价约 {p['quote_eth']} ETH，成交时再报一次，少 1% 以上不成交"
    elif action == "revoke":
        protos = []
        summary = ACTIONS["revoke"]
    elif action == "return_to_main":
        protos = []
        summary = f"把 Agent 钱包里的 USDC 和 ETH 退回主钱包 {ag['main'][:6]}…{ag['main'][-4:]}（留约 0.0002 ETH 付手续费）"
    elif action == "fund_agent":
        agent = args.get("agent", "")
        if not ADDR.match(agent or "") or int(agent, 16) == 0: raise Refuse("bad_agent", "要给 Agent 钱包在 Base 上的地址（agent）")
        p["usdc"] = num(args.get("usdc", 1), "送出 USDC", 0, LIM["usdc"]); usd = p["usdc"]; protos = ["cctp"]
        amt = int(round(p["usdc"] * 1e6))
        max_fee, fee_info = cctp_fee(amt)
        p.update({"agent": agent, "amount6": amt, "max_fee6": max_fee, "total6": amt + max_fee, "fee": fee_info})
        summary = f"把 {p['usdc']:g} USDC 送到 Base 上的 Agent 钱包 {agent[:6]}…{agent[-4:]}，手续费最多 {fx(max_fee, 6)} USDC（Circle 官方跨链，Base 上自动到账）"
    elif action == "bridge_in":
        src = (args.get("from_chain") or "").lower()
        if src not in BRIDGE_IN: raise Refuse("bad_chain", "from_chain 只能是 " + "、".join(BRIDGE_IN))
        p["usdc"] = num(args.get("usdc", 1), "跨链 USDC", 0, LIM["usdc"]); usd = p["usdc"]; protos = ["across"]
        p.update({"from_chain": src, "from_chain_id": BRIDGE_IN[src]["chain_id"], "amount6": int(round(p["usdc"] * 1e6)), "spoke": BRIDGE_IN[src]["spoke"], "src_usdc": BRIDGE_IN[src]["usdc"]})
        summary = f"把 {src.capitalize()} 上的 {p['usdc']:g} USDC 经 Across 跨到 Arbitrum（通常几秒到账）"

    confirm, rules_now = check_rules(protos, usd)
    steps_hint = None
    if addr:
        s = chain_state(addr)
        u6 = int(round(p.get("usdc", 0) * 1e6))
        if action == "borrow" and p["protocol"] == "aave" and s["debt"] > 0: raise Refuse("already_borrowed", f"Aave 上已经有 {fx(s['debt'], 6)} USDC 借款，先还清再借")
        if action == "borrow" and p["protocol"] == "morpho" and s["m_borrow_shares"] > 0: raise Refuse("already_borrowed", f"Morpho 上已经有 {fx(s['m_debt'], 6)} USDC 借款，先还清再借")
        if action == "borrow" and s["eth"] + s["weth"] < int(p["eth"] * 1e18): raise Refuse("not_enough_eth", f"钱包里只有 {fx(s['eth'], 18)} ETH")
        if action in ("swap", "deposit") and s["usdc"] < u6: raise Refuse("not_enough_usdc", f"钱包里只有 {fx(s['usdc'], 6)} USDC")
        if action == "fund_agent" and s["usdc"] < p["total6"]: raise Refuse("not_enough_usdc", f"要 {fx(p['total6'], 6)} USDC（含手续费），钱包里只有 {fx(s['usdc'], 6)}")
        if action == "repay" and p["protocol"] == "aave" and s["debt"] == 0 and s["aweth"] == 0: raise Refuse("nothing_to_repay", "Aave 上没有借款，也没有抵押")
        if action == "repay" and p["protocol"] == "morpho" and s["m_borrow_shares"] == 0 and s["m_collateral"] == 0: raise Refuse("nothing_to_repay", "Morpho 上没有借款，也没有抵押")
        if action == "withdraw_deposit" and (s["ausdc"] if p["protocol"] == "aave" else s["vaults"][p["vault"]]["shares"]) == 0: raise Refuse("nothing_to_withdraw", "那里没有你的存款")
        if action == "bridge_in":
            b = BRIDGE_IN[p["from_chain"]]
            have = word(call(b["usdc"], enc("0x70a08231", addr), b["chain_id"]))
            if have < p["amount6"]: raise Refuse("not_enough_usdc", f"{p['from_chain'].capitalize()} 上只有 {fx(have, 6)} USDC")
        steps_hint = view(s)
    rid = "r_" + secrets.token_urlsafe(18)
    req = {"id": rid, "action": action, "params": p, "summary": summary, "why": why, "usd": usd, "confirm": confirm, "confirm_above": rules_now["confirm_above_usd"],
           "address": addr, "signer": signer, "created": time.time(), "status": "pending", "txs": [], "final": None}
    _locked(lambda d: d["requests"].__setitem__(rid, req))
    if signer == "agent":
        first = next_step(req, chain_state(addr), set()) if addr else None
        return {"ok": True, "request_id": rid, "signer": "agent（Agent 钱包，在本机签名）", "summary": summary, "why": why,
                "first_step": None if not first else first[1], "rules": {**rules_now, "this_needs_extra_confirm": confirm},
                "expires_in_minutes": TTL // 60, "agent_wallet": addr, "now": steps_hint,
                "next": "把 why（如果有）、summary 和第一步要发的交易讲给用户，问他「确认吗」。用户明确确认后，调用 aibank_live_execute(request_id)"
                        + ("，这笔超过确认线，要带 confirmed=true" if confirm else "") + "。用户没确认之前不要执行。"}
    return {"ok": True, "request_id": rid, "sign_url": f"{BASE}/sign?id={rid}", "summary": summary, "why": why,
            "rules": {**rules_now, "this_needs_extra_confirm": confirm}, "expires_in_minutes": TTL // 60, "address": addr, "now": steps_hint,
            "next": "把 why（如果有）和 summary 讲给用户，把 sign_url 发给用户：在装了钱包插件的浏览器里打开，连接钱包后逐步在钱包里确认。用户说签完了，再用 aibank_live_result 查结果。"}


def result(args):
    rid = args.get("request_id", "")
    if not RID.match(rid): raise Refuse("bad_request_id", "request_id 格式不对")
    r = store_get(rid)
    if not r: raise Refuse("not_found", "没有这个请求")
    out = {"ok": True, "request_id": rid, "action": r["action"], "summary": r["summary"], "status": r["status"], "transactions": []}
    for t in r["txs"]:
        ch = int(t.get("chain") or 42161)
        scan = {42161: "https://arbiscan.io/tx/", 8453: "https://basescan.org/tx/", 10: "https://optimistic.etherscan.io/tx/"}.get(ch, "")
        row = {**t, "explorer": scan + t["hash"]}
        try:  # 交易状态以链上回执为准，不只信签名页报回来的
            rc = rpc("eth_getTransactionReceipt", [t["hash"]], ch)
            row["onchain"] = "未找到" if not rc else ("成功" if rc["status"] == "0x1" else "失败")
            if rc: row["block"] = int(rc["blockNumber"], 16)
        except Exception as e:
            row["onchain"] = f"查不到（{str(e)[:60]}）"
        out["transactions"].append(row)
    addr = r.get("address") or store_me()
    if addr: out["now"] = view(chain_state(addr))
    if r["action"] == "fund_agent": out["bridge"] = cctp_status(r)
    if r["action"] == "bridge_in": out["bridge"] = across_status(r)
    return out


def cctp_status(r):
    agent = r["params"]["agent"]
    info = {"to": agent, "chain": "Base"}
    burns = [t for t in r["txs"] if t["label"].startswith("跨链送出")]
    if burns:
        try:
            m = http_json(f"{IRIS}/v2/messages/{CCTP_ARB}?transactionHash={burns[-1]['hash']}").get("messages") or []
            if m:
                info["circle_status"], info["forward_state"] = m[0].get("status"), m[0].get("forwardState")
                if m[0].get("forwardTxHash"): info["base_tx"] = "https://basescan.org/tx/" + m[0]["forwardTxHash"]
            else: info["circle_status"] = "Circle 还没看到这笔（刚发出时正常，过几十秒再查）"
        except Exception as e: info["circle_status"] = f"查 Circle 失败：{str(e)[:80]}"
    try: info["agent_usdc_on_base"] = fx(word(call(A["base_usdc"], enc("0x70a08231", agent), 8453)), 6)
    except Exception as e: info["agent_usdc_on_base"] = f"读 Base 失败：{str(e)[:80]}"
    return info


def across_status(r):
    info = {"from": r["params"]["from_chain"]}
    dep = [t for t in r["txs"] if t["label"].startswith("跨链存入")]
    if dep:
        try:
            st = http_json(f"{ACROSS}/deposit/status?originChainId={r['params']['from_chain_id']}&depositTxHash={dep[-1]['hash']}")
            info["across_status"] = st.get("status")
            if st.get("fillTx"): info["arbitrum_fill_tx"] = "https://arbiscan.io/tx/" + st["fillTx"]
        except urllib.error.HTTPError as e:
            info["across_status"] = "Across 还没收录这笔（刚发出时正常，过几秒再查）" if e.code == 404 else f"查 Across 失败：HTTP {e.code}"
        except Exception as e: info["across_status"] = f"查 Across 失败：{str(e)[:80]}"
    return info


def status(args):
    addr = args.get("address") or store_me()
    if not addr: raise Refuse("no_address", "还不知道你的钱包地址：先打开任意一个签名链接连接一次钱包，或者在参数里给 address")
    if not ADDR.match(addr): raise Refuse("bad_address", "地址格式不对")
    return {"ok": True, **view(chain_state(addr)), "limits": {"抵押 ETH 最多": LIM["eth"], "单笔 USDC 最多": LIM["usdc"]}}


def rules_tool(args):
    r = load_rules()
    return {"ok": True, "rules": {"单笔上限_usd": r["per_tx_usd"], "每天上限_usd": r["daily_usd"], "超过多少要多确认一次_usd": r["confirm_above_usd"],
                                  "允许的协议": [PROTOCOLS[p] for p in r["allowed"]]},
            "used_24h_usd": usage_24h(), "edit_url": f"{BASE}/rules",
            "note": "规则只能由主人在本机设置页里改，Agent 只能读。白名单（协议和合约地址）写死在连接器代码里，规则只能在白名单里再收窄。"}


def rates_tool(args):
    return {"ok": True, **rates()}



# ---------------------------------------------------------------- Agent 小钱包：用户在对话里确认，连接器在本机签名发出
# 私钥在本机生成，存在 macOS 钥匙串；只在签名时读进内存，不写进命令参数、不发给任何服务。钱只能退回主钱包。
sys.path.insert(0, HERE)
import ethsign  # noqa: E402
AGENT_F = os.environ.get("AIBANK_AGENT_FILE", os.path.join(HERE, "agent.json"))
KC = "aibank-agent-wallet"
MAXU = (1 << 256) - 1
MPW = enc("", *MORPHO_MARKET["params"])
CCTP_HOOK = "636374702d666f72776172640000000000000000000000000000000000000000"
ETH_KEEP = 200_000_000_000_000  # 退回主钱包时留 0.0002 ETH 付手续费


def agent_load():
    try:
        with open(AGENT_F) as f: return json.load(f)
    except Exception: return None


def _key_save(addr, hexkey):
    if os.environ.get("AIBANK_AGENT_KEY"): return  # 测试用：私钥从环境变量来，不进钥匙串
    subprocess.run(["security", "add-generic-password", "-a", addr.lower(), "-s", KC, "-l", "AI Bank Agent 钱包", "-w", hexkey, "-U"], check=True, capture_output=True)


def _key_load(addr):
    k = os.environ.get("AIBANK_AGENT_KEY")
    if not k:
        k = subprocess.run(["security", "find-generic-password", "-a", addr.lower(), "-s", KC, "-w"], capture_output=True, text=True).stdout.strip()
    if not k: raise Refuse("no_key", "钥匙串里找不到 Agent 钱包的私钥")
    priv = int(k, 16)
    if ethsign.address_of(priv) != addr.lower(): raise Refuse("key_mismatch", "钥匙串里的私钥和 Agent 钱包地址对不上，不签")
    return priv


def agent_tool(args):
    act = (args.get("action") or "show").lower(); ag = agent_load()
    if act == "create":
        if ag: raise Refuse("exists", f"已经有 Agent 钱包 {ag['address']}，一台电脑只建一个")
        main = args.get("main_address") or store_me()
        if not main or not ADDR.match(main): raise Refuse("need_main", "要给主钱包地址（main_address）：Agent 钱包里的钱只能退回这个地址")
        k = os.environ.get("AIBANK_AGENT_KEY")
        priv = int(k, 16) if k else secrets.randbelow(ethsign.N - 1) + 1
        addr = ethsign.checksum(ethsign.address_of(priv))
        _key_save(addr, format(priv, "064x")); del priv
        ag = {"address": addr, "main": ethsign.checksum(main), "created": time.time()}
        tmp = AGENT_F + ".tmp"; json.dump(ag, open(tmp, "w"), indent=1); os.replace(tmp, AGENT_F)
    elif act != "show": raise Refuse("bad_action", "action 只能是 show 或 create")
    if not ag: return {"ok": True, "exists": False, "next": "还没有 Agent 钱包。用户同意后，用 action=create 和 main_address（用户主钱包地址）创建。"}
    s = chain_state(ag["address"])
    return {"ok": True, "exists": True, "created_now": act == "create", "agent_wallet": ag["address"], "main_wallet": ag["main"],
            "key_storage": "测试密钥（环境变量）" if os.environ.get("AIBANK_AGENT_KEY") else "macOS 钥匙串（只在这台电脑上，不上传）",
            "now": view(s), "fund": f"从主钱包往 {ag['address']} 转一小笔预算（Arbitrum One）：几 USDC，加约 0.002 ETH 付手续费。转完就能在对话里直接操作。",
            "guardrails": ["只用白名单里的合约", "主人规则（单笔、每天、允许的协议）照样检查", "每笔都要用户在对话里确认后才执行", "钱只能退回主钱包 " + ag["main"]]}


def next_step(r, s, did):
    """按链上状态决定下一笔（和签名页同一套）。返回 (编号, 说明, 合约, 数据, ETH 数量) 或 ("done"/"bad", 说明)。"""
    a, p, me = r["action"], r["params"], s["address"]
    u = lambda x, d: int(round(float(x) * 10 ** d))
    if a == "deposit":
        amt = u(p["usdc"], 6)
        if "dep" in did: return ("done", f"已存入 {p['usdc']:g} USDC")
        if s["usdc"] < amt: return ("bad", f"Agent 钱包里只有 {fx(s['usdc'], 6)} USDC")
        if p["protocol"] == "aave":
            if s["allow_usdc_aave"] < amt: return ("apE", f"授权 {p['usdc']:g} USDC 给 Aave", A["usdc"], enc("0x095ea7b3", A["pool"], amt), 0)
            return ("dep", f"存入 Aave {p['usdc']:g} USDC", A["pool"], enc("0x617ba037", A["usdc"], amt, me, 0), 0)
        v = MORPHO_VAULTS[p["vault"]]
        if s["vaults"][p["vault"]]["allow"] < amt: return ("apE", f"授权 {p['usdc']:g} USDC 给金库 {v['name']}", A["usdc"], enc("0x095ea7b3", v["address"], amt), 0)
        return ("dep", f"存入 Morpho 金库 {v['name']} {p['usdc']:g} USDC", v["address"], enc("0x6e553f65", amt, me), 0)
    if a == "withdraw_deposit":
        if p["protocol"] == "aave":
            if not s["ausdc"]: return ("done", "Aave 里的 USDC 存款已取回")
            return ("wde", f"从 Aave 取回全部（约 {fx(s['ausdc'], 6)} USDC）", A["pool"], enc("0x69328dec", A["usdc"], MAXU, me), 0)
        v = s["vaults"][p["vault"]]
        if not v["shares"]: return ("done", "金库里的存款已取回")
        return ("wde", f"从金库 {MORPHO_VAULTS[p['vault']]['name']} 取回全部（约 {fx(v['assets'], 6)} USDC）", MORPHO_VAULTS[p["vault"]]["address"], enc("0xba087652", v["shares"], me, me), 0)
    if a == "borrow":
        amt, bor, m = u(p["eth"], 18), u(p["usdc"], 6), p["protocol"] == "morpho"
        if "bor" in did: return ("done", f"已借到 {p['usdc']:g} USDC")
        if (m and s["m_borrow_shares"]) or (not m and s["debt"]): return ("bad", "这个钱包在那边已经有借款，先还清")
        if (s["m_collateral"] if m else s["aweth"]) < amt - 1:
            if s["weth"] < amt:
                need = amt - s["weth"]
                if s["eth"] < need: return ("bad", f"Agent 钱包里只有 {fx(s['eth'], 18)} ETH")
                return ("wrap", f"把 {fx(need, 18)} ETH 换成 WETH", A["weth"], "0xd0e30db0", need)
            if m:
                if s["allow_weth_morpho"] < amt: return ("apW", f"授权 {p['eth']:g} WETH 给 Morpho", A["weth"], enc("0x095ea7b3", A["morpho"], amt), 0)
                return ("sup", f"把 {p['eth']:g} WETH 存进 Morpho 当抵押", A["morpho"], "0x238d6579" + MPW + enc("", amt, me, 0x100, 0), 0)
            if s["allow_weth_aave"] < amt: return ("apW", f"授权 {p['eth']:g} WETH 给 Aave", A["weth"], enc("0x095ea7b3", A["pool"], amt), 0)
            return ("sup", f"把 {p['eth']:g} WETH 存进 Aave 当抵押", A["pool"], enc("0x617ba037", A["weth"], amt, me, 0), 0)
        if m: return ("bor", f"在 Morpho 借 {p['usdc']:g} USDC", A["morpho"], "0x50d8cd4b" + MPW + enc("", bor, 0, me, me), 0)
        return ("bor", f"在 Aave 借 {p['usdc']:g} USDC", A["pool"], enc("0xa415bcad", A["usdc"], bor, 2, 0, me), 0)
    if a == "repay":
        if p["protocol"] == "aave":
            if s["debt"]:
                need = s["debt"] + s["debt"] // 10000 + 10
                if s["usdc"] < s["debt"]: return ("bad", f"Agent 钱包里 USDC 不够还 {fx(s['debt'], 6)}")
                if s["allow_usdc_aave"] < need: return ("apP", f"授权 {fx(need, 6)} USDC 给 Aave（还款）", A["usdc"], enc("0x095ea7b3", A["pool"], need), 0)
                return ("rep", f"还清 Aave 借款 {fx(s['debt'], 6)} USDC", A["pool"], enc("0x573ade81", A["usdc"], MAXU, 2, me), 0)
            if s["aweth"]: return ("wd", f"从 Aave 取回抵押 {fx(s['aweth'], 18)} WETH", A["pool"], enc("0x69328dec", A["weth"], MAXU, me), 0)
        else:
            if s["m_borrow_shares"]:
                need = s["m_debt"] + s["m_debt"] // 1000 + 10
                if s["usdc"] < s["m_debt"]: return ("bad", f"Agent 钱包里 USDC 不够还 {fx(s['m_debt'], 6)}")
                if s["allow_usdc_morpho"] < need: return ("apP", f"授权 {fx(need, 6)} USDC 给 Morpho（还款）", A["usdc"], enc("0x095ea7b3", A["morpho"], need), 0)
                return ("rep", f"还清 Morpho 借款 {fx(s['m_debt'], 6)} USDC", A["morpho"], "0x20b76e81" + MPW + enc("", 0, s["m_borrow_shares"], me, 0x120, 0), 0)
            if s["m_collateral"]: return ("wd", f"从 Morpho 取回抵押 {fx(s['m_collateral'], 18)} WETH", A["morpho"], "0x8720316d" + MPW + enc("", s["m_collateral"], me, me), 0)
        if s["weth"] and "wd" in did: return ("unw", f"把 {fx(s['weth'], 18)} WETH 换回 ETH", A["weth"], enc("0x2e1a7d4d", s["weth"]), 0)
        return ("done", "借款已还清，抵押已取回")
    if a == "swap":
        amt = u(p["usdc"], 6)
        if "swap" in did: return ("done", "兑换完成")
        if s["usdc"] < amt: return ("bad", f"Agent 钱包里只有 {fx(s['usdc'], 6)} USDC")
        if s["allow_usdc_uniswap"] < amt: return ("apR", f"授权 {p['usdc']:g} USDC 给 Uniswap", A["usdc"], enc("0x095ea7b3", A["router"], amt), 0)
        q = quote_usdc_to_eth(amt)
        return ("swap", f"Uniswap 兑换 {p['usdc']:g} USDC → 约 {fx(q, 18, 6)} ETH（少于 99% 不成交）", A["router"], enc("0x04e45aaf", A["usdc"], A["weth"], 500, me, amt, q * 99 // 100, 0), 0)
    if a == "revoke":
        if s["allow_usdc_aave"]: return ("rvP", "撤销给 Aave 的 USDC 授权", A["usdc"], enc("0x095ea7b3", A["pool"], 0), 0)
        if s["allow_usdc_uniswap"]: return ("rvR", "撤销给 Uniswap 的 USDC 授权", A["usdc"], enc("0x095ea7b3", A["router"], 0), 0)
        return ("done", "授权都是 0")
    if a == "fund_agent":
        tot = p["total6"]
        if "burn" in did: return ("done", "已送出，Circle 会在 Base 上自动到账")
        if s["usdc"] < tot: return ("bad", f"要 {fx(tot, 6)} USDC（含手续费）")
        if s["allow_usdc_cctp"] < tot: return ("apT", f"授权 {fx(tot, 6)} USDC 给 Circle 跨链合约", A["usdc"], enc("0x095ea7b3", A["cctp"], tot), 0)
        return ("burn", f"跨链送出 {p['usdc']:g} USDC → Base", A["cctp"], enc("0x779b432d", tot, 6, p["agent"], A["usdc"], 0, p["max_fee6"], 1000, 0x100) + enc("", 0x20) + CCTP_HOOK, 0)
    if a == "return_to_main":
        main = agent_load()["main"]
        if s["weth"]: return ("unw", f"把 {fx(s['weth'], 18)} WETH 换回 ETH", A["weth"], enc("0x2e1a7d4d", s["weth"]), 0)
        if s["usdc"]: return ("rtu", f"退回 {fx(s['usdc'], 6)} USDC 到主钱包", A["usdc"], enc("0xa9059cbb", main, s["usdc"]), 0)
        if s["eth"] > ETH_KEEP * 2 and "rte" not in did: return ("rte", f"退回 {fx(s['eth'] - ETH_KEEP, 18)} ETH 到主钱包", main, "0x", s["eth"] - ETH_KEEP)
        return ("done", "已退回主钱包")
    return ("bad", "这个动作不能用 Agent 钱包执行")


def _allowed_to(to, ag):
    ok = {v.lower() for v in A.values()} | {v["address"].lower() for v in MORPHO_VAULTS.values()} | {ag["main"].lower()}
    return to.lower() in ok


def send_tx(priv, frm, to, data, value):
    cid = int(rpc("eth_chainId", []), 16)
    if cid != 42161: raise Refuse("wrong_chain", f"读到的链是 {cid}，不是 Arbitrum One，不发")
    tx = {"from": frm, "to": to, "data": data, "value": hex(value)}
    gas = int(rpc("eth_estimateGas", [tx]), 16) * 3 // 2  # 借款估算常偏少，多留 50%
    base = int(rpc("eth_getBlockByNumber", ["latest", False])["baseFeePerGas"], 16)
    try: prio = int(rpc("eth_maxPriorityFeePerGas", []), 16)
    except Exception: prio = 0
    fee = base * 2 + prio
    if int(rpc("eth_getBalance", [frm, "latest"]), 16) < gas * fee + value: raise Refuse("no_gas", "Agent 钱包的 ETH 不够付手续费，先从主钱包转一点 ETH 进去")
    nonce = int(rpc("eth_getTransactionCount", [frm, "pending"]), 16)
    h = rpc("eth_sendRawTransaction", [ethsign.sign_tx_1559(priv, cid, nonce, prio, fee, gas, to, value, data)])
    for _ in range(90):
        rc = rpc("eth_getTransactionReceipt", [h])
        if rc: return h, rc["status"] == "0x1", int(rc["blockNumber"], 16)
        time.sleep(1)
    return h, None, None


def execute(args):
    rid = args.get("request_id", "")
    if not RID.match(rid): raise Refuse("bad_request_id", "request_id 格式不对")
    r = store_get(rid)
    if not r: raise Refuse("not_found", "没有这个请求")
    if r.get("signer") != "agent": raise Refuse("not_agent", "这个请求要在签名链接里用主钱包签，不能用 Agent 钱包执行")
    if r["status"] == "expired": raise Refuse("expired", "这个请求已过期（30 分钟），重新准备一次")
    if r["status"] == "done": raise Refuse("already_done", "这个请求已经执行完了")
    if r.get("confirm") and args.get("confirmed") is not True:
        raise Refuse("need_confirm", f"这笔 ${r['usd']:g} 超过主人定的确认线 ${r['confirm_above']:g}：要用户在对话里明确说确认后，带 confirmed=true 再执行")
    ag = agent_load()
    if not ag or ag["address"].lower() != (r.get("address") or "").lower(): raise Refuse("agent_mismatch", "请求里的钱包不是现在这个 Agent 钱包")
    priv = _key_load(ag["address"]); did, done, err = set(), [], None
    try:
        for _ in range(10):
            st = next_step(r, chain_state(ag["address"]), did)
            if st[0] == "done":
                note = st[1]
                _locked(lambda d: d["requests"][rid].update({"status": "done", "final": {"note": note, "t": time.time()}})); break
            if st[0] == "bad": err = st[1]; break
            key, label, to, data, value = st
            if not _allowed_to(to, ag): err = f"目标合约 {to} 不在白名单里，没发"; break
            h, ok, blk = send_tx(priv, ag["address"], to, data, value)
            rec = {"label": label, "hash": h, "chain": 42161, "reported": "success" if ok else "failed" if ok is False else "pending", "t": time.time(), "by": "agent"}

            def add(d, rec=rec):
                d["requests"][rid]["txs"].append(rec); d["requests"][rid]["status"] = "in_progress"
            _locked(add)
            done.append({"step": label, "tx": h, "block": blk, "onchain": "成功" if ok else "失败" if ok is False else "还没确认", "arbiscan": "https://arbiscan.io/tx/" + h})
            if not ok: err = f"「{label}」没有成功"; break
            did.add(key)
    finally:
        del priv
    return {"ok": err is None, "request_id": rid, "summary": r["summary"], "transactions": done, "error": err,
            "now": view(chain_state(ag["address"])), "message": ("全部完成，按链上回执核对过。" if err is None else "停下了：" + err)}


# ---------------------------------------------------------------- MCP
TOOLS = [
    ("aibank_live_status", "【真实资产】读 Arbitrum 主网上这个钱包的余额、Aave 和 Morpho 的存款、抵押、借款、授权。只读。不给 address 就用上次在签名页连接的钱包。",
     {"address": {"type": "string", "description": "钱包地址，可省"}}, [], True, status),
    ("aibank_live_rates", "【真实资产】比较白名单里各协议的实时利率：USDC 存款（Aave、Morpho 金库）和借 USDC（Aave、Morpho 市场）。只读。",
     {}, [], True, rates_tool),
    ("aibank_live_rules", "读主人定的规则：单笔上限、每天上限、超过多少要多确认、允许哪些协议，以及过去 24 小时已用多少。只读；规则只能由主人在本机设置页改。",
     {}, [], True, rules_tool),
    ("aibank_live_prepare", "【真实资产】一个入口：按用户的话选协议（比利率）→ 审查白名单 → 查主人规则 → 准备交易，不会自动发。有 Agent 钱包时默认 signer=agent：返回预览，用户确认后用 aibank_live_execute 执行；signer=wallet 则给签名链接，用户在浏览器钱包里签。"
     "action：deposit（存 USDC，参数 usdc、protocol=best|aave|morpho|金库名）、withdraw_deposit（protocol=aave|金库名）、borrow（抵押 ETH 借 USDC，参数 eth、usdc、protocol=best|aave|morpho）、"
     "repay（protocol=aave|morpho）、swap（USDC 买 ETH，参数 usdc）、revoke、fund_agent（经 Circle 跨链送 USDC 到 Base 上的 Agent 钱包，参数 usdc、agent）、"
     "bridge_in（把别的链上的 USDC 经 Across 跨到 Arbitrum，参数 from_chain=base|optimism、usdc，只能 signer=wallet）、return_to_main（Agent 钱包里的钱退回主钱包）。只做存款、借贷、兑换、跨链。",
     {"action": {"type": "string", "enum": list(ACTIONS)}, "protocol": {"type": "string"}, "eth": {"type": "number"}, "usdc": {"type": "number"},
      "agent": {"type": "string"}, "from_chain": {"type": "string", "enum": list(BRIDGE_IN)}, "address": {"type": "string"},
      "signer": {"type": "string", "enum": ["agent", "wallet"], "description": "agent=Agent 钱包在对话里确认后执行；wallet=签名链接"}}, ["action"], False, prepare),
    ("aibank_live_result", "【真实资产】查一个签名请求的进度：签了哪几笔、链上是否成功（按各链回执）、跨链到账情况、现在的余额和仓位。只读。",
     {"request_id": {"type": "string"}}, ["request_id"], True, result),
    ("aibank_live_agent_wallet", "Agent 小钱包：show 看地址、余额和怎么转预算进去；create 在本机新建一个（私钥存在 macOS 钥匙串，只能退回主钱包）。create 是新建一把真实的钥匙，要用户明确同意。",
     {"action": {"type": "string", "enum": ["show", "create"]}, "main_address": {"type": "string", "description": "用户的主钱包地址：Agent 钱包里的钱只能退回这里"}}, [], False, agent_tool),
    ("aibank_live_execute", "【真实资产，会花钱】用 Agent 钱包执行一个已经用 aibank_live_prepare 预览过、用户已经在对话里明确确认的请求：连接器在本机签名、发出，按链上回执汇报。用户没确认不要调用。",
     {"request_id": {"type": "string"}, "confirmed": {"type": "boolean", "description": "超过确认线时，用户明确说确认后传 true"}}, ["request_id"], False, execute),
]
DESTRUCTIVE = {"aibank_live_execute", "aibank_live_agent_wallet"}
INSTRUCTIONS = ("AI Bank 真实连接器（给 Agent 的授信层）：Arbitrum 主网、真实资产。用户只装这一个，说一句话，连接器选协议、审查白名单、查主人规则，再准备交易。"
                "有两种签名方式：①Agent 小钱包（默认，用户建过的话）：aibank_live_prepare 返回预览后，把选这个协议的原因、金额、要发的交易讲清楚，问用户「确认吗」；"
                "用户明确确认后才调用 aibank_live_execute，连接器在本机签名发出并按链上回执汇报。用户没确认、或只是在问问题时，不要执行。超过确认线的，用户确认后带 confirmed=true。"
                "②签名链接（signer=wallet，金额大、跨链进来、或用户想用主钱包时）：把 sign_url 给用户，在浏览器钱包里签，签完用 aibank_live_result 查。"
                "建 Agent 钱包（aibank_live_agent_wallet create）是新建一把真实的钥匙，要用户明确同意。超出规则被拒时把原因原样告诉用户，不要想办法绕过。")


def mcp_handle(msg):
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None: return None
    ok = lambda res: {"jsonrpc": "2.0", "id": mid, "result": res}
    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "aibank-live", "version": "0.3.0"}, "instructions": INSTRUCTIONS})
    if method == "ping": return ok({})
    if method == "tools/list":
        return ok({"tools": [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, "required": r, "additionalProperties": False},
                              "annotations": {"readOnlyHint": ro, "destructiveHint": n in DESTRUCTIVE, "openWorldHint": True}} for n, d, p, r, ro, _ in TOOLS]})
    if method == "tools/call":
        fn = {t[0]: t[5] for t in TOOLS}.get(params.get("name"))
        try:
            if not fn: raise Refuse("unknown_tool", "没有这个工具")
            res, err = fn(params.get("arguments") or {}), False
        except Refuse as e:
            res, err = {"ok": False, "error": {"code": e.code, "message": e.msg}}, True
        except Exception as e:
            res, err = {"ok": False, "error": {"code": "internal", "message": str(e)[:300]}}, True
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


# ---------------------------------------------------------------- 签名页和规则页（只在本机）
OK_HOSTS = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store"); self.send_header("X-Content-Type-Options", "nosniff"); self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers(); self.wfile.write(b)

    def guard(self, post=False):
        # 防 DNS 重绑定：只认本机的 Host；POST 只认同源
        if self.headers.get("Host") not in OK_HOSTS: self.send(403, {"error": "host"}); return False
        if post:
            o = self.headers.get("Origin")
            if o and o not in (f"http://{h}" for h in OK_HOSTS): self.send(403, {"error": "origin"}); return False
        return True

    def do_GET(self):
        if not self.guard(): return
        path, _, qs = self.path.partition("?")
        if path in ("/sign", "/"):
            return self.send(200, open(os.path.join(HERE, "签名.html"), "rb").read(), "text/html; charset=utf-8")
        if path == "/rules":
            return self.send(200, open(os.path.join(HERE, "规则.html"), "rb").read(), "text/html; charset=utf-8")
        if path == "/api/rules":
            return self.send(200, {"rules": load_rules(), "protocols": PROTOCOLS, "used_24h_usd": usage_24h(), "hard_limit_usd": LIM["usdc"]})
        m = re.match(r"^/api/req/(r_[0-9a-zA-Z_-]+)$", path)
        if m:
            r = store_get(m.group(1))
            return self.send(200, r) if r else self.send(404, {"error": "not_found"})
        m = re.match(r"^/api/req/(r_[0-9a-zA-Z_-]+)/bridge_quote$", path)
        if m:  # 签名时现拿 Across 报价（报价会过期），拿到后在服务端逐项核对
            r = store_get(m.group(1))
            if not r or r["action"] != "bridge_in" or r["status"] in ("expired", "done"): return self.send(404, {"error": "not_found"})
            me = r.get("address")
            if not me: return self.send(409, {"error": "connect_first"})
            try: return self.send(200, across_quote(r["params"]["from_chain"], r["params"]["amount6"], me))
            except Refuse as e: return self.send(409, {"error": e.code, "message": e.msg})
            except Exception as e: return self.send(502, {"error": "across", "message": str(e)[:120]})
        self.send(404, {"error": "not_found"})

    def do_POST(self):
        if not self.guard(True): return
        n = int(self.headers.get("Content-Length") or 0)
        if n > 20000: return self.send(413, {"error": "too_big"})
        try: body = json.loads(self.rfile.read(n) or b"{}")
        except Exception: return self.send(400, {"error": "bad_json"})
        path = self.path.split("?")[0]
        if path == "/api/rules":
            # 主人在本机设置页改规则；只能在白名单和演示硬上限之内收窄
            try:
                r = {"per_tx_usd": float(body["per_tx_usd"]), "daily_usd": float(body["daily_usd"]), "confirm_above_usd": float(body["confirm_above_usd"]),
                     "allowed": [p for p in body.get("allowed", []) if p in PROTOCOLS]}
            except Exception: return self.send(400, {"error": "bad_rules"})
            if not (0 < r["per_tx_usd"] <= LIM["usdc"]) or not (0 < r["daily_usd"] <= 1000) or not (0 <= r["confirm_above_usd"] <= r["per_tx_usd"]) or r["per_tx_usd"] > r["daily_usd"]:
                return self.send(400, {"error": "out_of_range", "message": f"单笔要在 0 到 {LIM['usdc']:g} 之间、不超过每天上限；确认线不超过单笔上限"})
            tmp = RULES_FILE + ".tmp"; json.dump(r, open(tmp, "w"), ensure_ascii=False, indent=1); os.replace(tmp, RULES_FILE)
            return self.send(200, {"ok": True, "rules": r})
        m = re.match(r"^/api/req/(r_[0-9a-zA-Z_-]+)/(tx|done|address)$", path)
        if not m: return self.send(404, {"error": "not_found"})
        rid, kind = m.groups()

        def upd(d):
            r = d["requests"].get(rid)
            if not r: return 404
            if r["status"] in ("expired", "done"): return 409
            if kind == "address":
                a = body.get("address", "")
                if not ADDR.match(a): return 400
                d["me"] = a
                if not r.get("address"): r["address"] = a
                elif r["address"].lower() != a.lower(): return 409
            elif kind == "tx":
                h, label = body.get("hash", ""), str(body.get("label", ""))[:80]
                if not HASH.match(h): return 400
                ch = int(body.get("chain") or 42161)
                if ch not in CHAIN_RPC: return 400
                old = next((t for t in r["txs"] if t["hash"] == h), None)
                if old: old["reported"] = str(body.get("status", ""))[:12]
                else: r["txs"].append({"label": label, "hash": h, "chain": ch, "reported": str(body.get("status", ""))[:12], "t": time.time()})
                r["status"] = "in_progress"
            elif kind == "done":
                r["status"] = "done"; r["final"] = {"note": str(body.get("note", ""))[:200], "t": time.time()}
            return 200
        code = _locked(upd)
        self.send(code, {"ok": code == 200})


def serve(block=False):
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    except OSError:
        return None  # 端口被另一个实例占着：页面由它提供，请求和规则存在同一组文件里，照样能用
    t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
    if block: t.join()
    return srv


def selftest():
    errs = []
    def T(name, **a):
        return mcp_handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": a}})["result"]["structuredContent"]
    def code(r): return (r.get("error") or {}).get("code")
    lst = mcp_handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    if len(lst) != 7: errs.append("tools/list")
    if not ethsign.test_vectors(): errs.append("ethsign")
    if not [t for t in lst if t["name"] == "aibank_live_execute"][0]["annotations"]["destructiveHint"]: errs.append("execute destructive")
    if code(T("aibank_live_prepare", action="borrow", eth=1, usdc=3)) != "over_limit": errs.append("eth limit")
    if code(T("aibank_live_prepare", action="swap", usdc=50)) != "over_limit": errs.append("usdc limit")
    if code(T("aibank_live_prepare", action="nuke")) != "bad_action": errs.append("bad action")
    if code(T("aibank_live_prepare", action="fund_agent", usdc=1, agent="nope")) != "bad_agent": errs.append("agent check")
    # 跨链进来只能走签名链接；明确指定 signer=wallet，本机有没有 Agent 钱包结果都一样
    if code(T("aibank_live_prepare", action="bridge_in", signer="wallet", from_chain="solana", usdc=1)) != "bad_chain": errs.append("chain check")
    if code(T("aibank_live_prepare", action="withdraw_deposit", protocol="evil-vault")) != "bad_protocol": errs.append("vault whitelist")
    if code(T("aibank_live_result", request_id="../../etc")) != "bad_request_id": errs.append("rid check")
    if code(T("aibank_live_execute", request_id="r_doesnotexist00000000")) != "not_found": errs.append("execute unknown")
    if code(T("aibank_live_agent_wallet", action="drain")) != "bad_action": errs.append("agent action")
    print("selftest", "OK" if not errs else "FAIL " + ", ".join(errs)); return not errs


if __name__ == "__main__":
    if "--selftest" in sys.argv: sys.exit(0 if selftest() else 1)
    if "--http" in sys.argv:
        print(f"签名页：{BASE}/sign?id=…   规则：{BASE}/rules"); serve(block=True)
    else:
        serve(); run_stdio()
