#!/usr/bin/env python3
"""aibank —— AI Bank 的终端命令（给 Agent 的授信层）

和 Claude、ChatGPT 里的两个连接器用的是同一套代码、同一份主人规则：
  aibank-live  真实连接器，Arbitrum 主网，真实资产
  aibank       沙盒连接器，模拟数据，不动真钱

只用 Python 标准库（3.9 以上）。装在 ~/.aibank，命令在 ~/.aibank/bin/aibank。
"""
import importlib.util, json, os, shutil, subprocess, sys, time

HOME = os.path.dirname(os.path.abspath(__file__))
LIVE_PY = os.path.join(HOME, "词元贷_真实接入", "对话连接器", "server.py")
SBX_PY = os.path.join(HOME, "词元贷_模型额度Demo", "server.py")
VERSION = "0.1.0"

HELP = """AI Bank 终端命令 v%s

开始
  aibank doctor                    检查安装、Python、Claude 和 ChatGPT 里的连接器
  aibank setup                     把两个连接器装进 Claude 桌面版、Claude Code、ChatGPT 桌面版（安装时已做过）
  aibank uninstall                 从 Claude、ChatGPT 里移除并删掉 ~/.aibank

沙盒（模拟数据，不动真钱）
  aibank sandbox status            抵押、可借额度、欠款、模型账户余额
  aibank sandbox quote 25          借 25 美元要多少服务费和利息
  aibank sandbox deposit ETH 0.5   存抵押（ETH / BTC / USDC）
  aibank sandbox draw 25           借一笔模型额度
  aibank sandbox auto on 50        打开自动续额度，每天最多 50 美元（off 关闭）
  aibank sandbox run "迁到 TypeScript" 40 0.5   模拟跑任务：40 步、每步 0.5 美元
  aibank sandbox runway            看额度还能撑多久
  aibank sandbox repay [金额]      用 USDC 还款，不填就是全部
  aibank sandbox repay-collateral  用抵押还款
  aibank sandbox withdraw ETH 0.5  取回抵押

真实资产（Arbitrum One）
  aibank rates                     比较 Aave、Morpho 的实时利率
  aibank status [地址]             余额、存款、抵押、借款、授权
  aibank rules                     看主人规则（改规则：在浏览器打开 http://localhost:8844/rules）
  aibank wallet                    看 Agent 小钱包
  aibank wallet create 0x主钱包    新建 Agent 小钱包（私钥存在这台 Mac 的钥匙串）
  aibank deposit 5 [--protocol best|aave|morpho|金库名]     存 USDC 生息
  aibank withdraw [--protocol aave|金库名]                   取回存款
  aibank borrow --eth 0.003 --usdc 3 [--protocol best|aave|morpho]   抵押 ETH 借 USDC
  aibank repay [--protocol aave|morpho]                      还清并取回抵押
  aibank swap 2                    在 Uniswap 用 2 USDC 买 ETH
  aibank revoke                    撤销给 Aave、Uniswap 的 USDC 授权
  aibank return                    Agent 钱包里的钱退回主钱包
  aibank bridge-in 8 --from base   把 Base / Optimism 上的 USDC 跨到 Arbitrum（只能用浏览器钱包签）
  aibank fund-agent 5 --agent 0x…  经 Circle 跨链把 USDC 送到 Base 上的 Agent 钱包
  aibank result r_…                查一个请求的链上结果

  会花钱的命令都先给你看要发哪几笔，你输入 y 才执行。
  有 Agent 小钱包时默认用它在本机签；加 --link 改成在浏览器钱包里签（不经过 Agent 钱包）。
""" % VERSION


def load(path, name):
    if not os.path.exists(path): die(f"找不到 {path}。重新安装：在 AI Bank 开发文档的「安装」页复制安装命令再跑一次。")
    spec = importlib.util.spec_from_file_location(name, path); m = importlib.util.module_from_spec(spec)
    argv = sys.argv; sys.argv = [path]
    try: spec.loader.exec_module(m)
    finally: sys.argv = argv
    return m


