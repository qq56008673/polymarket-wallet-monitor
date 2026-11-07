# Binance Wallet 预测市场（PREDICT_FUN）

本模块把 Polymarket 上的 BTC/ETH「Up or Down」信号，映射到 Binance Wallet 预测市场里对应的 **PREDICT_FUN** 盘口（BSC，`chainId` 56，抵押品 USDT），并用订单簿做报价模拟。默认只报价，不下单。

官方接口以 Binance Wallet Prediction Trading REST 为准，供应商字段为 `predict_fun`：

- 市场列表：`GET /sapi/v1/w3w/wallet/prediction/market/list`（`l1Category=crypto`，`l2Category=up-down`）
- 订单簿：`GET /sapi/v1/w3w/wallet/prediction/order-book?vendor=predict_fun`
- 下单：先 `POST .../trade/get-quote` 取得 `quoteId`，再 `POST .../trade/place-order-bundle`

这些 SAPI 需要 API Key 签名。Key 只从环境变量读取，不写入 `config.json`、日志或数据库。

## 默认行为

| 配置 | 默认 | 作用 |
| --- | --- | --- |
| `binance_enabled` | `false` | 关闭时监控循环不访问 Binance |
| `binance_live_orders` | `false` | 显式打开后，`OrderGate.place` 才可能发单 |
| `binance_per_trade_cap` | `25` | 单笔名义金额上限（USDT） |
| `binance_daily_loss_cap` | `100` | 单日风险上限（USDT） |
| `binance_chain_id` | `56` | 只接受 BSC |
| `binance_collateral` | `USDT` | 只接受 USDT 抵押 |
| `binance_vendor` | `predict_fun` | 不接受其他供应商 |

`binance_live_orders` 为 true 时必须同时 `binance_enabled`。监控主循环只在 `binance_enabled` 时对链上成交做报价；只有实盘开关打开才会继续调用下单闸门。

报价规则：

- 买入吃卖盘，卖出吃买盘，价格必须落在目标价 ± `binance_max_price_gap`。
- 买入费用按份额扣除（与 Binance 报价字段一致），卖出费用按 USDT 扣除。
- 订单簿 `timestamp` 超过 `binance_quote_max_age` 秒则拒绝，不虚构价格。
- 标题需能识别资产（Bitcoin/BTC 或 Ethereum/ETH）、方向（Up/Down）和周期（如 `5m`，或 `2:00AM-2:05AM ET` 这种窗口）。
- 匹配要求供应商 `predict_fun`、链 56、抵押 USDT、周期一致，且结束时间落在容差内或信号时间落在该轮起止之间。多个候选则放弃，不猜测。

## 实盘限额

`OrderGate.place` 在发请求之前检查：

1. `binance_live_orders` 必须为 true，否则返回 `live_orders_disabled`，传输函数不会被调用。
2. 本笔名义金额不得超过 `binance_per_trade_cap`。
3. 当日已预留风险加本笔名义金额不得超过 `binance_daily_loss_cap`。买单按最坏情况把全部名义金额计入当日风险（份额可以归零）。
4. 环境变量 `BINANCE_API_KEY`、`BINANCE_API_SECRET`、`BINANCE_WALLET_ADDRESS`、`BINANCE_WALLET_ID` 必须齐全，否则 `live_credentials_missing`。缺任何一个都不会发出部分请求。

签名串是标准 HMAC-SHA256，密钥只留在内存。错误信息不会带上密钥或签名原文。

## 扫码登录：调查结论

本仓库**不实现**扫码登录。两条常见路径都无法在这个只使用标准库、且不能保存私钥的程序里可靠地完成实盘授权。

### Binance Wallet 自己的二维码登录

Binance 网页钱包可以用 Binance App 扫码登录。这是 App 内的 Keyless / Secure Auto Sign（SAS）会话，不是公开的第三方登录 API。

- 扫码确认发生在 Binance App 里，服务端会话由 Binance 自己签发。
- 预测市场实盘还要求：完成身份验证、在 App 里开通 Prediction 账户、完成 SAS 授权，并在 API 管理页打开 Prediction Trading 权限。
- 二维码登录本身不发放本模块需要的 API Key、Secret 或 `walletId`。
- 官方没有给出可供无界面服务轮询的扫码登录协议。去模拟网页扫码并截取会话，会依赖未公开接口，也会碰到私钥或会话凭证，本项目明确不做。

### WalletConnect

Binance Web3 Wallet 支持 WalletConnect v2。独立浏览器里的 DApp 可以由此弹出钱包、做 `personal_sign` 或发链上交易。Predict.fun 自己的文档也是：`GET /v1/auth/message` 取一段动态登录文案，用 EIP-191 签名后换 JWT。

这条路对「连上一个 EOA 去签 Predict 消息」是说得通的，但对「通过 Binance 预测市场 API 下单」不够：

- WalletConnect 需要 Cloud project id 和中继 WebSocket，协议包含配对、加密会话和心跳，不适合塞进当前的标准库监控进程。
- 签名得到的是钱包授权，不是 Binance SAPI 的 HMAC 密钥，也代替不了 App 里的 SAS 和 Prediction Trading 权限。
- `place-order-bundle` 要的是 `walletAddress`、`walletId` 和 `quoteId`，由已授权的 API Key 调用，而不是一笔裸的链上交易。
- 若改走 Predict.fun 原生下单，还要 API Key、EIP-712 订单签名和代币授权。那是另一套交易路径，不再是 Binance 订单簿下单。

因此实盘仍使用环境变量里的 API Key。开通步骤留在 Binance App 和开发者后台完成，程序只消费已经授权好的密钥。不要把密钥写进仓库、`config.json` 或 `.env.runtime`（后者已被 git 忽略，仅供本机守护脚本使用）。

## 和 Polymarket 模拟账户的关系

Binance 报价记在 `binance_quotes`，不进入 Polymarket 虚拟 USDC 账本。两边抵押品和手续费模型不同，不能相加后当成同一个净值。
