"""TASK-037: opt-in trusted stdio experiment, not an OS sandbox or auto-loader."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from src.agent.actions import Action
from src.agent.plugin_host import HOST_API_VERSION, PluginHostError
from src.plugin_package import verify_plugin

PROTOCOL_VERSION = "2025-06-18"
MAX_MESSAGE = 64 * 1024


class MCPError(RuntimeError):
    pass


class LocalMCPProvider:
    """Bind signed zero-capability actions to an operator-approved local service.

    The command is supplied by the operator, never by discovery or model input.
    shortcut: only closed flat string schemas and text results, expand with
    reviewed validators when a real connector needs more types or resources.
    """

    def __init__(self, host, package_path: str | Path, command: list[str], *,
                 allowed_actions: frozenset[str], timeout: float = 3.0):
        if not host._allow_trusted_stdio:
            raise PluginHostError("MCP 开发服务未获显式启动授权。")
        if not command or not Path(command[0]).is_absolute() or not 0 < timeout <= 30:
            raise ValueError("需要绝对路径命令和 0–30 秒的超时。")
        package = verify_plugin(package_path, host.trust_store, HOST_API_VERSION)
        self.host, self.plugin_id = host, package.plugin_id
        self.version = package.manifest["version"]
        self._manifest = package.manifest
        self._allowed = frozenset(allowed_actions)
        self._command, self.timeout = list(command), timeout
        self._process = None
        self._directory = None
        self._messages = queue.Queue(maxsize=32)
        self._lock = threading.Lock()
        self._id = 0
        self._stopped = True
        self._specs = {}
        self._check_installed()

    def _check_installed(self):
        installed = next((p for p in self.host.list_installed()
                          if p["plugin_id"] == self.plugin_id), None)
        if not installed or not installed["enabled"] or installed["version"] != self.version:
            raise MCPError("插件未安装、已停用或版本不符。")
        try:
            manifest = self.host._read_installed_manifest(installed)
        except (OSError, ValueError, PluginHostError) as error:
            raise MCPError("已安装插件清单不可用。") from error
        if manifest != self._manifest:
            raise MCPError("已安装清单与本次验签快照不一致。")

    def _reader(self, process):
        try:
            while True:
                line = process.stdout.readline(MAX_MESSAGE + 1)
                if not line:
                    raise MCPError("本地 MCP 服务已退出。")
                if len(line) > MAX_MESSAGE or not line.endswith(b"\n"):
                    raise MCPError("MCP 消息超出限制。")
                message = json.loads(line)
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    raise MCPError("MCP 消息格式错误。")
                self._messages.put_nowait(message)
        except (OSError, ValueError, MCPError, queue.Full) as error:
            try:
                self._messages.put_nowait(MCPError(str(error)))
            except queue.Full:
                pass

    def _send(self, message, deadline):
        raw = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        if len(raw) > MAX_MESSAGE:
            raise MCPError("MCP 请求超出限制。")
        sent = queue.Queue(maxsize=1)

        def write():
            try:
                self._process.stdin.write(raw)
                self._process.stdin.flush()
                sent.put(None)
            except (OSError, ValueError, AttributeError):
                sent.put(MCPError("本地 MCP 服务连接已关闭。"))

        threading.Thread(target=write, daemon=True).start()
        result = sent.get(timeout=max(.001, deadline - time.monotonic()))
        if result:
            raise result

    @staticmethod
    def _notification(message):
        if isinstance(message, MCPError):
            raise message
        if "method" not in message:
            return False
        # No sampling, roots, elicitation or server-driven actions.
        if "id" in message:
            raise MCPError("不支持服务端发起请求。")
        if message.get("method") == "notifications/tools/list_changed":
            raise MCPError("工具目录已变化，请显式重新连接并核对。")
        return True

    def _request(self, method, params):
        if self._stopped:
            raise MCPError("本地 MCP 服务已停止，需要显式重新连接。")
        self._id += 1
        request_id, deadline = self._id, time.monotonic() + self.timeout
        try:
            # Apply already-received revocations before sending another request.
            for _ in range(32):
                try:
                    pending = self._messages.get_nowait()
                except queue.Empty:
                    break
                if not self._notification(pending):
                    raise MCPError("收到非预期的先前回执。")
            else:
                raise MCPError("MCP 通知数量超限。")
            self._send({"jsonrpc": "2.0", "id": request_id,
                        "method": method, "params": params}, deadline)
            for _ in range(32):
                message = self._messages.get(timeout=max(.001, deadline - time.monotonic()))
                if self._notification(message):
                    continue
                if message.get("id") != request_id:
                    raise MCPError("MCP 响应与请求不匹配。")
                if "error" in message:
                    raise MCPError("MCP 服务返回协议错误。")
                if not isinstance(message.get("result"), dict):
                    raise MCPError("MCP 响应缺少结果对象。")
                return message["result"]
            raise MCPError("MCP 通知数量超限。")
        except queue.Empty as error:
            raise MCPError("本地 MCP 服务超时，已停止，不会自动重试。") from error

    @staticmethod
    def _supported(schema):
        return (schema.get("type") == "object" and schema.get("additionalProperties") is False
                and set(schema) <= {"type", "properties", "required", "additionalProperties"}
                and isinstance(schema.get("properties"), dict)
                and all(spec == {"type": "string"} for spec in schema["properties"].values())
                and isinstance(schema.get("required", []), list)
                and all(isinstance(key, str) and key in schema["properties"]
                        for key in schema.get("required", [])))

    def start(self):
        if not self._stopped or self._process is not None:
            raise MCPError("每个提供者只连接一次；重新连接需创建新实例。")
        self._check_installed()
        self._directory = tempfile.TemporaryDirectory(prefix="omni-mcp-")
        # Do not pass API tokens, user data paths or service credentials through env.
        environment = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP")
                       if key in os.environ}
        try:
            self._process = subprocess.Popen(
                self._command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, cwd=self._directory.name, env=environment,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self._stopped = False
            threading.Thread(target=self._reader, args=(self._process,), daemon=True).start()
            result = self._request("initialize", {"protocolVersion": PROTOCOL_VERSION,
                "capabilities": {}, "clientInfo": {"name": "OmniAble", "version": HOST_API_VERSION}})
            if (result.get("protocolVersion") != PROTOCOL_VERSION
                    or not isinstance(result.get("capabilities"), dict)
                    or not isinstance(result.get("capabilities", {}).get("tools"), dict)):
                raise MCPError("MCP 协议版本或工具能力不匹配。")
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"},
                       time.monotonic() + self.timeout)
            discovered = self._request("tools/list", {})
            if discovered.get("nextCursor") or not isinstance(discovered.get("tools"), list):
                raise MCPError("首版只接受有界的单页工具目录。")
            catalog = {}
            for tool in discovered["tools"]:
                if (not isinstance(tool, dict) or not isinstance(tool.get("name"), str)
                        or tool["name"] in catalog):
                    raise MCPError("工具目录格式错误或有重名工具。")
                catalog[tool["name"]] = tool
            actions = []
            for spec in self._manifest["actions"]:
                action_id, schema = spec["id"], spec["parameters"]
                tool = catalog.get(action_id)
                # Annotations/descriptions are data, not permission grants.
                if (action_id not in self._allowed or spec.get("mutates") is not False or spec.get("capabilities", [])
                        or not self._supported(schema) or not tool
                        or tool.get("inputSchema") != schema):
                    continue
                self._specs[action_id] = spec
                name = f"plugin.{self.plugin_id}.{action_id}"
                actions.append(Action(name, {"name": name,
                    "description": f"[本地只读 MCP] {spec['name']}", "parameters": schema},
                    lambda args, s=schema: self._validate(args, s),
                    self._execute_action(action_id)))
            if not actions:
                raise MCPError("没有同时符合签名清单和运行策略的只读工具。")
            self.host.register_stdio_provider(self, actions)
            return [action.name for action in actions]
        except Exception:
            self.stop()
            raise

    @staticmethod
    def _validate(args, schema):
        if (not isinstance(args, dict) or set(args) - set(schema["properties"])
                or set(schema.get("required", [])) - set(args)
                or any(not isinstance(value, str) or len(value.encode("utf-8")) > 8192
                       for value in args.values())):
            raise ValueError("工具参数不符合安装时声明。")
        return dict(args)

    def _execute_action(self, action_id):
        def execute(**arguments):
            return self.call(action_id, arguments)

        return execute

    def call(self, action_id, args):
        with self._lock:
            try:
                if self._stopped:
                    raise MCPError("本地 MCP 服务已停止，需要显式重新连接。")
                self._check_installed()
                if action_id not in self._allowed or action_id not in self._specs:
                    raise MCPError("动作未获授权。")
                arguments = self._validate(args, self._specs[action_id]["parameters"])
                result = self._request("tools/call", {"name": action_id, "arguments": arguments})
                content = result.get("content")
                if (not isinstance(content, list) or not content
                        or any(not isinstance(item, dict) or item.get("type") != "text"
                               or not isinstance(item.get("text"), str) for item in content)):
                    raise MCPError("首版只接受文本结果，不解析或打开资源链接。")
                return not bool(result.get("isError")), "\n".join(item["text"] for item in content)
            except ValueError:
                raise
            except (MCPError, OSError) as error:
                self.close()
                return False, f"{error} 已停用，不自动重试。"

    def close(self):
        self.host.detach_stdio_provider(self)
        self.stop()

    def stop(self):
        self._stopped = True
        process = self._process
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=2)
            for stream in (process.stdin, process.stdout):
                try:
                    stream.close()
                except OSError:
                    pass
        if self._directory is not None:
            self._directory.cleanup()
            self._directory = None
