"""启动本地检测服务：python run.py [--port 8765]，浏览器需手动打开。"""

import argparse

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="Claude 中转站签名检测")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="兼容旧命令；默认不打开浏览器")
    args = parser.parse_args()

    url = f"http://127.0.0.1:{args.port}"
    print(f"服务已启动：{url}  （仅本机可访问，Ctrl+C 退出）")
    # 只监听本机回环地址：Key 明文存在本地，不能暴露到局域网
    uvicorn.run("app.main:app", host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
