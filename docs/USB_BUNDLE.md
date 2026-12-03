# U 盘发行包（TASK-026 / Issue #34）

免安装、断网可用的 Windows 便携包：目标机器**无需安装 Python/Node**，从
U 盘或任意本地目录双击 `Start-OmniAble.cmd` 即启动工作台（浏览器访问
`http://127.0.0.1:18080/`）。

## 一、构建（构建机需联网一次）

```bat
.venv\Scripts\python scripts\build_usb_bundle.py --output tmp\usb-bundle
```

- 先运行 `npm --prefix frontend run build`，每次构建选择空输出目录。
- 首次构建下载 embeddable Python 3.12（缓存于 `tmp/cache/`）并把
  `requirements-windows.txt` 依赖安装进包内 `python/Lib/site-packages`
- 打包内容：`python/`（embeddable，含依赖）、`src/`、`api/`、`configs/`、
  `frontend/dist/`（预构建前端，运行不需 Node）、
  `frontend/src/order-practice-sample.json`（服务端运行时读取）、
  插件测试信任根和撤销清单、签名练习包 `plugins/samples/echo.mko`、
  启动器、校验器、`bundle-manifest.json`、`START-HERE.txt`
- 当前实测体积约 **388 MB / 15665 个文件**（含 pandas/pyarrow/pymilvus 等
  全量依赖；如需瘦身可后续提供精简依赖清单）

## 二、启动与数据位置

- `Start-OmniAble.cmd` 用 `%~dp0` 解析包根——**换盘符/换机器无需改配置**
- 数据默认写 `包根/data/`（会话/运行记录/任务库/调度库/插件库与插件目录/
  暂存库/偏好目录/脱敏索引）
- 介质只读或不可写（写探针失败）时自动改存
  `%LOCALAPPDATA%\OmniAble\data`，启动窗口明确提示；插回可写介质后包内
  `data/` 重新优先
- 回退覆盖全部写路径：启动器设置 `OS_AGENT_DATA_ROOT` 指向实际数据目录，
  Python 侧所有默认 `data/...` 路径统一重挂到该根（`src/common/data_paths.py`），
  单项环境变量（如 `OS_AGENT_SESSIONS_DB`）显式设置时仍优先
- 离线运行环境变量由启动器设置：`OS_AGENT_SERVE_FRONTEND=1`（API 托管
  前端）、`OS_AGENT_DATA_ROOT`、`OS_AGENT_OFFLINE_MODE=1`、
  `PYTHONPATH=包根`、`PYTHONUTF8=1`；记忆后端默认离线路径，可经
  `configs/default.yaml` 与 `OS_AGENT_MEMORY_BACKEND` 覆盖

## 三、完整性校验

- 双击 `Verify-Bundle.cmd`（或 `python\python.exe scripts\verify_bundle_manifest.py --root 包根`）
- 逐文件 SHA256 与 `bundle-manifest.json` 比对；缺失/被修改/多余文件逐项
  列出（运行时产物 `data/`、`__pycache__/`、`*.pyc` 不计入）
- `bundle-manifest.json` 同时记录 Python 版本与来源、依赖许可清单
  （name/version/license，取自各包 METADATA）

## 四、恢复路径

| 情况 | 处理 |
|---|---|
| 文件缺失/被修改（校验失败） | 从发行介质重新复制完整包 |
| 换盘符后启动 | 无需处理（启动器自适应） |
| 介质只读 | 数据自动落 `%LOCALAPPDATA%`，窗口有提示 |
| 拔盘（运行中） | 服务立即不可用；插回后重新启动器即可，数据仍在 `data/` |
| USB 存储策略禁用 | 启动器无法运行（介质不可访问）——见"策略禁用结果" |
| 端口 18080 被占用 | 关闭占用进程后重试；或临时修改启动器端口与访问地址 |

## 五、策略禁用 USB 时的结果

企业策略禁用可移动存储时，系统层面拒绝挂载/执行介质：表现为资源管理器
看不到盘符或双击启动器被拦截（组策略/端点防护提示）。此时**包本身不做
任何规避**：请改用允许的介质（如只读光盘镜像或管理员批准的加密盘）或
申请例外。复现记录（本机外挂 U 盘场景）见 Issue #34 验收留言。

## 六、验收清单

自动化（本仓库可复跑）：

- `pytest tests/test_usb_bundle.py -q`：清单生成/篡改与缺失检出/启动器
  恢复分支/静态托管与 `/api` 前缀剥离
- 构建产物实测（本机）：打包 Python 启动 → `/api/health` ok、
  `/` 返回前端、`/assets/*.js` 200；校验器通过 15665 文件

真机（需维护者配合，两台断网、非管理员、未装 Python/Node）：

1. 介质插入 → 双击 `Start-OmniAble.cmd` → 浏览器打开工作台
2. 断网执行：新建任务（生活通知/工作资料）→ 分步执行 → 外发确认
3. 换盘符（插到第二台机器不同盘符）→ 重复步骤 1
4. 运行中拔盘 → 插回 → 重启启动器 → 数据仍在
5. 只读介质（写保护开关）→ 启动 → 确认提示与 `%LOCALAPPDATA%` 落盘
6. 策略禁用 USB 的机器 → 记录实际拦截表现（见上）
7. 记录每台机器：包体积、启动耗时、实际落盘位置、校验命令输出
