# AI Bank 真实连接器：一个入口（在 Claude 对话里操作真实资产）

> 2026-11-30 v0.2。Arbitrum 主网，真实资产。在复制的 Arbitrum、Base 主网上走通了所有路径；跨链的另一头（Across 在 Arbitrum 上打款、Circle 在 Base 上铸币）只有真实主网上才会发生。

## 怎么用

只装这一个连接器。在 Claude 对话里说一句话，比如「把 10 USDC 存进收益最高的借贷协议」，连接器会：

1. **找协议**：比较 Aave 和 Morpho 的实时利率，选一个，并说明原因（「选 Morpho 金库 Gauntlet USDC Prime：年化 5.49%；对比 Aave 4.49%……」）。你指定了协议，就按你的来，但会提醒哪个更划算。
2. **审查**：只用白名单里的协议和合约地址，不在白名单的直接拒绝。
3. **查主人规则**：单笔上限、每天上限、允许哪些协议；超出就拒绝，并说明原因。
4. **生成签名链接**（http://localhost:8844/sign?id=…，30 分钟有效）：在装了钱包插件的浏览器里打开，一步一个按钮，在钱包里确认；授权只给这一次的金额，上链后自动进到下一步。超过确认线的，要先勾选「我确认」。
5. **查结果**：回到对话说「签完了」，Claude 按各链的回执告诉你每笔成没成功、跨链到没到、现在的余额和仓位。

连接器只读链上数据、只生成交易：**不碰私钥、不代签、不发交易**。只做存款、借贷、兑换、跨链，不做合约交易。

## Agent 小钱包：在对话里点确认就执行（v0.3，2026-11-30）

不想每次开浏览器签名时用。给 Agent 单独开一个小钱包，放一小笔预算：

1. 在 Claude 里说「帮我建一个 Agent 钱包，主钱包是 0x…」→ 连接器在本机生成密钥，存进 **macOS 钥匙串**（不上传、不写进命令参数），记下主钱包地址。
2. 从主钱包往 Agent 钱包转一小笔预算（几 USDC + 约 0.002 ETH 付手续费），只需要这一次。
3. 之后说「把 2 USDC 存进收益最高的」→ Claude 讲清选哪家、为什么、要发哪几笔，问你「确认吗」→ 你说确认、在弹出的确认框里点「允许」→ 连接器在本机签名发出，按链上回执汇报。

| 护栏 | 怎么做到 |
|---|---|
| 不确认不执行 | 先 `aibank_live_prepare` 预览，用户确认后才 `aibank_live_execute`；执行工具标为「会花钱」，客户端会弹确认框 |
| 超过确认线要明说 | 超过主人定的确认线，必须带 `confirmed=true`，否则拒绝 |
| 只用白名单合约 | 每笔发出前核对目标地址在白名单里，不在就不发 |
| 主人规则照样管 | 单笔、每天、允许的协议，和签名链接模式同一套 |
| 钱只能退回主钱包 | `return_to_main` 只往建钱包时登记的主钱包转 |
| 损失有上限 | Agent 钱包里只放小额预算 |

签名用 `ethsign.py`（只用 Python 标准库实现 Keccak-256、secp256k1、EIP-1559），和 Foundry 的 `cast mktx` 签出来逐字节一致（两笔对照）。

已知限制：私钥在这台电脑的钥匙串里，能动这台电脑、有命令行权限的程序理论上读得到；所以只放小额。正式版要换成智能合约钱包 + 链上会话密钥。跨链进来（bridge_in）要在别的链签名，仍走签名链接。

测试（分叉 Arbitrum 主网，测试密钥，往 Agent 钱包放 0.05 ETH、30 USDC）：存进收益最高的（选 Morpho 金库）2 笔 → 取回 1 笔 → Aave 借 4 笔 → 兑换 2 笔 → Aave 还款取回 4 笔 → Morpho 借 4 笔 → Morpho 还款取回 4 笔 → 超过确认线没带 confirmed 被拒、带上后 2 笔 → 取回 1 笔 → 单笔超上限、主人没允许的协议被拦 → 用 Agent 执行签名链接请求被拒 → 同一请求执行两次被拒 → 退回主钱包 2 笔（剩 0.00018 ETH）。全部按链上回执成功。