def die(msg, code=1):
    print("✗ " + msg, file=sys.stderr); sys.exit(code)


def ok(msg): print("✓ " + msg)


def jprint(d): print(json.dumps(d, ensure_ascii=False, indent=2))


def call(mod, name, **args):
    r = mod.mcp_handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {k: v for k, v in args.items() if v is not None}}})
    return r["result"]["structuredContent"]


def fail_if(r):
    if r.get("ok") is False:
        e = r.get("error") or {}
        die(e.get("message", "失败") + (f"（{e['code']}）" if e.get("code") else "") + (("\n  " + e["hint"]) if e.get("hint") else ""))
    return r


def ask(q):
    if not sys.stdin.isatty(): die("这一步要你在终端里亲自输入 y 确认，不能在脚本里自动跑。")
    try: return input(q).strip().lower() in ("y", "yes", "是", "确认")
    except (EOFError, KeyboardInterrupt): print(); return False


def opts(argv):
    pos, kw = [], {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a.startswith("--"):
            k = a[2:]
            if k in ("link", "yes"): kw[k] = True
            elif i + 1 < len(argv): kw[k] = argv[i + 1]; i += 1
            else: die(f"{a} 后面要跟一个值")
        else: pos.append(a)
        i += 1
    return pos, kw


def num(v, what):
    try: return float(v)
    except (TypeError, ValueError): die(f"{what} 要是数字，现在是「{v}」")


# ------------------------------------------------------------------ 真实资产
def show_view(v):
    if not v: return
    w = v.get("wallet", {}); a = v.get("aave", {}); m = v.get("morpho", {})
    print(f"  钱包 {v.get('address')}（{v.get('chain')}）")
    print(f"    ETH {w.get('ETH')}   WETH {w.get('WETH')}   USDC {w.get('USDC')}")
    if a.get("deposit_USDC") or a.get("collateral_WETH") or a.get("debt_USDC"):
        print(f"  Aave：存款 {a.get('deposit_USDC')} USDC，抵押 {a.get('collateral_WETH')} WETH，借款 {a.get('debt_USDC')} USDC"
              + (f"，健康度 {a['health_factor']}" if a.get("health_factor") else ""))
    vd = {k: x for k, x in (m.get("vault_deposits_USDC") or {}).items() if x}
    for k, x in vd.items(): print(f"  {k}：存款 {x} USDC")
    if m.get("collateral_WETH") or m.get("debt_USDC"):
        print(f"  Morpho 市场：抵押 {m.get('collateral_WETH')} WETH，借款 {m.get('debt_USDC')} USDC")
    al = {k: x for k, x in (v.get("allowances") or {}).items() if x}
    if al: print("  授权：" + "，".join(f"{k} {x}" for k, x in al.items()))


def cmd_rates(L):
    r = fail_if(call(L, "aibank_live_rates"))
    print("存 USDC（年化）")
    for x in r["deposit_usdc"]: print(f"  {x['apy'] * 100:5.2f}%  {x['name']}" + (f"  可取流动性 ${x['liquidity_usd']:,}" if x.get("liquidity_usd") else ""))
    print("借 USDC（年化）")
    for x in r["borrow_usdc"]: print(f"  {x['apy'] * 100:5.2f}%  {x['name']}" + (f"  可借流动性 ${x['liquidity_usd']:,}" if x.get("liquidity_usd") else ""))
    for k, ns in (r.get("notes") or {}).items():
        for n in ns: print("  注意：" + n)


def cmd_status(L, pos):
    r = fail_if(call(L, "aibank_live_status", address=pos[0] if pos else None))
    show_view(r.get("now") or r)


def cmd_rules(L):
    r = fail_if(call(L, "aibank_live_rules"))
    for k, v in r["rules"].items(): print(f"  {k.replace('_usd', '（美元）')}：{'、'.join(v) if isinstance(v, list) else v}")
    print(f"  过去 24 小时已用：${r['used_24h_usd']}")
    print("  改规则：先跑 aibank serve，再在浏览器打开 http://localhost:8844/rules（只在这台电脑上能打开）")


def cmd_wallet(L, pos):
    if pos and pos[0] == "create":
        if len(pos) < 2: die("用法：aibank wallet create 0x你的主钱包地址")
        print("这会在这台 Mac 上新建一把真实的私钥，存进钥匙串，不上传。")
        print(f"Agent 钱包里的钱只能退回主钱包 {pos[1]}。只放小额预算。")
        if not ask("确认新建吗？输入 y 确认："): die("没建。", 0)
        r = fail_if(call(L, "aibank_live_agent_wallet", action="create", main_address=pos[1]))
    else:
        r = fail_if(call(L, "aibank_live_agent_wallet", action="show"))
        if not r.get("exists"):
            print("还没有 Agent 小钱包。建一个：aibank wallet create 0x你的主钱包地址"); return
    ok(f"Agent 钱包 {r['agent_wallet']}（主钱包 {r['main_wallet']}）")
    print("  私钥：" + r["key_storage"])
    show_view(r.get("now"))
    print("  " + r["fund"])


ACTION = {"deposit": "deposit", "withdraw": "withdraw_deposit", "borrow": "borrow", "repay": "repay", "swap": "swap",
          "revoke": "revoke", "return": "return_to_main", "bridge-in": "bridge_in", "fund-agent": "fund_agent"}


def cmd_action(L, verb, pos, kw):
    a = {"action": ACTION[verb], "protocol": kw.get("protocol"), "address": kw.get("address")}
    if verb in ("deposit", "swap", "bridge-in", "fund-agent"):
        if not pos: die(f"要写金额，比如：aibank {verb} 5")
        a["usdc"] = num(pos[0], "金额")
    if verb == "borrow":
        a["eth"] = num(kw.get("eth"), "--eth"); a["usdc"] = num(kw.get("usdc"), "--usdc")
    if verb == "bridge-in": a["from_chain"] = kw.get("from", "base")
    if verb == "fund-agent": a["agent"] = kw.get("agent")
    ag = call(L, "aibank_live_agent_wallet", action="show")
    a["signer"] = "wallet" if (kw.get("link") or verb == "bridge-in" or not ag.get("exists")) else "agent"
    r = fail_if(call(L, "aibank_live_prepare", **a))
    if r.get("why"): print("为什么选它：" + r["why"])
    print("要做的事：" + r["summary"])
    ru = r.get("rules") or {}
    if ru.get("this_needs_extra_confirm"): print(f"⚠ 这笔超过主人定的确认线，要多确认一次。")
    if a["signer"] == "agent":
        print(f"用 Agent 钱包 {r['agent_wallet']} 在本机签名" + (f"，第一笔：{r['first_step']}" if r.get("first_step") else ""))
        def drop(msg):  # 没确认：作废这个请求，不占每天额度
            L._locked(lambda d: d["requests"][r["request_id"]].update({"status": "expired"})); die(msg, 0)
        if not sys.stdin.isatty(): drop("这一步要你在终端里亲自输入 y 确认，不能在脚本里自动跑。没执行。")
        if not ask("确认执行吗？输入 y 确认："): drop("没执行，一笔都没发。")
        conf = None
        if ru.get("this_needs_extra_confirm"):
            if not ask("这笔超过确认线，再输入一次 y："): drop("没执行，一笔都没发。")
            conf = True
        print("执行中，每一笔等链上回执……")
        x = call(L, "aibank_live_execute", request_id=r["request_id"], confirmed=conf)
        for t in x.get("transactions", []): print(f"  {'✓' if t['onchain'] == '成功' else '✗'} {t['step']}  {t['arbiscan']}")
        if x.get("ok"): ok(x.get("message", "完成"))
        else: print("✗ " + (x.get("message") or (x.get("error") or {}).get("message", "失败")))
        show_view(x.get("now")); return
    # 浏览器钱包签：开本机签名页，等签完
    srv = L.serve()
    print(f"在装了钱包插件的浏览器里打开（30 分钟有效）：\n  {r['sign_url']}")
    if shutil.which("open") and not os.environ.get("AIBANK_NO_BROWSER"): subprocess.run(["open", r["sign_url"]], check=False)
    if srv is None: print("（签名页由另一个已经在运行的 AI Bank 提供，比如 Claude 里的连接器。）")
    print("签完会在这里显示结果。按 Ctrl+C 不等了（之后用 aibank result " + r["request_id"] + " 查）。")
    seen = 0
    try:
        while True:
            time.sleep(4)
            x = call(L, "aibank_live_result", request_id=r["request_id"])
            txs = x.get("transactions") or []
            for t in txs[seen:]:
                print(f"  {'✓' if t.get('onchain') == '成功' else '·'} {t.get('label')}  {t.get('onchain', '')}  {t.get('explorer', '')}")
            seen = len(txs)
            st = x.get("status")
            if st in ("done", "expired"):
                ok("全部完成") if st == "done" else print("✗ 过期了，重新来一次")
                show_view(x.get("now")); return
    except KeyboardInterrupt:
        print("\n不等了。请求还在，之后用 aibank result " + r["request_id"] + " 查。")


def cmd_result(L, pos):
    if not pos: die("用法：aibank result r_…")
    jprint(fail_if(call(L, "aibank_live_result", request_id=pos[0])))


# ------------------------------------------------------------------ 沙盒
def cmd_sandbox(pos):
    S = load(SBX_PY, "aibank_sandbox_srv")
    sub = pos[0] if pos else "status"; p = pos[1:]
    if sub == "status": r = call(S, "aibank_status")
    elif sub == "quote": r = call(S, "aibank_quote", amount_usd=num(p[0], "金额") if p else None)
    elif sub == "deposit":
        if len(p) < 2: die("用法：aibank sandbox deposit ETH 0.5")
        r = call(S, "aibank_deposit_collateral", asset=p[0].upper(), amount=num(p[1], "数量"))
    elif sub == "withdraw":
        if len(p) < 2: die("用法：aibank sandbox withdraw ETH 0.5")
        r = call(S, "aibank_withdraw_collateral", asset=p[0].upper(), amount=num(p[1], "数量"))
    elif sub == "draw":
        if not p: die("用法：aibank sandbox draw 25")
        r = call(S, "aibank_draw", amount_usd=num(p[0], "金额"), task=p[1] if len(p) > 1 else "终端里借的")
    elif sub == "auto":
        on = bool(p) and p[0] in ("on", "开")
        r = call(S, "aibank_set_auto_topup", on=on, max_per_day_usd=num(p[1], "每天上限") if on and len(p) > 1 else None)
    elif sub == "run":
        if not p: die('用法：aibank sandbox run "任务名" 40 0.5')
        r = call(S, "aibank_run_task", task=p[0], steps=num(p[1], "步数") if len(p) > 1 else None, cost_per_step_usd=num(p[2], "每步花费") if len(p) > 2 else None)
    elif sub == "runway": r = call(S, "aibank_runway")
    elif sub == "repay": r = call(S, "aibank_repay", amount_usd=num(p[0], "金额") if p else None)
    elif sub == "repay-collateral": r = call(S, "aibank_repay_with_collateral")
    else: die(f"沙盒里没有「{sub}」。看全部命令：aibank help")
    jprint(fail_if(r))


# ------------------------------------------------------------------ 安装
DESKTOP_CFG = os.path.expanduser("~/Library/Application Support/Claude/claude_desktop_config.json")


def servers():
    py = os.environ.get("AIBANK_PY") or sys.executable
    return {"aibank": {"command": py, "args": [SBX_PY, "--stdio"]}, "aibank-live": {"command": py, "args": [LIVE_PY, "--stdio"]}}


# ChatGPT 桌面版和 Codex 共用 ~/.codex/config.toml，只认本机连接器从这里加（网页版 ChatGPT 读不到）。
# 用它们自带的 codex 命令写配置，不手改 TOML；ChatGPT 桌面版里自带一份。
CODEX_APPS = ["/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
              os.path.expanduser("~/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")]


def codex_bin():
    return shutil.which("codex") or next((p for p in CODEX_APPS if os.path.exists(p)), None)


def cmd_setup(quiet=False):
    done = []
    # Claude 桌面版
    if os.path.isdir(os.path.dirname(DESKTOP_CFG)):
        cfg = {}
        if os.path.exists(DESKTOP_CFG):
            try: cfg = json.load(open(DESKTOP_CFG, encoding="utf-8"))
            except ValueError: die(f"{DESKTOP_CFG} 不是合法的 JSON，没敢改。修好后再跑 aibank setup。")
            shutil.copy2(DESKTOP_CFG, DESKTOP_CFG + ".bak-aibank")
        cfg.setdefault("mcpServers", {}).update(servers())
        tmp = DESKTOP_CFG + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f: json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, DESKTOP_CFG)
        done.append("Claude 桌面版（重启 Claude 后生效）")
    # Claude Code
    cc = shutil.which("claude")
    if cc:
        for n, s in servers().items():
            subprocess.run([cc, "mcp", "remove", n, "--scope", "user"], capture_output=True)
            r = subprocess.run([cc, "mcp", "add", n, "--scope", "user", "--", s["command"], *s["args"]], capture_output=True, text=True)
            if r.returncode != 0: print(f"  Claude Code 里加 {n} 没成功：{(r.stderr or r.stdout).strip()[:200]}")
        done.append("Claude Code（新开的 claude 会话里生效）")
    # ChatGPT 桌面版 / Codex
    cx = codex_bin()
    if cx:
        cfg = os.path.join(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"), "config.toml")
        if os.path.exists(cfg): shutil.copy2(cfg, cfg + ".bak-aibank")
        bad = 0
        for n, s in servers().items():
            r = subprocess.run([cx, "mcp", "add", n, "--", s["command"], *s["args"]], capture_output=True, text=True)
            if r.returncode != 0: bad += 1; print(f"  ChatGPT 里加 {n} 没成功：{(r.stderr or r.stdout).strip()[:200]}")
        if not bad: done.append("ChatGPT 桌面版和 Codex（重启 ChatGPT 后生效）")
    if done: ok("两个连接器已装进：" + "、".join(done))
    else: print("没找到 Claude 桌面版、Claude Code 或 ChatGPT 桌面版。装好其中一个后，再跑一次 aibank setup。")


def cmd_doctor():
    good = True
    def line(flag, msg):
        nonlocal good; good &= flag; print(("✓ " if flag else "✗ ") + msg)
    line(sys.version_info >= (3, 9), f"Python {sys.version.split()[0]}（要 3.9 以上）")
    line(os.path.exists(LIVE_PY) and os.path.exists(SBX_PY), f"连接器文件在 {HOME}")
    for p, n in ((SBX_PY, "沙盒连接器"), (LIVE_PY, "真实连接器")):
        r = subprocess.run([sys.executable, p, "--selftest"], capture_output=True, text=True, env={**os.environ, "AIBANK_PORT": "0"})
        line(r.returncode == 0, f"{n}自检" + ("" if r.returncode == 0 else "：" + (r.stdout + r.stderr).strip()[-200:]))
    if os.path.exists(DESKTOP_CFG):
        try: m = json.load(open(DESKTOP_CFG, encoding="utf-8")).get("mcpServers", {})
        except ValueError: m = {}
        line("aibank" in m and "aibank-live" in m, "Claude 桌面版里有 aibank、aibank-live")
    else: print("· 没装 Claude 桌面版（可以只用 Claude Code 或终端命令）")
    cc = shutil.which("claude")
    if cc:
        r = subprocess.run([cc, "mcp", "list"], capture_output=True, text=True)
        line("aibank-live" in r.stdout, "Claude Code 里有 aibank、aibank-live")
    else: print("· 没装 Claude Code（可以只用 Claude 桌面版或终端命令）")
    cx = codex_bin()
    if cx:
        r = subprocess.run([cx, "mcp", "list", "--json"], capture_output=True, text=True)
        try: names = {s["name"] for s in json.loads(r.stdout)}
        except (ValueError, TypeError, KeyError): names = set()
        line({"aibank", "aibank-live"} <= names, "ChatGPT 桌面版 / Codex 里有 aibank、aibank-live")
    else: print("· 没装 ChatGPT 桌面版或 Codex（可选）")
    print("一切正常。" if good else "有问题：照上面 ✗ 的提示处理，或重新跑安装命令。")


def cmd_uninstall():
    if not ask(f"从 Claude、ChatGPT 里移除两个连接器，并删掉 {HOME}？输入 y 确认："): die("没动。", 0)
    if os.path.exists(DESKTOP_CFG):
        try:
            cfg = json.load(open(DESKTOP_CFG, encoding="utf-8"))
            for n in ("aibank", "aibank-live"): cfg.get("mcpServers", {}).pop(n, None)
            json.dump(cfg, open(DESKTOP_CFG, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        except ValueError: pass
    cc = shutil.which("claude")
    if cc:
        for n in ("aibank", "aibank-live"): subprocess.run([cc, "mcp", "remove", n, "--scope", "user"], capture_output=True)
    cx = codex_bin()
    if cx:
        for n in ("aibank", "aibank-live"): subprocess.run([cx, "mcp", "remove", n], capture_output=True)
    agent =os.path.join(os.path.dirname(LIVE_PY), "agent.json")
    if os.path.exists(agent):
        a = json.load(open(agent)); print(f"注意：Agent 钱包 {a['address']} 的私钥还在钥匙串里（服务名 aibank-agent-wallet）。钱包里有钱的话，先 aibank return 退回主钱包。")
    shutil.rmtree(HOME, ignore_errors=True)
    ok("已卸载。终端里 PATH 那一行可以从 ~/.zshrc 删掉（# AI Bank 下面那行）。")


def main():
    try: sys.stdout.reconfigure(line_buffering=True)
    except Exception: pass
    argv = sys.argv[1:]
    if not argv or argv[0] in ("help", "-h", "--help"): print(HELP); return
    verb, (pos, kw) = argv[0], opts(argv[1:])
    if verb in ("version", "--version"): print("aibank " + VERSION); return
    if verb == "setup": return cmd_setup()
    if verb == "doctor": return cmd_doctor()
    if verb == "uninstall": return cmd_uninstall()
    if verb == "sandbox": return cmd_sandbox(argv[1:])
    if verb == "serve":
        L = load(LIVE_PY, "aibank_live_srv")
        print("签名页和规则页：http://localhost:8844/rules （按 Ctrl+C 关掉）")
        try: L.serve(block=True)
        except KeyboardInterrupt: print()
        return
    known = {"rates", "status", "rules", "wallet", "result", *ACTION}
    if verb not in known: die(f"没有「{verb}」这个命令。看全部命令：aibank help")
    L = load(LIVE_PY, "aibank_live_srv")
    if verb == "rates": return cmd_rates(L)
    if verb == "status": return cmd_status(L, pos)
    if verb == "rules": return cmd_rules(L)
    if verb == "wallet": return cmd_wallet(L, pos)
    if verb == "result": return cmd_result(L, pos)
    return cmd_action(L, verb, pos, kw)


if __name__ == "__main__":
    main()
