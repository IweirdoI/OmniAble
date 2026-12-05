# 本地定时任务

TASK-031 的后端随桌面宿主启动，正常关闭时由工作线程释放 SQLite 租约。任务和触发历史保存到 `data/scheduler.db`，运行记录复用宿主的 TASK-022 运行库。

`POST /agent/scheduler/tasks` 接受 `user_id`、`action`、`arguments`、`schedule_kind` 和 `schedule`。一次性任务使用 ISO 时间 `at`，间隔任务使用正整数 `every_seconds` 和可选的 ISO 时间 `start`，每日任务使用 `time` 和 IANA 时区 `tz`。时间字符串可附 UTC 偏移，省略时按宿主本地时区解释。列表、预览、暂停、恢复、删除和历史通过同一路由组提供。

无人值守默认只运行 `calculate` 和 `get_current_datetime`。用户可通过 `GET /agent/scheduler/authorizations/{user_id}` 查看有效授权，并用 `POST /agent/scheduler/authorizations/{user_id}/{action}`（`{"granted": true|false}`）逐项授权或撤销其他只读动作（含插件动作）。撤销会暂停使用该动作的任务，之后的新触发记录 `skipped` 与“授权已撤销”原因；恢复任务需显式 resume。定时计算限 64 字符并禁用幂运算。

能更改状态的动作无人值守时记录 `waiting_confirmation`。工作台“调度”页签展示任务、触发历史、错过/等待/实际结果，并提供“确认执行”入口。确认沿用 TASK-020 的可信决定语义：调用方必须先通过宿主 API 令牌校验，并用 `GET /agent/scheduler/tasks/{user_id}/{task_id}/confirmation-token?fire_key=...` 领取该次触发的一次性凭据；`POST /agent/scheduler/tasks/{user_id}/{task_id}/confirm`（`{"fire_key": "...", "decision_token": "..."}`）校验凭据后原子领取并执行一次。未配置 `API_AUTH_TOKEN`、未发送令牌或凭据不匹配时分别返回 401/403；凭据不出现在触发历史中，重复或并发确认只有一个能执行。

插件动作创建时绑定当前安装版本（`action_version`）。触发时若插件已停用、不可执行或版本与绑定不一致，记录 `skipped`/`needs_review`，不执行旧参数。检查通过后、实际选包前仍可能发生升级，因此宿主 `run_action` 会在读取安装记录与插件目录的同一次加锁操作中复核期望版本；不一致时拒绝执行并记录 `needs_review`，不会执行升级后的新版本。版本变化后需复查并重新创建或授权任务。

错过的旧时点只记录 `missed`，最近一次到期时点可补发。接管时未完成的触发记为 `needs_review`，已登记时点不会重发。历史只保存结果状态、运行 ID 和稳定错误码等最小信息，不保存动作输出正文。

桌面状态入口由工作台“调度”页签提供；授权撤销与插件版本复查已接入。验收范围见 [Issue #39](https://github.com/IweirdoI/OmniAble/issues/39)。
