"""引擎机器人行（ADR-0004 / ADR-0009）：事件报客户端自己看不到的状态，载荷进上报日志。

只有客户端设了 AAC_EVENTS 才发；直接跑脚本的人看不到这两类行。客户端认固定前缀：
事件行剥掉后只改状态，不进界面、不进上报；载荷行剥掉后进日志与上报，不进步骤摘要。
"""
import json
import os
from typing import Any

PREFIX = "#aac:event "
PAYLOAD_PREFIX = "#aac:payload "

KINDS = ("paused", "resumed", "locked", "ui_busy", "link_lost", "failed_steps", "guard_audit")


def emit(kind: str, **data: Any) -> None:
    """发一条事件。kind 拼错是编程错误，直接抛；没设 AAC_EVENTS 时什么都不做。

    `data` 是这条事件的载荷（`failed_steps` 的段名列表、`guard_audit` 的守护复查结局），跟 kind 进同一行 JSON。
    没有载荷时那一行与只有 kind 时逐字相同（ADR-0004 的增补段）。
    """
    if kind not in KINDS:
        raise ValueError(f"未定义的事件：{kind}")
    if not os.environ.get("AAC_EVENTS"):
        return
    record = {"kind": kind, **data}
    # 这一行只表达「中文字段原样写出」：`ensure_ascii` 在 json 里只按真假取用，False 与 None
    # 写出的字节相同，所以整行标等价；record 的拼装与下一行的 flush 仍由用例判。
    line = json.dumps(record, ensure_ascii=False)   # pragma: no mutate 语义等价
    print(PREFIX + line, flush=True)


def payload(text: str) -> None:
    """发一段上报载荷（比如页面骨架），一行一个前缀。没设 AAC_EVENTS 时什么都不做。"""
    if not os.environ.get("AAC_EVENTS"):
        return
    for line in text.splitlines():
        if line.strip():
            print(PAYLOAD_PREFIX + line, flush=True)


def is_event(line: str) -> bool:
    return line.startswith(PREFIX)


def is_payload(line: str) -> bool:
    return line.startswith(PAYLOAD_PREFIX)


def strip_payload(line: str) -> str:
    return line[len(PAYLOAD_PREFIX):] if is_payload(line) else line


def parse_data(line: str) -> dict[str, Any] | None:
    """事件行 → 整个 dict（kind 与载荷）；不是事件行、kind 不在词表里、解析不出来，一律 None。"""
    if not is_event(line):
        return None
    try:
        data = json.loads(line[len(PREFIX):])
    except (ValueError, AttributeError):
        return None
    if not isinstance(data, dict) or data.get("kind") not in KINDS:
        return None
    return data


def parse(line: str) -> str | None:
    """事件行 → kind；不是事件行、或解析不出来，一律返回 None。"""
    data = parse_data(line)
    # parse_data 已经把 kind 收在 KINDS 里，注解只是把 JSON 解析出来的 Any 收成 str。
    kind: str | None = data["kind"] if data else None
    return kind
