"""Command-line streaming options."""

import argparse


def add_stream_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--stream", action=argparse.BooleanOptionalAction, default=None,
                        help="流式接收并显示进度；默认关闭")
    parser.add_argument("--model-connect-timeout", type=float, help="连接超时秒数；流式默认最多 10 秒")
    parser.add_argument("--model-read-timeout", type=float, help="等待网络数据的超时秒数；默认沿用 --model-timeout")
    parser.add_argument("--model-total-timeout", type=float, help="整次流式请求总时限；默认 180 秒")
