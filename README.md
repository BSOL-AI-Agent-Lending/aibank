# AI Bank：给 Agent 的授信层

Agent 钱不够时，在主人定的规则内自动借到、用掉、还上。

- 开发文档和控制台：https://bsol-ai-agent-lending.github.io/aibank/
- 在 Mac 的「终端」里装（会同时装进 Claude 桌面版、Claude Code 和终端）：

```bash
curl -fsSL https://bsol-ai-agent-lending.github.io/aibank/install.sh | sh
```

## 装上以后有什么

| 名字 | 用什么钱 | 能做什么 |
|---|---|---|
| `aibank` 连接器（沙盒） | 模拟数据，不动真钱 | 存抵押、借模型额度、自动续额度、模拟跑任务、还款 |
| `aibank-live` 连接器（真实） | Arbitrum One 上的真实资产 | 比 Aave、Morpho 利率，存款生息，抵押 ETH 借 USDC，Uniswap 兑换，跨链进来；每一笔都要你确认 |
| `aibank` 终端命令 | 同上两种 | 和连接器同一套规则、同一个 Agent 钱包 |

## 安装脚本做什么、不做什么

| 做 | 不做 |
|---|---|
| 把连接器和 `aibank` 命令放到 `~/.aibank` | 不建钱包、不碰私钥 |
| 在 `~/.zshrc` 末尾加一行 PATH | 不发交易 |
| 在 Claude 桌面版配置里加两个连接器（原文件备份成 `.bak-aibank`） | 不上传任何东西 |
| 在 Claude Code 里加同样两个（用户级） | |

要求：Mac，Python 3.9 以上（系统自带的就行）。

安装脚本里打包的就是 [`src/`](src/) 下面这些文件，都只用 Python 标准库，可以先看再装。

## 注意

这是演示版本：
- 真实连接器有演示上限：单笔 20 USDC、抵押 0.05 ETH。
- Agent 小钱包的私钥存在这台 Mac 的钥匙串里，只放小额预算。
- 主人规则存在本机文件里。
- 还没有远程连接器，要在自己电脑上装。

卸载：`aibank uninstall`。
