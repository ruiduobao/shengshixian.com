"""Set the local review verifier; read the new value twice from stdin."""
import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))
import review


def read_value(prompt):
    if sys.stdin.isatty():
        return getpass.getpass(prompt, stream=sys.stderr)
    return sys.stdin.readline().rstrip("\r\n")


def main():
    if any(os.environ.get(name) for name in review.TOKEN_ENV_VARS):
        print("请先移除旧版环境变量口令，避免覆盖文件设置。", file=sys.stderr)
        return 1
    first = read_value("新审核口令: ")
    second = read_value("再次输入: ")
    if first != second or not first or first != first.strip() or len(first.encode("utf-8")) > 1024:
        print("输入不一致或格式无效。", file=sys.stderr)
        return 1
    try:
        review._write_password_hash(review.secret_path(), first)
    except (OSError, UnicodeError):
        print("无法保存审核设置。", file=sys.stderr)
        return 1
    print("审核设置已保存。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