## 工具

| 工具 | 做什么 | 只读 |
|---|---|---|
| `aibank_live_status` | 读钱包余额，Aave 和 Morpho 的存款、抵押、借款，授权 | 是 |
| `aibank_live_rates` | 比较白名单里各协议的实时利率（存 USDC、借 USDC） | 是 |
| `aibank_live_rules` | 读主人规则和过去 24 小时已用多少 | 是 |
| `aibank_live_prepare` | 一个入口：选协议 → 审查 → 查规则 → 生成签名链接 | 不发交易 |
| `aibank_live_result` | 查一个签名请求：每笔的链上回执、跨链状态、现在的仓位 | 是 |

`aibank_live_prepare` 的动作：

| action | 参数 | 做什么 |
|---|---|---|
| `deposit` | `usdc`、`protocol`=best / aave / morpho / 金库名 | 存 USDC 生息；best 选收益最高的 |
| `withdraw_deposit` | `protocol`=aave / 金库名 | 取回全部存款 |
| `borrow` | `eth`、`usdc`、`protocol`=best / aave / morpho | 抵押 ETH 借 USDC；best 选利率最低、可借流动性够的 |
| `repay` | `protocol`=aave / morpho | 还清 → 取回抵押 → WETH 换回 ETH（最后一步可跳过） |
| `swap` | `usdc` | 在 Uniswap 用 USDC 买 ETH，成交时再报价，少 1% 以上不成交 |
| `revoke` | — | 撤销给 Aave、Uniswap 的 USDC 授权 |
| `fund_agent` | `usdc`、`agent` | 经 Circle 官方跨链把 USDC 送到 Base 上的 Agent 钱包（Coinbase 等 Agent 钱包只在 Base 上能自主花钱） |
| `bridge_in` | `from_chain`=base / optimism、`usdc` | 经 Across 把别的链上的 USDC 跨到 Arbitrum；在来源链上签 |

## 白名单（写死在 server.py 和 签名.html 里，2026-11-30 在链上核对过）

| 协议 | 地址 | 怎么核对的 |
|---|---|---|
| Aave V3 Pool | `0x794a61358D6845594F94dc1DB02A252b5b4814aD` | 官方 MCP 返回 + 链上读回 |
| USDC / aUSDC / WETH / aWETH / USDC 借款凭证 | `0xaf88…5831` / `0x724d…C637` / `0x82aF…Bab1` / `0xe50f…28c8` / `0xf611…41A6` | 链上读 `UNDERLYING_ASSET_ADDRESS`、`getReserveData` |
| Morpho Blue | `0x6c247b1F6182318877311737BaC0844bAa518F5e` | 金库的 `MORPHO()` 都指向它 |
| Morpho 市场 WETH→USDC | `0xca83d02b…642c`（预言机 `0x282F…71A2`，利率模型 `0x66F3…06DA`，最高 86%） | 按市场参数算出的编号和链上 `idToMarketParams` 一致 |
| Morpho 金库 Gauntlet USDC Prime | `0x7c574174DA4b2be3f705c6244B4BfA0815a8B3Ed` | `asset()` 是 USDC、`MORPHO()` 是上面的 Morpho |
| Morpho 金库 Gauntlet USDC Core | `0x7e97fa6893871A2751B5fE961978DCCb2c201E65` | 同上 |
| Uniswap V3 SwapRouter02 / QuoterV2 | `0x68b3…Fc45` / `0x61fF…B21e` | 第二笔真实交易用过 |
| Circle CCTP V2 TokenMessenger | `0x28b5a0e9C621a5BadaA536219b3a228C8168cf5d` | 链上读到本链是域 3、Base（域 6）已登记 |
| Across 存款合约（Base / Optimism） | `0x09aea4b2…EC64` / `0x6f26Bf09…0281` | Across 官方接口返回，Base 上有合约代码 |

不进白名单的：Morpho「Steakhouse High Yield USDC」（名字写着高收益，风险偏高）；Morpho 其他市场（查询结果里混着异常市场）。

## 主人规则

