# 零封号官方合规通道：企业微信（WeCom）接入指南

> **为什么推荐企业微信作为长期终极方案？**
> 1. **100% 官方合规 API，彻底告别个人微信封号/踢下线风险**；
> 2. **员工不需要下载企业微信 App**：开启企业微信后台的「微工作台（微信插件）」后，所有店员只需用自己的**个人微信**扫码关注，就能在个人微信里像普通聊天一样直接收到排班催报、回复可用时间、查看高清排班图！
> 3. **无需专用挂机电脑、不怕锁屏休眠**：直接走标准 HTTPS API，哪怕装在最便宜的轻量服务器或普通电脑后台都能 7×24 稳定运行。

---

## 一、5 分钟配置步骤

### 1. 注册企业微信（个人/个体门店免费）
- 前往 [企业微信官网](https://work.weixin.qq.com/) 免费注册企业（无需营业执照即可先创建并满足 200 人以内门店排班使用）。
- 在「通讯录」中添加老板和所有店员，记下每人的 **账号（`userid`）**（例如 `Rick`、`Holly`、`Kai`、`Lam`），填入 `schedule_bot/data/roster.json` 的 `wx_name` 字段。

### 2. 开启「微信插件」（让员工直接在个人微信里使用）
- 登录企业微信管理后台 → **我的企业** → **微信插件** → 生成邀请关注二维码发给店员。
- 店员用个人微信扫码关注后，所有排班通知和报班对话都在个人微信内直接完成。

### 3. 创建自建应用（用于私聊报班、管理员审核发图）
1. 进入 **应用管理** → **自建** → **创建应用**（如命名为「门店排班助手」）。
2. 记录以下三个参数：
   - **企业 ID**（`WECOM_CORP_ID`，在「我的企业」底部查看）
   - **应用 AgentId**（`WECOM_AGENT_ID`）
   - **应用 Secret**（`WECOM_SECRET`）
3. 在应用详情页配置 **企业可信 IP**（填入运行机器的公网 IP）。

### 4. 添加门店群机器人 Webhook（用于群内精准 `@` 与群发排班图）
1. 在对应的门店群（如 `总店排班群`、`分店A工作群`）右上角点击 **添加群机器人**，复制各自的 Webhook URL。
2. 在 `.env` 中按 JSON 映射填入：
   ```env
   TRANSPORT_MODE=wecom
   WECOM_CORP_ID=wwxxxxxxxxxxxxxxxx
   WECOM_AGENT_ID=1000002
   WECOM_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxx
   WECOM_GROUP_WEBHOOKS={"总店排班群":"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx","分店A工作群":"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=yyy"}
   ```

### 5. 启动企业微信合规模式
```powershell
d:\store-arrangement\.venv\Scripts\python.exe -m schedule_bot.main --transport wecom
```

---

## 二、两种通道对比速查

| 维度 | `wxauto` 个人微信通道 + 安全护栏 | `wecom` 企业微信官方通道 |
| :--- | :--- | :--- |
| 员工使用方式 | 个人微信直接私聊/群聊 | 个人微信内通过微信插件直接收发 |
| 防封风险 | 低（需配合 20~25s 防抖 + 限频 + 熔断 + 专用老号） | **零封号风险（官方开放 API）** |
| 运行环境要求 | 需 Windows 桌面保持登录、不锁屏 | 任意机器后台常驻，不怕锁屏 |
| 业务代码改动 | **0 改动**（共用全部排班/DeepSeek/出图/跨周逻辑） | **0 改动**（一键切换 `--transport wecom`） |
