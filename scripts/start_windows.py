"""用项目虚拟环境和独立 DSH Web 配置启动本地演示。"""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time

import uvicorn

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    """运行本地 API 和 Web，Web 退出时关闭 API 并释放数据库。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    args = parser.parse_args()
    os.chdir(ROOT)
    bundled = Path.home() / "AppData/Local/Programs/DeepSeek Harness/resources/runtime/cli/bin/dsh.cmd"
    dsh = str(bundled) if bundled.exists() else shutil.which("dsh.cmd")
    if not dsh:
        raise SystemExit("未找到 DeepSeek Harness。请先安装桌面版或将 dsh.cmd 加入 PATH。")
    home = ROOT / "var/dsh"
    plugin = home / "profiles/web/node_modules/dsh-plugin-aeroagent"
    env = dict(os.environ, DSH_HOME=str(home))
    if not plugin.exists():
        subprocess.run([dsh, "plugin", "--profile", "web", "add", str(ROOT / "plugin")],
                       env=env, check=True)

    models = ROOT / "var/models"
    if not (models / "ms-marco-MultiBERT-L-12").is_dir():
        os.environ.setdefault("AIR_RETRIEVAL", "fallback")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    server = uvicorn.Server(uvicorn.Config("app.api.main:app", host="127.0.0.1", port=8000))
    thread = threading.Thread(target=server.run, name="aeroagent-api")
    thread.start()
    try:
        while not server.started:
            if not thread.is_alive():
                raise SystemExit("后端启动失败，请查看上面的日志并检查 8000 端口。")
            time.sleep(0.1)
        print("AeroAgent Web  http://127.0.0.1:8787    Ctrl+C 停止服务", flush=True)
        cmd = [dsh, "web", "--host", "127.0.0.1", "--port", "8787"]
        if args.no_open:
            cmd.append("--no-open")
        return subprocess.run(cmd, env=env).returncode
    except KeyboardInterrupt:
        return 0
    finally:
        server.should_exit = True
        thread.join()


if __name__ == "__main__":
    raise SystemExit(main())
