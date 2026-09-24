import json
import subprocess
import threading
import queue
import time
import os
from pathlib import Path
from typing import Dict, Any, Optional, List


class MCPClient:
    """MCP 协议客户端 - 管理 MCP Server 进程"""

    def __init__(self):
        self._processes: Dict[str, subprocess.Popen] = {}
        self._output_queues: Dict[str, queue.Queue] = {}
        self._request_id_counter: Dict[str, int] = {}
        self._initialized: Dict[str, bool] = {}
        self._lock = threading.Lock()

    def start_server(self, name: str, config: Dict) -> bool:
        try:
            command = config.get("command")
            args = config.get("args", [])
            cwd = config.get("cwd")
            env = config.get("env", {})

            cmd = [command] + args
            run_env = os.environ.copy()
            run_env.update(env)

            print(f"[MCP] 启动命令: {cmd}")
            print(f"[MCP] 工作目录: {cwd}")

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                cwd=cwd,
                env=run_env
            )

            time.sleep(1)
            if proc.poll() is not None:
                stderr = proc.stderr.read()
                stdout = proc.stdout.read()
                print(f"[MCP] 进程立即退出，返回码: {proc.returncode}")
                print(f"[MCP] stdout: {stdout}")
                print(f"[MCP] stderr: {stderr}")
                return False

            with self._lock:
                self._processes[name] = proc
                self._output_queues[name] = queue.Queue()
                self._request_id_counter[name] = 0
                self._initialized[name] = False

            thread = threading.Thread(
                target=self._read_output_loop,
                args=(name, proc),
                daemon=True
            )
            thread.start()

            time.sleep(0.5)

            # ✅ 修复：添加 capabilities 字段
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},  # ← 必须添加
                    "clientInfo": {"name": "skill_manager", "version": "1.0.0"}
                }
            }

            print(f"[MCP] 发送初始化请求: {json.dumps(request)}")

            proc.stdin.write(json.dumps(request) + "\n")
            proc.stdin.flush()

            start = time.time()
            while time.time() - start < 10:
                try:
                    line = self._output_queues[name].get(timeout=1)
                    print(f"[MCP] 收到响应: {line}")
                    if not line:
                        continue
                    try:
                        response = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if response.get("id") == 1:
                        if "error" in response:
                            print(f"[MCP] 初始化错误: {response.get('error')}")
                            return False
                        print(f"[MCP] 初始化成功")
                        with self._lock:
                            self._initialized[name] = True
                        return True
                except queue.Empty:
                    continue

            print("[MCP] 初始化超时")
            return False

        except Exception as e:
            print(f"[MCP] Failed to start '{name}': {e}")
            import traceback
            traceback.print_exc()
            return False

    def _read_output_loop(self, name: str, proc: subprocess.Popen):
        """后台读取 MCP Server 输出"""
        while proc.poll() is None:
            try:
                line = proc.stdout.readline()
                if not line:
                    continue
                line = line.strip()
                if line:
                    self._output_queues[name].put(line)
            except Exception:
                break

    def _send_request(self, name: str, method: str, params: Dict) -> Optional[Dict]:
        """发送 JSON-RPC 请求"""
        proc = self._processes.get(name)
        if not proc:
            return None

        with self._lock:
            req_id = self._request_id_counter[name] + 1
            self._request_id_counter[name] = req_id

        request = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params
        }

        try:
            proc.stdin.write(json.dumps(request) + "\n")
            proc.stdin.flush()
        except Exception:
            return None

        start = time.time()
        while time.time() - start < 30:
            try:
                line = self._output_queues[name].get(timeout=1)
                if not line:
                    continue
                try:
                    response = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if response.get("id") == req_id:
                    if "error" in response:
                        return None
                    return response.get("result")
            except queue.Empty:
                continue

        return None

    def list_tools(self, name: str) -> List[Dict]:
        """列出 Server 的工具"""
        if name not in self._processes:
            return []
        result = self._send_request(name, "tools/list", {})
        if result and "tools" in result:
            return result["tools"]
        return []

    def call_tool(self, name: str, tool_name: str, arguments: Dict) -> Optional[Dict]:
        """调用工具"""
        if name not in self._processes:
            return None
        return self._send_request(name, "tools/call", {
            "name": tool_name,
            "arguments": arguments
        })

    def stop_server(self, name: str):
        """停止 Server"""
        proc = self._processes.get(name)
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
            with self._lock:
                self._processes.pop(name, None)
                self._output_queues.pop(name, None)
                self._request_id_counter.pop(name, None)
                self._initialized.pop(name, None)

    def stop_all(self):
        for name in list(self._processes.keys()):
            self.stop_server(name)