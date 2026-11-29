# OmniAble 订单核验在 AgentArts Runtime 上运行

[TASK-048 / Issue #68](https://github.com/IweirdoI/OmniAble/issues/68) 的首条 Runtime 链路复用项目资料中的虚构 DEMO-01。云端 LangGraph 读取版本化来源、核对订单字段并返回差异、来源版本、请求 ID 和运行 ID。来源缺失或版本过期时停止核验。用户在项目资料中可主动发起云端核验，结果供复核，提交动作仍由订单练习处理。

## 本地验证

从仓库根目录运行。独立环境安装华为云 SDK 0.1.11 和项目使用的 LangGraph。默认探针只验证 LangGraph，`--sdk-local` 通过官方 SDK 的 ASGI 应用验证 `/ping`、`/invocations` 和四条固定样例。

```powershell
python -m venv .work/agentarts-venv
./.work/agentarts-venv/Scripts/python.exe -m pip install -r deploy/agentarts/requirements.txt
./.work/agentarts-venv/Scripts/python.exe scripts/probe_agentarts.py
./.work/agentarts-venv/Scripts/python.exe scripts/probe_agentarts.py --sdk-local
```

## 账号到位后

1. 从 [AgentArts 产品页](https://www.huaweicloud.com/product/agentarts.html?utm_source=zgcompetition) 的 Runtime 入口进入 [西南贵阳一控制台](https://console.huaweicloud.com/agentarts/?region=cn-southwest-2)。在「资源与订阅」读目标账号的开通状态与剩余额度，再查「授权管理」中的云服务及模型授权，以及知识库、工具和评估入口。体验版开通会同步启用 CU 按需计费，额度与费用按实际账号核对。[成长地图](https://support.huaweicloud.com/agentarts/index.html) · [服务开通与套餐说明](https://support.huaweicloud.com/qs-agentarts/agentarts_04_0000.html)
   现有 LangGraph 容器对应官方的「托管运行时」路径。赛事口径由组织方另行确认，记录答复日期及来源。[选择开发路径](https://support.huaweicloud.com/qs-agentarts/agentarts_04_0002.html)
2. 在 Ubuntu ARM64 的 Docker 环境从仓库根目录构建，记录 Git SHA、SDK 版本和镜像架构。镜像构建上下文只包含 Runtime 源码、依赖清单和虚构订单样例。需要单独授权时先确认 SWR 和 Runtime 的实际费用及资源范围。遵循华为云的 [镜像与入站协议](https://support.huaweicloud.com/highcode-agentarts/agentarts_10_070.html) 和 [控制台部署步骤](https://support.huaweicloud.com/bestpractice-agentarts/agentarts_06_0066.html)。

   ```bash
   docker build -f deploy/agentarts/Dockerfile -t omniable-order-runtime:task-048 .
   docker image inspect omniable-order-runtime:task-048 --format '{{.Os}}/{{.Architecture}} {{.Id}}'
   ```

3. 上传已核对的镜像至获准的 SWR 仓库，在控制台创建 Runtime，选用 API Key 入站认证，并从实际部署读取调用地址。使用 SDK CLI 部署时，按当前版本的 `agentarts --help`、官方模板和账号权限配置 IAM AK/SK。[Runtime SDK 部署](https://support.huaweicloud.com/highcode-agentarts/agentarts_10_030.html) · [Runtime API Key 调用](https://support.huaweicloud.com/bestpractice-agentarts/agentarts_06_0042.html)
4. 在本机进程的秘密配置中设置 `AGENTARTS_RUNTIME_URL` 和 `AGENTARTS_RUNTIME_API_KEY`。执行 `python scripts/probe_agentarts.py --runtime`，最多四次调用，网关失败即停。另用 `AGENTARTS_MAAS_API_KEY`、`AGENTARTS_MAAS_MODEL` 和 `--model` 验证一次 function calling。MaaS 探针检验真实模型是否请求预期工具，订单流程当前走确定性核验。两项显式探针都可能计费。[华为云 MaaS 模型示例](https://support.huaweicloud.com/highcode-agentarts/agentarts_10_040.html)
5. 托管运行时通过后，在平台登记只读知识和工具，再做平台评估。记录镜像摘要、Runtime 版本、实际区域、经脱敏的调用/平台请求 ID 和逐样例结果。平台评估的实际运行记录单独保存。

## 网关和界面

默认 `AGENT_EXECUTION_PROFILE=local`。在本地可信网关配置 Runtime 调用地址、Runtime API Key 和 `API_AUTH_TOKEN` 后，把 profile 设为 `agentarts` 并重启。缺配置或调用地址格式不合规时启动失败。Runtime Key 只保存在服务端。现有前端鉴权用于本地可信调试。

在「项目资料 → 订单核验练习 → 待核验订单」点击「用 AgentArts 核验内置样例」。请求只发送样例选择和随机请求 ID。云端失败直接显示错误，既有自由聊天在该 profile 下引导至订单练习。网关使用同步 Runtime，没有云端 token 流。当前检测面包括鉴权、超时、请求匹配及返回协议。

## RelayAtlas 交接

将本仓库登记为 OmniAble 项目源目录。TASK-048 的后续验收任务可从 RelayAtlas 进入同一 Git 项目的工作树，读取本页、运行本地探针并整理脱敏证据。控制台核对以已登录的华为云会话和实际账号授权为准。RelayAtlas 记录步骤、状态和证据引用，凭据由本机网关或官方部署凭据配置管理。

部署阶段还需目标账号、区域与配额、赛事口径、可用 ARM64 构建环境和确认后的资源范围。真实平台知识库、工具、模型、离线评估、持久记忆/产物服务及云发布按各自实际验收结果记录。

## 2026-11-29 验证记录

- Windows / Python 3.12 的独立环境安装官方 SDK 0.1.11，`pip check` 通过。真实 SDK ASGI 应用的 `/ping` 返回 200，`/invocations` 四条固定订单样例通过。
- Windows 主项目后端全量 1062 项通过、6 项环境跳过，之后复跑适配测试 12 项通过。前端 79 项通过，Vite 生产构建通过。
- 当前机器缺少 Docker 命令，ARM64 镜像尚未构建。目标华为云凭据及 Runtime 地址未配置，账号权限、配额、MaaS、控制台部署和云端调用等仍待验证。
- 用户已登录华为云。浏览器标签已导航至西南贵阳一 AgentArts 总览，控制工具读取页面时超时。具体套餐、剩余额度和依赖授权尚未取得账号证据。
