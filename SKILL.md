---
name: outreachforge
description: >-
  Use when preparing B2B development emails, selecting contacts from a company
  list, personalizing drafts from verified product and customer facts, or
  submitting and reviewing an approved SMTP batch. 适用于外贸开发信、名单筛选、预览发件和回执复盘。
---

# OutreachForge · 开发信

## 名单与内容

1. 接受用户明确指定的收件人或已有候选名单。已有最终名单按指定范围使用。候选名单用 `scripts/outreach.py intake`，按企业识别键核对归属，再按采购、销售、客服、业务相关技术人员、相关主管、老板选入口。更高层级存在冲突、同级有多名候选或缺语言时保留待确认。已有客户按维护任务处理。 [名单字段](references/recipients.md)
2. 从用户提供的资料或可用的客户历史与知识库工具取得实际依据。内容围绕客户真实业务与产品展开，明确发件人身份和联系目的。产品规格、认证、交期及历史联系时间取自已核实材料。按用户、联系人或活动中已明确的语言起草。客户历史、退订或退信状态看不到时说明这次能核对的范围。 [开发信模板](references/email-templates.md)
3. 仅写草稿时展示完整主题、正文、签名和附件信息。需要 SMTP 发件时按独立 CLI 配置实际发件账号，生成每位收件人的 `messages` 清单，再用 `prepare` 冻结并展示发件地址、全部收件地址、每封内容及附件。客户背景可以留在 `context`，正文单独填 `text` 或 `html`。 [安装与命令](README.md)

## 批次发送和复盘

4. 用户明确同意实际内容和收件范围后，才把该批次 ID 及哈希传给 `send`。内容、目标、发件账号或附件变动时重新冻结并预览。SMTP 预检全部收件域的 MX，核对状态和回执。CLI 输出原生 Message-ID，并对同一批次保留唯一的尝试记录。
5. 遇明确失败、退信或结果未知时回读批次，保留已取得的逐封记录。结果不确定先检查发件端记录或收件方证据。渠道接受仅表示 SMTP 服务已受理。收到用户提供的回复、拒绝或退信证据时，用 `feedback` 登记并用 `review` 核对。 [反馈和复盘](references/review.md)

当运行环境只有生成文本的能力时，交付草稿及尚缺的实际核验信息。网页发件、自动 IMAP 对账和工作台入库属于各宿主自己的集成。