在本机设置页 http://localhost:8844/rules 改（只在这台电脑上能打开，别的网站改不了）。默认：单笔 $20、每天 $50（按 24 小时滚动）、超过 $10 要多确认一次、五个协议都允许。规则只能在白名单和演示硬上限（单笔 20 USDC、抵押 0.05 ETH）之内再收窄。Agent 只能用 `aibank_live_rules` 读。

限制：规则存在本机文件 `rules.json` 里，能动这台电脑的人（包括有命令行权限的 Agent）都改得到。正式版要放进 Agent 智能合约钱包的规则模块，写在链上。

## 文件

| 文件 | 说明 |
|---|---|
| `server.py` | 连接器。`--stdio` 给 Claude 用，同时在本机 8844 端口开签名页和规则页；`--http` 只开页面；`--selftest` 自检。只用 Python 标准库 |
| `签名.html` | 签名页 |
| `规则.html` | 主人规则设置页 |
| `requests.json`、`rules.json` | 运行时生成，不进 Git |

环境变量：`AIBANK_RPC`（Arbitrum）、`AIBANK_BASE_RPC`、`AIBANK_OP_RPC`、`AIBANK_PORT`（默认 8844）、`AIBANK_IRIS`、`AIBANK_ACROSS`、`AIBANK_MORPHO_MCP`。

已经装进 Claude 桌面版（`claude_desktop_config.json` 里的 `aibank-live`）和终端 Claude Code（用户级）。**改完连接器要重启 Claude 桌面版、新开终端里的 `claude`，才会加载新版。**

## 测试记录（2026-11-30，分叉的 Arbitrum 和 Base 主网，用你的真实地址）

| 场景 | 结果 |
|---|---|
| 「把 5 USDC 存进收益最高的」 | 选 Morpho 金库 Gauntlet USDC Prime（5.49%，对比 Aave 4.49%、Gauntlet Core 5.19%）；授权 5 → 存入，拿到 4.999999 份；取回全部，USDC 回到 10.563132 |
| 指定存 Aave 10.5 USDC（超过 $10 确认线） | 没勾选时按钮是灰的，强行调用也被拦下，一笔没发；勾选后存入（钱包里旧授权还够，没出授权那步）；取回全部 |
| 从 Base 跨 8 USDC 进来再存入 | 页面切到 Base，授权 8 USDC 给 Across → 发出存款，两笔都按 Base 上的回执核对为成功；Across 报价到账 7.993285 USDC。**Arbitrum 上的到账是在分叉链上用转账模拟的**（真实环境由 Across 打款）。之后存 7.99 USDC，自动选到 Morpho 金库 |
| 单笔超 | 规则单笔 $5，存 6 → 「这笔 $6 超过主人定的单笔上限 $5」 |
| 每天超 | 每天 $35、已用 $31.49，再存 5 → 「过去 24 小时已用 $31.49，再加这笔 $5 会超过每天上限 $35」 |
| 协议没允许 | 去掉 Morpho 和 Uniswap：指定存 Morpho → 「主人规则没允许用 Morpho」；收益最高 → 改选 Aave 并说明 Morpho 不在允许范围；兑换 → 「主人规则没允许用 Uniswap V3」 |
| 规则页保护 | 单笔设成 50（超过硬上限 20）→ 不保存；别的网站发来改规则 → 403 |
| 白名单外 | 取回「steakhouse-high-yield」金库、从 BSC 跨链 → 都拒绝 |
| Morpho 借还（指定 Morpho，理由里提醒 Aave 利率更低） | 换 WETH（用上钱包里原有的 0.0018 WETH）→ 授权 → 存抵押 → 借 3 USDC，4 笔成功；还款：授权 3.003011 → 按份额还清 → 取回抵押 → 换回 ETH，借款份额归零 |
| 送 USDC 到 Base 上的 Agent 钱包 | 授权 → Circle 跨链送出，在分叉链上执行成功、USDC 正确扣减；Base 上的自动到账只有真实主网才会发生 |

已知小问题：
- 还 Morpho 借款时，授权比实际还款多了约 0.003 USDC（留出利息余量），会留下一点授权。
- 抵押借款时，钱包里原有的 WETH 会被一起用作抵押，还款最后一步再一起换回 ETH；签名页都写明了。
