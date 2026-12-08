# OutreachForge · 开发信自动化

从 EasyGlobal AI 数字员工拆出的独立 Agent Skill 和 Python 命令行工具。支持候选名单筛选、由 Agent 起草个性化开发信、冻结预览、批准后批量 SMTP 提交，以及回执与人工反馈复盘。

## 安装

需要 Python 3.11 或更高版本。克隆仓库后在根目录安装依赖。作为 Skill 使用时，把整个 `outreachforge` 文件夹放进宿主支持的 Skills 目录，支持显式调用的工具可以使用 `$outreachforge`。

```sh
python -m pip install -r requirements.txt
```

> 用 $outreachforge 根据我的客户名单和产品规格书起草开发信。每家公司选一个合适的采购或转接入口，按已确认的语言写，先展示完整预览。

## 先运行离线示例

以下命令适用于 Git 克隆目录。示例地址使用保留域 `example.test`，用于练习名单筛选和文案格式。 [示例名单](examples/leads.csv) · [示例消息](examples/messages.json)

```sh
python scripts/outreach.py intake --leads examples/leads.csv --output .outreachforge/intake.json
```

`intake` 依据候选人的角色与公司归属给出 `selected`、`held` 和待核对项。主题及正文由宿主 Agent 或用户根据实际资料写入消息清单。 Skill 无需预置模型 API 密钥或 EasyGlobal 工作台。

## 配置发件邮箱并冻结预览

预设服务商为 Gmail、网易 163、网易 126 和 QQ 邮箱。各服务商的 SMTP 或应用密码需在发件账号中启用。配置命令在终端隐藏输入授权码，只做 TLS 和登录验证。

```sh
python scripts/gmail.py configure-smtp --provider gmail --sender YOUR_EMAIL
python scripts/gmail.py status
python scripts/gmail.py prepare --manifest /path/to/private/messages.json
```

`prepare` 在本地生成完整预览、`batch_id` 和 `sha256`。清单格式见示例，每条消息包含 `to`、`subject`、`text`，可另填 `cc`、`bcc`、`html`、`attachments` 和 `inline_images`。附件路径可相对清单所在目录，内嵌图填 `path` 和 `cid` 并在 HTML 用对应的 `cid:` 引用。

## 批准后发送

核对当前批次的发件地址、收件范围、全文与附件，获得实际发送批准后再执行。哈希用于确定批准的是哪个版本。状态已落盘的批次只核对回执。

```sh
python scripts/gmail.py send --batch BATCH_ID --approved-sha256 APPROVED_HASH
python scripts/outreach.py review --batch BATCH_ID
```

工具在发件前校验 To、Cc 和 Bcc 的域名 MX，逐封登记 SMTP 回执与 Message-ID。发送中出现失败或结果未知时停批。回复、拒绝和退信可用 `feedback` 追加证据。同一配置的已登记永久退信和拒绝地址会阻断后续发送。 [结果与反馈说明](references/review.md)

配置、授权码、快照和回执默认放在用户主目录的 `~/.outreachforge/`。可在子命令之前传入 `--config` 为不同发件账号配置私有目录。此版本使用直连 SMTP 与手动反馈。网页发件、Microsoft OAuth、自动 IMAP 退信对账和 CRM 同步需要各自的宿主集成。

## 验证

```sh
python -m pip install pytest
python -m pytest -q
```

测试使用虚构名单和模拟 DNS、SMTP。
