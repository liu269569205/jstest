# -*- coding: utf-8 -*-
"""
美团日常任务助手 · v2.0
===============================================================================

功能概览
  币中心     浏览任务、待领奖励、当天可领取的明日奖励。
  笔笔返     气泡去重、分批领取、领取后查询核验。
  视频中心   七日签到、宝箱、有限次数转盘、已有响应中的资产信息。
  鸡蛋活动   饲料查询、有限次数喂食、收蛋与资产快照。

运行模式
  plan       完全离线，读取本地缓存并列出候选动作；候选需实时复查。
  inspect    默认模式，允许认证与登记的查询，拦截领取等写操作。
  execute    显式执行，动作先记账、再发送，最后通过查询核验结果。
  注意       巡检中的认证可能更新会话，不能视为完全无服务端状态变化。

账号配置
  MT_TOKEN              美团登录凭据。
  MT_USER_ID            数字用户 ID。
  MT_UUID               真实设备 UUID，必填，脚本不随机生成。
  MT_PROXY              可选 HTTP / HTTPS / SOCKS 代理。
  MT_ACCOUNTS           多账号配置，非空时优先于单账号变量；每行格式：
                        备注|token|uid|uuid|代理（最后一列可省略或留空）。

执行控制
  MT_MODE               plan / inspect / execute，默认 inspect。
  MT_DRYRUN             兼容开关：1 禁止 execute；0 不自动开启执行。
  MT_MODULES            coin,paybonus,video,eggs，可按需选择活动。
  MT_STATE_DIR          账本、缓存与锁目录，默认脚本目录/.meituan_state。
  MT_BUDGET             每账号运行预算，默认 180 秒。
  MT_MAX_ACTIONS        每账号每轮写动作上限，默认 30。
  MT_MAX_DRAWS          每轮转盘上限，默认 3；可设 0 跳过。
  MT_MAX_FEEDS          每轮喂食上限，默认 1；可设 0 跳过。
  MT_BATCH_SIZE         笔笔返每批奖励 ID 数量，默认 20。
  MT_CONNECT_TIMEOUT    连接超时，默认 5 秒。
  MT_READ_TIMEOUT       读取超时，默认 15 秒。
  MT_QUERY_RETRIES      查询重试次数，默认 2，不含首次请求。
  MT_VERIFY_ATTEMPTS    写后核验次数，默认 2。
  MT_JSON_REPORT        可选脱敏 JSON 报告路径。
  MT_LOG_LEVEL          DEBUG / INFO / WARNING / ERROR，默认 INFO。

接口状态映射
  MT_AUTH_CODES         已确认的平台登录失效码，逗号分隔，默认留空。
  MT_SIGN_STATUS_FIELD  签到状态字段，默认 signStatus。
  MT_SIGN_READY_VALUES  签到可领取状态，默认 1。
  MT_SIGN_DONE_VALUES   签到已完成状态，默认 2。
  MT_COIN_READY_VALUES  币中心可执行状态，默认 1,2。
  注意                  上述状态映射需依据真实响应确认。

维护约定
  · 接口字段和状态映射沿用已有实现，需用脱敏真实响应确认。
  · 写请求超时记为 UNKNOWN，先查询核验，禁止直接重复发送。
  · 历史动作依据原身份核验；跨业务日无法确认时保留未知状态。
  · 三餐打卡、翻卡及 watchRecordV2 独立资产接口暂未启用。
  · 时间预算在任务和请求之间检查，不代表进程的严格硬截止时间。
  · 依赖需提前安装：Python 3.9+、requests；SOCKS 需额外依赖。
  · 资产保留原始单位，余额变化与已核验的接口奖励分别记录。

运行示例
  python 美团羊毛.py --mode plan
  python 美团羊毛.py --mode inspect
  python 美团羊毛.py --mode execute --modules coin,paybonus
  python 美团羊毛.py --help

退出状态
  0 正常完成；1 存在失败/未知；2 配置、依赖或本地存储错误；
  3 账号锁被占用；130 手动中断。
===============================================================================
"""

# =============================================================================
# 01 · 依赖导入与运行常量
# =============================================================================

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

try:
    import requests
except ImportError:
    requests = None

VERSION = "2.0"
BUSINESS_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
SENSITIVE = re.compile(r"token|password|passwd|authorization|cookie|secret", re.I)
LOG_LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40}
LEVEL_LABELS = {"DEBUG": "调试", "INFO": "信息", "WARNING": "警告", "ERROR": "错误"}
MODE_LABELS = {"plan": "离线计划", "inspect": "巡检", "execute": "执行"}
MODULE_LABELS = {"coin": "币中心", "paybonus": "笔笔返", "video": "视频中心",
                 "eggs": "鸡蛋活动", "account": "账号", "system": "系统",
                 "plan": "离线计划", "assets": "资产", "summary": "汇总", "report": "报告"}
STATE_LABELS = {"INFO": "信息", "SUCCESS": "成功", "ALREADY_DONE": "已完成",
                "PLANNED": "待执行", "SKIPPED": "跳过", "EMPTY": "暂无任务",
                "COOLDOWN": "冷却中", "QUOTA_EXHAUSTED": "达上限", "UNAVAILABLE": "未开放",
                "UNSUPPORTED": "未支持", "AUTH_EXPIRED": "登录失效", "CONTRACT_ERROR": "格式异常",
                "FAILED": "失败", "UNKNOWN": "待核验", "LOCKED": "占用", "BLOCKED": "已拦截"}
ERROR_STATES = ("FAILED", "CONTRACT_ERROR", "AUTH_EXPIRED")
WARNING_STATES = ("UNKNOWN", "UNSUPPORTED", "UNAVAILABLE", "LOCKED")
ANSI_ESCAPE = re.compile(r"\x1b\][^\x07]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-_]")


# =============================================================================
# 02 · 异常类型与字段校验
# =============================================================================

class ConfigError(ValueError):
    """账号、模式或参数配置错误；在发送请求前报告。"""

    pass


class ContractError(ValueError):
    """响应字段缺失或类型不符；避免将异常解释为零值或空任务。"""

    pass


class LockBusy(RuntimeError):
    """同账号已有运行进程，占用操作系统文件锁。"""

    pass


class ModuleError(RuntimeError):
    """携带业务状态的模块异常，交由调度层记录与隔离。"""

    def __init__(self, state, message, **details):
        self.state, self.message, self.details = state, str(message), details
        super().__init__(self.message)


def redact(value, secrets=()):
    """递归隐藏凭据、敏感字段与代理密码，用于日志、缓存和报告。"""
    if isinstance(value, dict):
        return {str(k): "[REDACTED]" if SENSITIVE.search(str(k)) else redact(v, secrets)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v, secrets) for v in value]
    if not isinstance(value, str):
        return value
    text = value
    for secret in sorted((str(s) for s in secrets if s), key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
        text = text.replace(urllib.parse.quote(secret, safe=""), "[REDACTED]")
    text = re.sub(r"(?i)(https?|socks5h?)://[^\s/@]+:[^\s/@]*@", r"\1://[REDACTED]@", text)
    text = re.sub(r"(?i)((?:accessToken|mtToken|token|password|authorization)\s*[=:]\s*)[^\s&,;]+",
                  r"\1[REDACTED]", text)
    return text


def console_text(value, secrets=(), limit=500):
    """先脱敏，再清理终端控制字符与限制长度，确保单条日志只有一行。"""
    text = ANSI_ESCAPE.sub("", str(redact(str(value), secrets)))
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]", " ", text)
    text = " ".join(text.split())
    # 清理 ANSI 后可能重新拼出凭据，因此渲染前再次脱敏。
    text = str(redact(text, secrets))
    return text if len(text) <= limit else text[:max(0, limit - 7)] + "…（已截断）"


def state_level(state):
    if state in ERROR_STATES:
        return "ERROR"
    if state in WARNING_STATES:
        return "WARNING"
    return "INFO"


def log_enabled(level, threshold=None):
    """检查终端等级；事件与 JSON 报告不受此过滤影响。"""
    level = str(level).upper()
    threshold = "INFO" if threshold is None else threshold
    minimum = threshold if type(threshold) is int else LOG_LEVELS.get(str(threshold).upper())
    if level not in LOG_LEVELS or minimum is None or type(minimum) is not int:
        raise ConfigError("日志等级仅支持 DEBUG、INFO、WARNING、ERROR")
    return LOG_LEVELS[level] >= minimum


def log_banner(title, lines=(), *, threshold=None, secrets=()):
    """打印适合直接阅读的运行信息；不包含凭据或原始接口内容。"""
    if not log_enabled("INFO", threshold):
        return
    print("\n" + "=" * 62)
    print(console_text(title, secrets, 160))
    for line in lines:
        print("  " + console_text(line, secrets, 240))
    print("=" * 62, flush=True)


def log_section(title, *, threshold=None, secrets=()):
    """以空行和短分隔线区分账号、活动与汇总。"""
    if not log_enabled("INFO", threshold):
        return
    title = console_text(title, secrets, 100)
    print("\n--- " + title + " " + "-" * max(4, 42 - len(title)), flush=True)


def log(message, *, level=None, account=None, module=None, state=None, secrets=(), threshold=None):
    """输出单行中文日志；减少括号层级，保留时间、账号、模块和结果。"""
    level = str(level or state_level(state)).upper()
    if not log_enabled(level, threshold):
        return
    timestamp = datetime.now(BUSINESS_TZ).strftime("%H:%M:%S")
    context = []
    if account is not None:
        context.append(console_text(account, secrets, 40))
    if module is not None:
        context.append(console_text(MODULE_LABELS.get(module, module), secrets, 24))
    pieces = ["[" + timestamp + "]", LEVEL_LABELS[level]]
    if context:
        pieces.append(" / ".join(context))
    message_text = console_text(message, secrets)
    if state is not None:
        state_text = STATE_LABELS.get(state, console_text(state, secrets, 24))
        if message_text != state_text:
            pieces.append(state_text)
    print(" | ".join(pieces) + " | " + message_text, flush=True)


def format_duration(seconds):
    """用分钟和秒表示等待或耗时，避免输出原始毫秒时间戳。"""
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return "%d小时%d分%d秒" % (hours, minutes, seconds)
    return "%d分%d秒" % (minutes, seconds) if minutes else "%d秒" % seconds


def format_event_details(details, *, verbose=False):
    """默认只展示用户有用的信息；接口编号等排查细节仅在 DEBUG 展示。"""
    pieces = []
    identity = details.get("identity")
    task_id = details.get("task_id")
    if task_id is None and isinstance(identity, str) and identity.startswith("task:"):
        task_id = identity[5:]
    endpoint = details.get("endpoint")
    action_names = {"coin.complete": "完成浏览", "coin.reward": "领取浏览奖励",
                    "coin.tomorrow_receive": "领取明日奖励", "paybonus.collect": "领取气泡",
                    "video.sign_reward": "签到领奖", "video.treasure_reward": "开宝箱",
                    "video.turntable_draw": "转盘抽奖", "eggs.feed": "喂食", "eggs.collect": "收蛋"}
    if verbose and task_id is not None:
        pieces.append("任务编号=%s" % task_id)
    if verbose and endpoint:
        pieces.append("具体操作=%s" % action_names.get(endpoint, endpoint))
    if verbose:
        for key, label in (("code", "业务码"), ("http_status", "HTTP状态"), ("task_type", "任务类型"),
                           ("task_status", "任务状态"), ("sign_status", "签到状态")):
            if details.get(key) is not None:
                pieces.append("%s=%s" % (label, details[key]))
    if details.get("food") is not None:
        pieces.append("当前饲料=%s" % details["food"])
    if details.get("next_eligible_at") is not None:
        try:
            stamp = float(details["next_eligible_at"])
            if stamp > 100_000_000_000:
                stamp /= 1000
            if not math.isfinite(stamp) or stamp <= 0:
                raise ValueError()
            available = datetime.fromtimestamp(stamp, BUSINESS_TZ)
            wait = max(0, math.ceil(stamp - datetime.now(BUSINESS_TZ).timestamp()))
            pieces.append("下次可领取：%s（还需%s）" % (available.strftime("%Y-%m-%d %H:%M:%S"), format_duration(wait)))
        except (ValueError, TypeError, OSError, OverflowError):
            pieces.append("冷却时间未识别")
    if isinstance(details.get("skipped_modules"), (list, tuple)):
        pieces.append("后续未运行：" + "、".join(MODULE_LABELS.get(name, str(name)) for name in details["skipped_modules"]))
    if isinstance(details.get("pending_keys"), (list, tuple)):
        pieces.append("上次有%d项操作尚未核实" % len(details["pending_keys"]))
    if details.get("recovered"):
        pieces.append("已复查上次未确认的操作")
    evidence = details.get("evidence")
    if isinstance(evidence, dict):
        for key, label in (("collected_ids", "已清空气泡"), ("pending_ids", "未确认气泡")):
            if isinstance(evidence.get(key), list):
                pieces.append("%s：%d个" % ({"collected_ids": "已确认领取气泡", "pending_ids": "仍未确认气泡"}[key], len(evidence[key])))
        for before, after, label in (("before_food", "after_food", "饲料"),
                                     ("before_eggs", "after_eggs", "鸡蛋"), ("before", "after", "变化")):
            if evidence.get(before) is not None and evidence.get(after) is not None:
                pieces.append("%s：%s → %s" % (label, evidence[before], evidence[after]))
    return " | ".join(pieces)


def format_counts(counts):
    """中文事件统计；不把开始、空任务或恢复事件当作领取任务数。"""
    return "；".join("%s：%d项" % (label, counts[state]) for state, label in STATE_LABELS.items()
                    if state != "INFO" and counts.get(state)) or "没有需要特别说明的任务"


def counts_level(counts):
    """按最严重的事件确定汇总等级，待核验结果不会显示为正常完成。"""
    if any(counts.get(state, 0) for state in ERROR_STATES):
        return "ERROR"
    if any(counts.get(state, 0) for state in WARNING_STATES):
        return "WARNING"
    return "INFO"


def account_secrets(account):
    """统一收集账号凭据和代理认证信息，供请求与终端输出脱敏。"""
    values = {account.token, account.proxy}
    if account.proxy:
        proxy = urllib.parse.urlsplit(account.proxy)
        values.update(urllib.parse.unquote(value) for value in (proxy.username, proxy.password) if value)
    return values


def strict_int(value, label):
    """接受整数及整数字符串；拒绝布尔值、浮点数和缺失值。"""
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        return int(value.strip())
    raise ContractError("%s 必须是明确整数，不能缺失或使用布尔值" % label)


def object_field(obj, key):
    """读取必须存在的对象字段，缺失或类型错误时抛出契约异常。"""
    if not isinstance(obj, dict) or not isinstance(obj.get(key), dict):
        raise ContractError("缺少对象字段 %s 或字段类型错误" % key)
    return obj[key]


def list_field(obj, key):
    """读取必须存在的列表字段；空列表有效，缺失列表无效。"""
    if not isinstance(obj, dict) or not isinstance(obj.get(key), list):
        raise ContractError("缺少列表字段 %s 或字段类型错误" % key)
    return obj[key]


# =============================================================================
# 03 · 请求结果与执行状态
# =============================================================================

@dataclass
class Result:
    """统一请求结果；data 保留响应根对象，SUCCESS 才表示请求成功。"""

    state: str
    data: Optional[dict] = None
    code: Any = None
    message: str = ""
    http_status: Optional[int] = None
    # 请求已发送但结果不确定时标记，交由核验流程处理。
    ambiguous: bool = False

    @property
    def ok(self):
        return self.state == "SUCCESS"


def require_result(result):
    """确认请求成功后返回响应对象，否则保留原失败状态抛出异常。"""
    if not result.ok:
        raise ModuleError(result.state, result.message or "接口未成功",
                          code=result.code, http_status=result.http_status)
    if not isinstance(result.data, dict):
        raise ContractError("接口响应不是对象")
    return result.data


@dataclass(frozen=True)
class Endpoint:
    """登记接口地址、业务类别、操作性质及明确的业务状态码。"""

    name: str
    url: str
    # READ 查询 / AUTH 认证 / WRITE 写操作 / UNKNOWN 未确认语义。
    kind: str
    family: str
    success_codes: tuple = (0,)
    auth_codes: tuple = ()
    already_codes: tuple = ()
    quota_codes: tuple = ()
    unavailable_codes: tuple = ()
    allow_code_less: bool = False


@dataclass
class Verification:
    """查询核验结果：SUCCESS 已确认、PENDING 未完成、UNKNOWN 不确定。"""

    state: str
    message: str = ""
    evidence: dict = field(default_factory=dict)


@dataclass
class Outcome:
    """写动作的最终处理结果，包含账本标识及业务状态。"""

    state: str
    message: str = ""
    key: str = ""
    code: Any = None


# =============================================================================
# 04 · 运行配置与账号加载
# =============================================================================

@dataclass
class Config:
    """运行配置与参数边界；状态映射必须来自已确认的接口规则。"""

    mode: str = "inspect"
    state_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parent / ".meituan_state")
    # 网络限制：连接、读取分别设超时，只有查询允许有限重试。
    connect_timeout: float = 5
    read_timeout: float = 15
    query_retries: int = 2
    verify_attempts: int = 2
    # 每账号每轮预算：动作次数上限不等于活动的每日上限。
    run_budget: float = 180
    max_actions: int = 30
    max_draws: int = 3
    max_feeds: int = 1
    batch_size: int = 20
    # 活动与状态映射：仅使用已经确认的字段和明确整数状态。
    enabled_modules: tuple = ("coin", "paybonus", "video", "eggs")
    sign_status_field: str = "signStatus"
    sign_ready_values: tuple = (1,)
    sign_done_values: tuple = (2,)
    coin_ready_values: tuple = (1, 2)
    # 输出与认证：报告可选，平台失效码需依据真实响应配置。
    json_report: Optional[Path] = None
    auth_codes: tuple = ()
    log_level: str = "INFO"

    def __post_init__(self):
        """检查模式、预算、模块及状态映射的合法边界。"""
        if self.mode not in ("plan", "inspect", "execute"):
            raise ConfigError("运行模式必须为 plan、inspect 或 execute")
        self.state_dir = Path(self.state_dir)
        if not isinstance(self.log_level, str) or self.log_level.upper() not in LOG_LEVELS:
            raise ConfigError("日志等级仅支持 DEBUG、INFO、WARNING、ERROR")
        self.log_level = self.log_level.upper()
        for key in ("connect_timeout", "read_timeout", "run_budget"):
            value = getattr(self, key)
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ConfigError("%s 必须为正数" % key)
        bounds = {"query_retries": (0, 5), "verify_attempts": (1, 5), "max_actions": (1, 1000),
                  "max_draws": (0, 100), "max_feeds": (0, 100), "batch_size": (1, 100)}
        for key, (low, high) in bounds.items():
            value = getattr(self, key)
            if type(value) is not int or not low <= value <= high:
                raise ConfigError("%s 必须为 %s～%s 的整数" % (key, low, high))
        if not self.enabled_modules or any(m not in ("coin", "paybonus", "video", "eggs")
                                           for m in self.enabled_modules):
            raise ConfigError("活动仅支持 coin,paybonus,video,eggs")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", self.sign_status_field):
            raise ConfigError("签到状态字段格式错误")
        for key in ("sign_ready_values", "sign_done_values", "coin_ready_values"):
            values = getattr(self, key)
            if not values or any(type(v) is not int for v in values):
                raise ConfigError("%s 必须包含明确整数状态值" % key)
        if set(self.sign_ready_values) & set(self.sign_done_values):
            raise ConfigError("签到可领取与已完成状态不能重叠")
        if set(self.coin_ready_values) & {3, 4}:
            raise ConfigError("币中心可执行状态不能包含已领奖/待领奖状态")
        if any(type(value) is not int for value in self.auth_codes):
            raise ConfigError("平台登录失效码必须为明确整数")
        if self.json_report is not None:
            self.json_report = validate_report_path(self.json_report, self.state_dir)


@dataclass
class Account:
    """账号配置；使用稳定 UID 生成本地标识，不将 token 写入身份键。"""

    name: str
    token: str
    uid: str
    uuid: str
    proxy: str = ""

    def __post_init__(self):
        self.name = str(self.name).strip() or "账号"
        self.token = str(self.token).strip()
        self.uid = str(self.uid).strip()
        if re.fullmatch(r"\d{1,20}", self.uid):
            self.uid = str(int(self.uid))
        self.uuid = str(self.uuid).strip()
        self.proxy = str(self.proxy).strip()

    @property
    def key(self):
        """根据规范化 UID 生成稳定标识，用于账本、缓存和账号锁。"""
        return hashlib.sha256(("meituan:" + self.uid).encode()).hexdigest()[:24]


def resolve_mode(cli_mode, environ=None):
    """按命令行、MT_MODE、默认巡检选择模式，并检查兼容开关冲突。"""
    env = os.environ if environ is None else environ
    dry = env.get("MT_DRYRUN", "").strip()
    if dry not in ("", "0", "1"):
        raise ConfigError("MT_DRYRUN 只能为 0 或 1")
    mode = cli_mode or env.get("MT_MODE", "").strip() or "inspect"
    if mode not in ("plan", "inspect", "execute"):
        raise ConfigError("MT_MODE/--mode 仅支持 plan、inspect、execute")
    if dry == "1" and mode == "execute":
        raise ConfigError("execute 与 MT_DRYRUN=1 冲突，请明确选择运行模式")
    return mode


def load_accounts(environ=None):
    """加载并集中校验账号；多账号配置错误时不回退到单账号。"""
    env = os.environ if environ is None else environ
    raw = env.get("MT_ACCOUNTS", "").strip()
    accounts, issues = [], []
    if raw:
        for index, line in enumerate(raw.splitlines(), 1):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            if not 4 <= len(parts) <= 5:
                issues.append("MT_ACCOUNTS 第%d行需要 备注|token|uid|uuid|代理(可空)" % index)
                continue
            accounts.append(Account(*parts))
    else:
        accounts.append(Account("主号", env.get("MT_TOKEN", ""), env.get("MT_USER_ID", ""),
                                env.get("MT_UUID", ""), env.get("MT_PROXY", "")))
    seen = set()
    for index, account in enumerate(accounts, 1):
        label = "账号配置%d" % index
        if not account.token or any(ch.isspace() for ch in account.token):
            issues.append(label + " token 为空或含空白")
        if not re.fullmatch(r"\d{1,20}", account.uid) or int(account.uid or "0") <= 0:
            issues.append(label + " uid 必须为正整数")
        if not account.uuid or not re.fullmatch(r"[A-Za-z0-9_-]+", account.uuid):
            issues.append(label + " 缺少真实设备 UUID 或格式错误")
        if account.proxy:
            try:
                parsed = urllib.parse.urlsplit(account.proxy)
                if parsed.scheme not in ("http", "https", "socks5", "socks5h") or not parsed.hostname or not parsed.port:
                    raise ValueError()
            except ValueError:
                issues.append(label + " 代理格式错误")
        if account.key in seen:
            issues.append(label + " 与其他账号 UID 重复")
        seen.add(account.key)
    if not accounts:
        issues.append("没有有效账号配置")
    if issues:
        raise ConfigError("；".join(issues))
    return accounts


def _code_matches(code, values):
    """严格比较业务码及其类型，避免 False 被误判成数值 0。"""
    return type(code) in (int, str) and any(type(code) is type(v) and code == v for v in values)


# =============================================================================
# 05 · 统一网络请求与模式控制
# =============================================================================

class HttpClient:
    """统一网络入口：模式拦截、域名校验、有限查询重试与响应解析。"""

    def __init__(self, account, config, session=None, clock=None, sleeper=None):
        self.account, self.config = account, config
        self.clock, self.sleeper = clock or time.monotonic, sleeper or time.sleep
        self.deadline = self.clock() + config.run_budget
        self.secrets = account_secrets(account)
        self.account_expired = False
        if session is None and requests is None:
            raise ConfigError("缺少 requests；请先执行 python -m pip install requests")
        self.session = session if session is not None else requests.Session()
        self.session.trust_env = False
        self.session.proxies.update({"http": account.proxy, "https": account.proxy} if account.proxy else {})
        if session is None:
            adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=4, max_retries=0)
            self.session.mount("https://", adapter)

    def close(self):
        self.session.close()

    def _remember_secrets(self, value):
        if isinstance(value, dict):
            for key, item in value.items():
                if SENSITIVE.search(str(key)) and isinstance(item, str) and item:
                    self.secrets.add(item)
                else:
                    self._remember_secrets(item)
        elif isinstance(value, list):
            for item in value:
                self._remember_secrets(item)

    def _pause(self, attempt, response=None):
        """在预算范围内等待退避时间，并尊重可解析的 Retry-After。"""
        delay = min(2 ** attempt, 8)
        if response is not None:
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                try:
                    delay = max(delay, float(retry_after))
                except (ValueError, TypeError):
                    from email.utils import parsedate_to_datetime
                    try:
                        delay = max(delay, (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds())
                    except (ValueError, TypeError, OverflowError):
                        pass
        if not math.isfinite(delay) or self.clock() + max(delay, 0) >= self.deadline:
            return False
        self.sleeper(max(delay, 0))
        return True

    def request(self, endpoint, body=None, headers=None, params=None, form=False):
        """按登记语义发送请求；仅查询有限重试，写请求不自动重放。"""
        if self.config.mode == "plan":
            return Result("BLOCKED", message="离线计划模式禁止网络请求")
        if endpoint.kind not in ("READ", "AUTH", "WRITE"):
            return Result("UNSUPPORTED", message="接口语义未确认，禁止调用")
        if endpoint.kind == "WRITE" and self.config.mode != "execute":
            return Result("BLOCKED", message="巡检模式禁止写操作")
        if self.account_expired:
            return Result("AUTH_EXPIRED", message="平台登录凭据已失效，停止该账号请求")
        parsed = urllib.parse.urlsplit(endpoint.url)
        expected_hosts = {"coin": "game.meituan.com", "paybonus": "npay.meituan.com",
                          "video": "content.meituan.com", "eggs": "grocery-game.meituan.com"}
        if parsed.scheme != "https" or parsed.hostname != expected_hosts.get(endpoint.family):
            return Result("UNSUPPORTED", message="目标地址不属于登记的活动域名")
        total = 1 + (self.config.query_retries if endpoint.kind == "READ" else 0)
        self._remember_secrets(body)
        for attempt in range(total):
            remaining = self.deadline - self.clock()
            if remaining <= 0:
                return Result("FAILED", message="本账号运行预算已用完")
            response = None
            log("请求 %s | 第%d/%d次" % (endpoint.name, attempt + 1, total),
                level="DEBUG", account=self.account.name, module=endpoint.family,
                secrets=self.secrets, threshold=self.config.log_level)
            try:
                call = dict(headers=dict(headers or {}), params=params,
                            timeout=(min(self.config.connect_timeout, remaining),
                                     min(self.config.read_timeout, remaining)), allow_redirects=False)
                call["data"] = (body or {}) if form else json.dumps(body or {}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                response = self.session.post(endpoint.url, **call)
                status = response.status_code
                if status in (429, 500, 502, 503, 504) and endpoint.kind == "READ" and attempt < total - 1:
                    log("查询返回 HTTP %d，检查预算后重试" % status, level="DEBUG",
                        account=self.account.name, module=endpoint.family,
                        secrets=self.secrets, threshold=self.config.log_level)
                    if self._pause(attempt, response):
                        continue
                if not 200 <= status < 300:
                    state = "AUTH_EXPIRED" if status == 401 else "FAILED"
                    if status == 401 and (endpoint.kind == "AUTH" or endpoint.family in ("paybonus", "eggs")):
                        self.account_expired = True
                    if endpoint.kind == "WRITE" and (status >= 500 or 300 <= status < 400):
                        state = "UNKNOWN"
                    return Result(state, message="HTTP %d，未读取业务成功结果" % status,
                                  http_status=status, ambiguous=state == "UNKNOWN")
                try:
                    payload = response.json()
                except (ValueError, TypeError):
                    state = "UNKNOWN" if endpoint.kind == "WRITE" else "FAILED"
                    return Result(state, message="响应不是有效 JSON", http_status=status, ambiguous=state == "UNKNOWN")
                if not isinstance(payload, dict):
                    state = "UNKNOWN" if endpoint.kind == "WRITE" else "FAILED"
                    return Result(state, message="JSON 根节点不是对象", http_status=status, ambiguous=state == "UNKNOWN")
                self._remember_secrets(payload)
                if endpoint.family == "paybonus":
                    code = payload.get("status")
                else:
                    code = payload.get("code")
                    if code is None and isinstance(payload.get("error"), dict):
                        code = payload["error"].get("code")
                message = redact(str(payload.get("msg") or payload.get("message") or ""), self.secrets)[:300]
                if _code_matches(code, endpoint.auth_codes + self.config.auth_codes):
                    state = "AUTH_EXPIRED"
                    if _code_matches(code, self.config.auth_codes):
                        self.account_expired = True
                elif _code_matches(code, endpoint.already_codes):
                    state = "ALREADY_DONE"
                elif _code_matches(code, endpoint.quota_codes):
                    state = "QUOTA_EXHAUSTED"
                elif _code_matches(code, endpoint.unavailable_codes):
                    state = "UNAVAILABLE"
                elif _code_matches(code, endpoint.success_codes) or (code is None and endpoint.allow_code_less):
                    state = "SUCCESS"
                else:
                    state = "FAILED"
                    if type(code) not in (int, str) and endpoint.kind == "WRITE":
                        state = "UNKNOWN"
                    if not message:
                        message = "业务状态缺失、类型错误或未成功（code=%s）" % redact(str(code), self.secrets)
                return Result(state, payload, code, message, status, state == "UNKNOWN")
            except Exception as error:
                if requests is None or not isinstance(error, requests.exceptions.RequestException):
                    raise
                retryable = isinstance(error, (requests.exceptions.Timeout, requests.exceptions.ConnectionError))
                if retryable and endpoint.kind == "READ" and attempt < total - 1:
                    log("查询发生%s，检查预算后重试" % type(error).__name__, level="DEBUG",
                        account=self.account.name, module=endpoint.family,
                        secrets=self.secrets, threshold=self.config.log_level)
                    if self._pause(attempt):
                        continue
                state = "UNKNOWN" if endpoint.kind == "WRITE" else "FAILED"
                return Result(state, message="%s：%s" % (type(error).__name__, redact(str(error), self.secrets)),
                              ambiguous=state == "UNKNOWN")
            finally:
                if response is not None:
                    response.close()
        return Result("FAILED", message="查询重试预算用完")


# =============================================================================
# 06 · 执行账本、查询缓存与账号锁
# =============================================================================

class Ledger:
    """持久保存动作与缓存，并通过操作系统文件锁隔离同账号进程。"""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS actions (
                key TEXT PRIMARY KEY, account TEXT NOT NULL, identity TEXT NOT NULL,
                endpoint TEXT NOT NULL, cycle TEXT NOT NULL, state TEXT NOT NULL,
                before TEXT NOT NULL DEFAULT '{}', message TEXT NOT NULL DEFAULT '',
                evidence TEXT NOT NULL DEFAULT '{}', created REAL NOT NULL, updated REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS action_account_state ON actions(account,state);
            CREATE TABLE IF NOT EXISTS cache (
                account TEXT NOT NULL, name TEXT NOT NULL, payload TEXT NOT NULL, updated REAL NOT NULL,
                PRIMARY KEY(account,name));
        """)
        self.db.commit()
        self.locks = {}

    def _row(self, row):
        value = dict(row)
        value["before"] = read_cached_object(value["before"], "动作基线 " + value["key"][:12])
        value["evidence"] = read_cached_object(value["evidence"], "核验记录 " + value["key"][:12])
        return value

    def begin(self, account, identity, endpoint, cycle):
        """持久登记发送中的动作；相同身份与周期返回已有记录。"""
        key = hashlib.sha256(json.dumps([account, identity, endpoint, cycle], ensure_ascii=False).encode()).hexdigest()
        now = time.time()
        with self.db:
            cursor = self.db.execute("INSERT OR IGNORE INTO actions(key,account,identity,endpoint,cycle,state,created,updated) VALUES(?,?,?,?,?,'SENDING',?,?)",
                                     (key, account, identity, endpoint, cycle, now, now))
        value = self._row(self.db.execute("SELECT * FROM actions WHERE key=?", (key,)).fetchone())
        value["created_new"] = cursor.rowcount == 1
        return value

    def finish(self, key, state, message="", evidence=None):
        """更新动作终态与核验依据，提交后供后续运行恢复。"""
        with self.db:
            self.db.execute("UPDATE actions SET state=?,message=?,evidence=?,updated=? WHERE key=?",
                            (state, str(redact(message)), json.dumps(redact(evidence or {}), ensure_ascii=False), time.time(), key))

    def pending(self, account):
        """读取指定账号尚未确认的 SENDING 和 UNKNOWN 动作。"""
        return [self._row(row) for row in self.db.execute(
            "SELECT * FROM actions WHERE account=? AND state IN ('SENDING','UNKNOWN') ORDER BY created", (account,))]

    def get(self, key):
        row = self.db.execute("SELECT * FROM actions WHERE key=?", (key,)).fetchone()
        return self._row(row) if row is not None else None

    def repeat_identity(self, account, endpoint, cycle, base):
        """
        为可重复动作区分相同资源基线的不同轮次。

        历史成功后重新取得的饲料或次数可生成新序号；未知、发送中或
        明确失败沿用原身份，仍交由统一动作入口拦截或核验。
        """
        base, cycle = str(base), str(cycle)
        prefix = base + ":repeat:"
        matches = []
        for row in self.db.execute(
                "SELECT identity,state FROM actions WHERE account=? AND endpoint=? AND cycle=? ORDER BY created DESC,rowid DESC",
                (account, endpoint, cycle)):
            identity = row["identity"]
            if identity == base:
                matches.append((identity, row["state"], 0))
            elif identity.startswith(prefix) and re.fullmatch(r"[1-9][0-9]*", identity[len(prefix):]):
                matches.append((identity, row["state"], int(identity[len(prefix):])))
        if not matches:
            return base
        # 逻辑序号决定先后，系统时钟回拨不会把失败误当成旧记录。
        latest_identity, latest_state, latest_number = max(matches, key=lambda item: item[2])
        if latest_state not in ("SUCCESS", "ALREADY_DONE"):
            return latest_identity
        return prefix + str(latest_number + 1)

    def snapshot(self, account, name, payload):
        """保存该账号最近一次脱敏查询或资产快照，供离线计划使用。"""
        with self.db:
            self.db.execute("INSERT INTO cache VALUES(?,?,?,?) ON CONFLICT(account,name) DO UPDATE SET payload=excluded.payload,updated=excluded.updated",
                            (account, name, json.dumps(redact(payload), ensure_ascii=False), time.time()))

    def cached(self, account):
        return [{"name": row["name"], "payload": read_cached_object(row["payload"], row["name"]), "updated": row["updated"]}
                for row in self.db.execute("SELECT name,payload,updated FROM cache WHERE account=?", (account,))]

    def acquire(self, account):
        """非阻塞获取账号文件锁；占用时抛出 LockBusy。"""
        if account in self.locks:
            raise LockBusy("当前账号已经被本进程锁定")
        lock_dir = self.path.parent / "locks"
        lock_dir.mkdir(exist_ok=True)
        lock_name = hashlib.sha256(str(account).encode()).hexdigest()
        handle = (lock_dir / (lock_name + ".lock")).open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0, 2)
                if handle.tell() == 0:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            handle.close()
            raise LockBusy("同账号有其他进程正在运行") from error
        self.locks[account] = handle

    def release(self, account):
        """释放本进程持有的账号锁，其他进程的锁不受影响。"""
        handle = self.locks.pop(account, None)
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def close(self):
        for account in list(self.locks):
            self.release(account)
        self.db.close()


# =============================================================================
# 07 · 任务执行、写后核验与资产报告
# =============================================================================

class Runtime:
    """账号执行上下文，协调查询、账本、写后核验、资产与报告。"""

    def __init__(self, account, config, ledger, client=None, shared_secrets=None):
        self.account, self.config, self.ledger = account, config, ledger
        self.client = client if client is not None else HttpClient(account, config)
        # 多账号共用凭据集合，备注、响应及 DEBUG 日志均能隐藏其他账号的凭据。
        self.shared_secrets = shared_secrets if shared_secrets is not None else set()
        self.shared_secrets.update(account_secrets(account))
        self.shared_secrets.update(getattr(self.client, "secrets", ()))
        self.client.secrets = self.shared_secrets
        self.started = time.monotonic()
        self.events, self.assets = [], {}
        self.action_count = 0
        self.confirmed_rewards = []

    def clean(self, value):
        return redact(value, self.secrets())

    def secrets(self):
        self.shared_secrets.update(getattr(self.client, "secrets", ()))
        return self.shared_secrets

    def record(self, module, state, message, **details):
        """记录脱敏事件并输出日志，保留状态、模块和核验细节。"""
        # 状态与模块是程序枚举，不能因凭据恰好同名而被脱敏替换。
        event = dict(module=module, state=state, message=self.clean(message), details=self.clean(details),
                     time=datetime.now(BUSINESS_TZ).isoformat())
        self.events.append(event)
        extra = format_event_details(event["details"], verbose=self.config.log_level == "DEBUG")
        text = str(event["message"]) + ("（" + extra + "）" if extra else "")
        log(text, account=self.account.name, module=module, state=state,
            secrets=self.secrets(), threshold=self.config.log_level)
        return event

    def check_deadline(self):
        """在任务边界检查每账号预算，超时后阻止后续动作。"""
        if time.monotonic() - self.started >= self.config.run_budget:
            raise ModuleError("FAILED", "本账号运行时间预算已用完")

    def business_day(self, result=None):
        """优先依据服务端时间确定业务日，缺失时使用北京时间。"""
        payload = result.data if isinstance(result, Result) else result
        stamp = None
        if isinstance(payload, dict):
            stamp = payload.get("systemTimeStamp")
            if stamp is None and isinstance(payload.get("data"), dict):
                stamp = payload["data"].get("systemTimeStamp")
        if stamp is not None:
            try:
                number = strict_int(stamp, "systemTimeStamp")
                if number > 100_000_000_000:
                    number /= 1000
                if number > 0:
                    return datetime.fromtimestamp(number, BUSINESS_TZ).date().isoformat()
            except (ContractError, ValueError, OSError, OverflowError):
                pass
        return datetime.now(BUSINESS_TZ).date().isoformat()

    def asset(self, name, value, unit):
        """保存同名资产的首末快照与差值，保持原始单位。"""
        current = self.assets.setdefault(name, {"before": value, "after": value, "unit": unit, "samples": 0})
        current["after"] = value
        current["samples"] += 1
        current["delta"] = (value - current["before"] if type(value) in (int, float)
                            and type(current["before"]) in (int, float) else None)
        self.ledger.snapshot(self.account.key, "asset:" + name, self.clean(current))

    def query(self, name, body=None, headers=None, params=None, form=False):
        """只允许登记的查询和认证接口；成功查询保存为脱敏缓存。"""
        self.check_deadline()
        endpoint = ENDPOINTS.get(name)
        if endpoint is None or endpoint.kind not in ("READ", "AUTH"):
            return Result("UNSUPPORTED", message="查询入口禁止未登记端点及写操作")
        result = self.client.request(endpoint, body, headers=headers, params=params, form=form)
        log("查询结果=%s | %s" % (STATE_LABELS.get(result.state, result.state),
                                 format_event_details({"code": result.code, "http_status": result.http_status}, verbose=True)),
            level="DEBUG", account=self.account.name, module=endpoint.family,
            secrets=self.secrets(), threshold=self.config.log_level)
        if result.ok and endpoint.kind == "READ":
            self.ledger.snapshot(self.account.key, name, self.clean(result.data))
        return result

    def _verify(self, verify):
        """有限次数查询核验；无法确认或核验异常统一保留 UNKNOWN。"""
        verification = Verification("UNKNOWN", "尚未核验")
        for attempt in range(self.config.verify_attempts):
            try:
                self.check_deadline()
                value = verify()
                if not isinstance(value, Verification) or value.state not in ("SUCCESS", "PENDING", "UNKNOWN"):
                    verification = Verification("UNKNOWN", "核验函数未返回有效状态")
                else:
                    verification = value
            except Exception as error:
                verification = Verification("UNKNOWN", "核验失败：" + self.clean(str(error)))
            if verification.state == "SUCCESS":
                break
            if attempt < self.config.verify_attempts - 1:
                sleeper = getattr(self.client, "sleeper", lambda seconds: None)
                if time.monotonic() - self.started + 1 < self.config.run_budget:
                    sleeper(1)
        return verification

    def action(self, name, body, identity, verify, headers=None, params=None, form=False, cycle=None):
        """
        先检查模式和历史记录，再登记、发送及核验写动作。
        
        发送中或未知记录仅重新核验，不直接重发。未发送的预算跳过
        不写入终态账本，保证下一轮仍可处理。
        """
        self.check_deadline()
        endpoint = ENDPOINTS.get(name)
        if endpoint is None or endpoint.kind != "WRITE":
            self.record(name.split(".")[0], "UNSUPPORTED", "写入口禁止未确认的端点")
            return Outcome("UNSUPPORTED", "端点未确认")
        if self.config.mode != "execute":
            self.record(endpoint.family, "PLANNED", "巡检发现可执行动作，未写入", endpoint=name, identity=identity)
            return Outcome("PLANNED", "巡检未执行")
        cycle = str(cycle or self.business_day())
        identity = str(identity)
        expected_key = hashlib.sha256(json.dumps([self.account.key, identity, name, cycle], ensure_ascii=False).encode()).hexdigest()
        unresolved = [row for row in self.ledger.pending(self.account.key)
                      if row["endpoint"] == name and row["key"] != expected_key]
        if unresolved:
            self.record(endpoint.family, "UNKNOWN", "同端点存在未解决的历史写操作，暂停新动作",
                        endpoint=name, pending_keys=[r["key"] for r in unresolved])
            return Outcome("UNKNOWN", "历史写操作尚未核验")
        if self.action_count >= self.config.max_actions and self.ledger.get(expected_key) is None:
            self.record(endpoint.family, "SKIPPED", "单轮动作数量已达上限，未登记未发送动作")
            return Outcome("SKIPPED", "动作预算已用完")
        row = self.ledger.begin(self.account.key, str(identity), name, cycle)
        key = row["key"]
        result = None
        if not row["created_new"]:
            if row["state"] in ("SUCCESS", "ALREADY_DONE"):
                self.record(endpoint.family, "ALREADY_DONE", "账本已记录该动作成功，跳过重复执行", endpoint=name)
                return Outcome("ALREADY_DONE", "已确认成功", key)
            if row["state"] not in ("SENDING", "UNKNOWN"):
                self.record(endpoint.family, row["state"], "账本已有本周期结果，未重复写入", endpoint=name)
                return Outcome(row["state"], row["message"], key)
        else:
            self.action_count += 1
            try:
                result = self.client.request(endpoint, body, headers=headers, params=params, form=form)
            except BaseException:
                self.ledger.finish(key, "UNKNOWN", "写请求执行期间中断，等待核验")
                raise
            if result.state not in ("SUCCESS", "UNKNOWN", "ALREADY_DONE"):
                self.ledger.finish(key, result.state, self.clean(result.message), {"code": result.code})
                self.record(endpoint.family, result.state, result.message or "动作未成功", endpoint=name,
                            identity=identity, code=result.code, http_status=result.http_status)
                return Outcome(result.state, result.message, key, result.code)
        verification = self._verify(verify)
        state = "SUCCESS" if verification.state == "SUCCESS" else "UNKNOWN"
        message = self.clean(verification.message or "尚不能确认写操作结果")
        self.ledger.finish(key, state, message, self.clean(verification.evidence))
        self.record(endpoint.family, state, message, endpoint=name, identity=identity,
                    key=key, evidence=verification.evidence,
                    code=result.code if result else None, http_status=result.http_status if result else None)
        if state == "SUCCESS" and result is not None and isinstance(result.data, dict):
            data = result.data.get("data")
            rewards = data.get("rewardList") if isinstance(data, dict) else None
            if isinstance(rewards, list):
                self.confirmed_rewards.append(self.clean({"endpoint": name, "rewards": rewards,
                                                         "unit": "接口原始单位，未折算"}))
        return Outcome(state, message, key, result.code if result else None)

    def report(self):
        """汇总事件、资产和已核验奖励；历史未确认动作计入 UNKNOWN。"""
        counts = dict(Counter(event["state"] for event in self.events))
        pending = self.ledger.pending(self.account.key)
        if pending:
            counts["UNKNOWN"] = max(counts.get("UNKNOWN", 0), len(pending))
        safe_pending = []
        for row in pending:
            safe = dict(row)
            for key in ("identity", "before", "message", "evidence"):
                safe[key] = self.clean(safe[key])
            safe_pending.append(safe)
        # 文本与响应细节脱敏，机器状态和计数保留其程序语义。
        return {"account": self.clean(self.account.name), "account_key": self.account.key,
                "mode": self.config.mode, "counts": counts, "events": self.events,
                "assets": self.clean(self.assets), "confirmed_rewards": self.clean(self.confirmed_rewards),
                "pending_actions": safe_pending,
                "duration_seconds": round(max(0, time.monotonic() - self.started), 3),
                "actions_sent": self.action_count}

    def summary(self):
        """打印账号统计和资产快照；汇总本身不新增事件或改变动作状态。"""
        report = self.report()
        log_section("账号结果：" + self.account.name, threshold=self.config.log_level,
                    secrets=self.secrets())
        log("本账号处理结果：" + format_counts(report["counts"]),
            level=counts_level(report["counts"]), account=self.account.name, module="summary",
            secrets=self.secrets(), threshold=self.config.log_level)
        log("已发送操作请求：%d次；账本中尚未确认：%d项；用时：%s" %
            (report["actions_sent"], len(report["pending_actions"]),
             format_duration(report["duration_seconds"])),
            level="WARNING" if report["pending_actions"] else "INFO",
            account=self.account.name, module="summary",
            secrets=self.secrets(), threshold=self.config.log_level)
        if report["pending_actions"]:
            log("待核实表示上次操作结果暂时无法确认；脚本不会直接重试，下次运行会先检查结果。",
                level="WARNING", account=self.account.name, module="summary",
                secrets=self.secrets(), threshold=self.config.log_level)
        for name, snapshot in report["assets"].items():
            unit = snapshot["unit"]
            if snapshot["samples"] < 2:
                text = "%s：%s %s（本轮只查询到一次，无法比较变化）" % (name, snapshot["after"], unit)
            else:
                delta = snapshot.get("delta")
                change = "%+g" % delta if type(delta) in (int, float) and math.isfinite(delta) else "未知"
                text = "%s：%s → %s %s（变化 %s %s；不一定全部由本次运行造成）" % (
                    name, snapshot["before"], snapshot["after"], unit, change, unit)
            log(text, account=self.account.name, module="assets",
                secrets=self.secrets(), threshold=self.config.log_level)
        if not report["assets"]:
            log("本轮没有查到可展示的资产余额。", account=self.account.name, module="assets",
                secrets=self.secrets(), threshold=self.config.log_level)
        return report



# =============================================================================
# 08 · 活动端点登记与操作分类
# =============================================================================

# 活动适配层：请求与写动作均交由 Runtime 统一管理。
import math
import secrets
import time
import urllib.parse

APP_UA = ("AiMeiTuan /OnePlus-15-PGP110-2257-1080-480-12.70.402-1200700402-"
          "0b8bcc285b3249c48654c61e404fc066a179651021161753811-Oppo1")
WV_UA = ("Mozilla/5.0 (Linux; Android 15; PGP110 Build/AP3A.240617.008; wv) "
         "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/134.0.6998.135 "
         "Mobile Safari/537.36 TitansX/13.0.18 KNB/1.2.0 android/15 "
         "mt/com.sankuai.meituan/12.70.402 App/10120/12.70.402 MeituanGroup/12.70.402")

ENDPOINTS = {}


def _register(name, url, kind, family, **kwargs):
    """登记活动端点；未确认语义的端点保持 UNKNOWN，禁止调用。"""
    ENDPOINTS[name] = Endpoint(name, url, kind, family, **kwargs)


for _name, _path, _kind in (
    ("login", "login/loginMgc", "AUTH"),
    ("balance", "msg/mtb/info", "READ"),
    ("tasks", "msg/task/front_config", "READ"),
    ("complete", "msg/task/complete_and_reward", "WRITE"),
    ("reward", "msg/task/reward", "WRITE"),
    ("tomorrow_info", "msg/tomorrow_reward/info", "READ"),
    ("tomorrow_receive", "msg/tomorrow_reward/receive", "WRITE"),
):
    _register("coin." + _name, "https://game.meituan.com/coin-home/" + _path,
              _kind, "coin", quota_codes=(3024,), allow_code_less=_name == "login")

for _name, _path, _kind in (
    ("balance", "balance", "READ"),
    ("overview", "overviewV5", "READ"),
    ("collect", "batchCollect", "WRITE"),
):
    _register("paybonus." + _name,
              "https://npay.meituan.com/conch/paybonus/" + _path,
              _kind, "paybonus", success_codes=("success",))

for _name, _path, _kind in (
    ("login", "/video/login/mt", "AUTH"),
    ("sign_query", "/video/signTask/query", "READ"),
    ("sign_reward", "/video/signTask/reward", "WRITE"),
    ("treasure_query", "/video/suspendTask/query", "READ"),
    ("treasure_reward", "/video/suspendTask/receiveReward", "WRITE"),
    ("turntable_query", "/video/turntable/queryPanel", "READ"),
    ("turntable_draw", "/video/turntable/draw", "WRITE"),
    ("assets", "/video/coinTask/watchRecordV2", "UNKNOWN"),
):
    _register("video." + _name, "https://content.meituan.com" + _path,
              _kind, "video", success_codes=(0, 200))

for _name, _path, _kind in (
    ("query", "/api/raise/query", "READ"),
    ("feed", "/api/raise/feed", "WRITE"),
    ("collect", "/api/raise/collect", "WRITE"),
    ("clockin", "/api/clockIn/sign", "UNKNOWN"),
):
    _register("eggs." + _name, "https://grocery-game.meituan.com" + _path,
              _kind, "eggs", success_codes=(0, 200), unavailable_codes=(90006,))


# =============================================================================
# 09 · 活动字段解析与子任务隔离
# =============================================================================

def _identifier(value, label):
    """校验任务或奖励 ID，保留其稳定字符串形式。"""
    if type(value) not in (str, int) or not str(value).strip():
        raise ContractError(label + " 缺失或类型不正确")
    return str(value).strip()


def _nonnegative(value, label):
    """读取非负整数，拒绝负数和不明确的字段类型。"""
    number = strict_int(value, label)
    if number < 0:
        raise ContractError(label + " 不能为负数")
    return number


def _flag(value, label):
    """仅接受布尔值或整数 0/1，不按普通字符串的真值判断状态。"""
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return value == 1
    raise ContractError(label + " 需要布尔值或整数 0/1")


def _field_alias(data, keys, label):
    """按字段优先级取值；明确的 0 或 False 不会被后备字段覆盖。"""
    for key in keys:
        if key in data:
            return data[key]
    raise ContractError(label + " 缺少字段 " + "/".join(keys))


def _subtask(rt, module, label, function):
    """记录独立子任务异常；认证失效继续抛出，以停止当前模块。"""
    rt.check_deadline()
    try:
        return function()
    except ModuleError as exc:
        rt.record(module, exc.state, label + "：" + exc.message)
        if exc.state == "AUTH_EXPIRED":
            raise
    except ContractError as exc:
        rt.record(module, "CONTRACT_ERROR", label + "：" + str(exc))
    return None


# =============================================================================
# 10 · 币中心：浏览任务与明日奖励
# =============================================================================

class CoinService:
    """币中心适配：业务认证、浏览任务、奖励领取与余额查询。"""

    def __init__(self, rt):
        self.rt, self.ac = rt, rt.account
        self.access_token = ""
        self.renewed = False

    def headers(self):
        return {"User-Agent": APP_UA, "userid": self.ac.uid,
                "csecuuid": self.ac.uuid, "token": self.ac.token,
                "yodaReady": "native", "yodaVersion": "1.18.0.394",
                "pragma-os": "MApi 1.1 com.sankuai.meituan 12.70.402 Oppo1 PGP110; Android 15",
                "csecuserid": self.ac.uid, "Content-Type": "application/json"}

    def params(self):
        return {"cn_pt": "RN", "uuid": self.ac.uuid, "token": self.ac.token,
                "userid": self.ac.uid, "p_appid": "10", "version_name": "12.70.402"}

    def login(self):
        """换取有效业务 token；缺少凭据时停止币中心模块。"""
        result = self.rt.query("coin.login", {
            "gameType": 10273, "activityId": 10082, "mtDeviceId": self.ac.uuid,
            "innerSource": "-999", "mtUserId": int(self.ac.uid),
            "nonceStr": secrets.token_hex(8), "mtToken": self.ac.token,
        }, headers=self.headers(), params=self.params())
        response = require_result(result)
        token = response.get("accessToken")
        if token is None and isinstance(response.get("data"), dict):
            token = response["data"].get("accessToken")
        if not isinstance(token, str) or not token.strip():
            raise ContractError("币中心登录未返回有效 accessToken，停止该模块")
        self.access_token = token

    def body(self, data=None):
        if not self.access_token:
            raise ContractError("币中心业务 token 为空")
        return {"activityId": 10082, "clientType": 4, "ci": 20, "gameVersion": 91,
                "versionName": "rush", "innerSource": "-999",
                "acToken": self.access_token, "data": data or {}}

    def query(self, name, data=None):
        """查询币中心状态；业务认证失效时最多重新换取一次凭据。"""
        result = self.rt.query("coin." + name, self.body(data),
                               headers=self.headers(), params=self.params())
        if result.state == "AUTH_EXPIRED" and not self.renewed:
            self.renewed = True
            self.login()
            result = self.rt.query("coin." + name, self.body(data),
                                   headers=self.headers(), params=self.params())
        return require_result(result)

    def action(self, name, data, identity, verify, cycle):
        return self.rt.action("coin." + name, self.body(data), identity, verify,
                              headers=self.headers(), params=self.params(), cycle=cycle)

    def tasks(self):
        """校验任务面板并按任务 ID 索引，重复或缺失 ID 视为异常。"""
        response = self.query("tasks", {"scenes": [3]})
        tasks = list_field(object_field(response, "data"), "taskFrontConfigList")
        by_id = {}
        for task in tasks:
            if not isinstance(task, dict):
                raise ContractError("taskFrontConfigList 包含非对象任务")
            tid = _identifier(task.get("taskId"), "taskId")
            if tid in by_id:
                raise ContractError("任务面板包含重复 taskId")
            by_id[tid] = task
        return response, by_id

    def balance(self):
        data = object_field(self.query("balance"), "data")
        if "mtbNum" not in data:
            raise ContractError("币中心余额缺少 mtbNum")
        self.rt.asset("美团币", _nonnegative(data["mtbNum"], "mtbNum"), "币")


def run_coin(rt):
    """依次查询余额、处理支持的浏览任务、领取明日奖励并记录快照。"""
    service = CoinService(rt)
    service.login()
    _subtask(rt, "coin", "领取前余额", service.balance)

    def browse():
        response, tasks = service.tasks()
        cycle = rt.business_day(response)
        if not tasks:
            rt.record("coin", "EMPTY", "任务查询成功，面板为空")
        for tid, task in tasks.items():
            rt.check_deadline()
            ttype = strict_int(task.get("type"), "任务 type")
            if ttype != 103:
                rt.record("coin", "SKIPPED", "跳过未支持的任务类型", task_id=tid, task_type=ttype)
                continue
            status = strict_int(task.get("taskStatus"), "taskStatus")
            if status == 4:
                rt.record("coin", "ALREADY_DONE", "浏览任务已完成", task_id=tid)
                continue
            if status == 3:
                endpoint = "reward"
            elif status in rt.config.coin_ready_values:
                endpoint = "complete"
            else:
                rt.record("coin", "UNSUPPORTED", "未知浏览任务状态，未执行", task_id=tid, task_status=status)
                continue

            def verify(task_id=tid):
                _, latest = service.tasks()
                current = latest.get(task_id)
                if current is None:
                    return Verification("UNKNOWN", "任务消失，无法证明已领奖")
                current_status = strict_int(current.get("taskStatus"), "taskStatus")
                if current_status == 4:
                    return Verification("SUCCESS", "查询确认任务已完成并领奖", {"taskStatus": 4})
                return Verification("PENDING", "任务尚未达到已领奖状态", {"taskStatus": current_status})

            outcome = service.action(endpoint, {"taskId": task["taskId"]}, "task:" + tid, verify, cycle)
            if outcome.state == "AUTH_EXPIRED":
                raise ModuleError("AUTH_EXPIRED", "浏览任务认证失效")

    _subtask(rt, "coin", "浏览任务", browse)

    def tomorrow():
        response = service.query("tomorrow_info")
        data = object_field(response, "data")
        info = object_field(data, "tomorrowRewardInfo")
        rewards = list_field(info, "todayRewards")
        if not rewards:
            rt.record("coin", "EMPTY", "查询成功，无当天可领的明日奖励")
            return

        def verify():
            latest = object_field(object_field(service.query("tomorrow_info"), "data"), "tomorrowRewardInfo")
            pending = list_field(latest, "todayRewards")
            if not pending:
                return Verification("SUCCESS", "查询确认当天待领奖励已清空")
            return Verification("PENDING", "仍有当天待领奖励", {"pending_count": len(pending)})

        outcome = service.action("tomorrow_receive", {}, "tomorrow", verify, rt.business_day(response))
        if outcome.state == "AUTH_EXPIRED":
            raise ModuleError("AUTH_EXPIRED", "明日奖励认证失效")

    _subtask(rt, "coin", "明日奖励", tomorrow)
    _subtask(rt, "coin", "领取后余额", service.balance)


# =============================================================================
# 11 · 笔笔返：气泡分批领取
# =============================================================================

class PaybonusService:
    """笔笔返适配：余额、气泡概览、ID 校验及领取请求构造。"""

    def __init__(self, rt):
        self.rt, self.ac = rt, rt.account

    def headers(self):
        ref_query = urllib.parse.urlencode({
            "from": "fup_app-fup-meituanbiqiandao_694967", "f": "android",
            "token": self.ac.token, "userid": self.ac.uid,
        })
        return {"User-Agent": WV_UA,
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Accept": "*/*", "Origin": "https://npay.meituan.com",
                "X-Requested-With": "com.sankuai.meituan",
                "Referer": "https://npay.meituan.com/fup/cashback/index.html?" + ref_query}

    def form(self, extra=None):
        body = {"nb_app": "group", "nb_appversion": "12.70.402", "nb_channel": "common",
                "nb_ci": "20", "nb_deviceid": self.ac.uuid, "nb_osversion": "15",
                "nb_platform": "android", "nb_uuid": self.ac.uuid,
                "nb_version": "1.0.0", "nb_location": "0_0", "userId": self.ac.uid}
        body.update(extra or {})
        return body

    def query(self, name):
        return require_result(self.rt.query("paybonus." + name, self.form(), headers=self.headers(), form=True))

    def balance(self):
        data = object_field(self.query("balance"), "data")
        if "bonusBalance" not in data:
            raise ContractError("笔笔返余额缺少 bonusBalance")
        self.rt.asset("笔笔返", _nonnegative(data["bonusBalance"], "bonusBalance"), "接口原始单位")

    def pending(self):
        """解析可领取气泡并去重；概览失败或字段缺失不会视为空列表。"""
        response = self.query("overview")
        items = list_field(object_field(response, "data"), "bonusList")
        ids, seen = [], set()
        for item in items:
            if not isinstance(item, dict):
                raise ContractError("bonusList 包含非对象气泡")
            if "canCollect" in item and not _flag(item["canCollect"], "canCollect"):
                continue
            raw = _field_alias(item, ("bonusIds", "bonusIdStr"), "气泡 ID")
            if isinstance(raw, list):
                values = raw
            elif isinstance(raw, str):
                values = raw.split(",") if raw else []
            else:
                raise ContractError("bonusIds 类型不正确")
            for value in values:
                identity = _identifier(value, "bonusId")
                if identity not in seen:
                    ids.append(identity)
                    seen.add(identity)
        return response, ids


def run_paybonus(rt):
    """按批次领取气泡；只有整批 ID 清空才确认，部分领取保留未知。"""
    service = PaybonusService(rt)
    _subtask(rt, "paybonus", "领取前余额", service.balance)
    response, pending = service.pending()
    if not pending:
        rt.record("paybonus", "EMPTY", "概览查询成功，没有可领取气泡")
    for start in range(0, len(pending), rt.config.batch_size):
        rt.check_deadline()
        batch = pending[start:start + rt.config.batch_size]
        identity = "bonus:" + ",".join(sorted(batch))

        def verify(ids=tuple(batch)):
            _, remaining = service.pending()
            unresolved = sorted(set(ids).intersection(remaining))
            if not unresolved:
                return Verification("SUCCESS", "查询确认本批气泡已全部清空", {"collected_ids": list(ids)})
            removed = sorted(set(ids).difference(remaining))
            if removed:
                return Verification("UNKNOWN", "本批仅部分气泡消失，暂停重复领取",
                                    {"collected_ids": removed, "pending_ids": unresolved})
            return Verification("PENDING", "本批气泡仍待领取", {"pending_ids": unresolved})

        outcome = rt.action("paybonus.collect", service.form({
            "bonusIds": ",".join(batch), "taskIds": "", "needRisk": "true",
        }), identity, verify, headers=service.headers(), form=True, cycle="reward-id")
        if outcome.state == "AUTH_EXPIRED":
            raise ModuleError("AUTH_EXPIRED", "笔笔返认证失效")
        if outcome.state not in ("SUCCESS", "ALREADY_DONE", "PLANNED", "SKIPPED"):
            break
    _subtask(rt, "paybonus", "领取后余额", service.balance)


# =============================================================================
# 12 · 视频中心：签到、宝箱与转盘
# =============================================================================

class VideoService:
    """视频中心适配：业务认证、签到、宝箱、转盘与响应内资产解析。"""

    def __init__(self, rt):
        self.rt, self.ac = rt, rt.account
        self.access_token, self.mgc_id, self.renewed = "", None, False
        self.assets_found = False

    def headers(self):
        return {"Content-Type": "application/json", "Accept": "application/json",
                "User-Agent": APP_UA, "platform": "10", "csecuuid": self.ac.uuid,
                "canary": "default", "token": self.ac.token}

    def body(self, extra=None):
        body = {"uuid": self.ac.uuid, "osType": 1, "cityId": 1, "clientVersion": "0.0.178"}
        if self.access_token:
            body.update(accessToken=self.access_token, mgcId=self.mgc_id)
        body.update(extra or {})
        return body

    def _capture_assets(self, response):
        data = response.get("data")
        assets = data.get("assetsInfo") if isinstance(data, dict) else None
        if not isinstance(assets, dict):
            return
        if "coinTotal" in assets or "coinNum" in assets:
            self.rt.asset("视频金币", _nonnegative(_field_alias(assets, ("coinTotal", "coinNum"), "金币"), "金币"), "金币")
            self.assets_found = True
        if "balanceNum" in assets:
            value = assets["balanceNum"]
            if (value is None or type(value) not in (str, int, float)
                    or (type(value) is float and not math.isfinite(value))
                    or (type(value) is str and not value.strip())):
                raise ContractError("视频现金余额类型不正确")
            self.rt.asset("视频现金余额", value, "接口原始单位")

    def capture_assets(self, response):
        """提取已有响应中的资产；资产解析异常独立记录。"""
        try:
            self._capture_assets(response)
        except ContractError as exc:
            self.rt.record("video", "CONTRACT_ERROR", "视频资产解析失败：" + str(exc))

    def login(self):
        """换取 accessToken 与业务 mgcId，校验成功后继续模块。"""
        response = require_result(self.rt.query("video.login", self.body({
            "nonceStr": str(int(time.time() * 1000)), "innerSource": "", "channelType": 1,
            "feType": 2, "bundleVersion": "0.0.9237", "requestSourceType": "direct_entrance",
            "serviceType": "gameVideo", "isRewardMrnBundle": True,
        }), headers=self.headers()))
        data = object_field(response, "data")
        token = data.get("accessToken")
        if not isinstance(token, str) or not token.strip():
            raise ContractError("视频登录未返回有效 accessToken")
        mgc_id = data.get("mgcId")
        if mgc_id is None or type(mgc_id) not in (str, int) or not str(mgc_id).strip():
            raise ContractError("视频登录未返回有效 mgcId")
        self.access_token, self.mgc_id = token, mgc_id
        self.capture_assets(response)

    def query(self, name, extra=None):
        """执行视频查询并解析资产；业务认证最多重新换取一次。"""
        result = self.rt.query("video." + name, self.body(extra), headers=self.headers())
        if result.state == "AUTH_EXPIRED" and not self.renewed:
            self.renewed = True
            self.login()
            result = self.rt.query("video." + name, self.body(extra), headers=self.headers())
        response = require_result(result)
        self.capture_assets(response)
        return response

    def action(self, name, body, identity, verify, cycle):
        outcome = self.rt.action("video." + name, self.body(body), identity, verify,
                                 headers=self.headers(), cycle=cycle)
        if outcome.state == "AUTH_EXPIRED":
            raise ModuleError("AUTH_EXPIRED", "视频中心认证失效")
        return outcome


def run_video(rt):
    """根据状态与次数预算执行视频任务，每次写操作通过查询核验。"""
    service = VideoService(rt)
    service.login()
    sign_body = {"signEntranceType": 2, "version_name": "12.70.402"}

    def sign():
        response = service.query("sign_query", sign_body)
        data = object_field(response, "data")
        field = rt.config.sign_status_field
        if field not in data:
            raise ContractError("签到查询缺少配置字段 " + field)
        status = strict_int(data[field], field)
        if status in rt.config.sign_done_values:
            rt.record("video", "ALREADY_DONE", "查询确认今日已签到")
            return
        if status not in rt.config.sign_ready_values:
            rt.record("video", "UNSUPPORTED", "未识别签到状态，未领奖", sign_status=status)
            return

        def verify():
            latest = object_field(service.query("sign_query", sign_body), "data")
            current = strict_int(latest.get(field), field)
            if current in rt.config.sign_done_values:
                return Verification("SUCCESS", "查询确认今日签到状态已完成", {field: current})
            if current in rt.config.sign_ready_values:
                return Verification("PENDING", "查询仍显示可签到", {field: current})
            return Verification("UNKNOWN", "签到返回未知状态", {field: current})

        service.action("sign_reward", sign_body, "daily-sign", verify, rt.business_day(response))

    _subtask(rt, "video", "七日签到", sign)

    def treasure_snapshot():
        response = service.query("treasure_query", {"bundleVersion": "0.0.9237"})
        data = object_field(response, "data")
        tasks = list_field(data, "taskInfoList")
        matches = [task for task in tasks if isinstance(task, dict) and strict_int(task.get("taskType"), "taskType") == 1]
        if not matches:
            return response, None
        if len(matches) > 1:
            raise ContractError("出现多个宝箱任务，原接口不提供任务 ID，暂停执行")
        task = matches[0]
        ext = object_field(task, "ext")
        current = _nonnegative(ext.get("currentProgress"), "currentProgress")
        total = _nonnegative(ext.get("totalProgress"), "totalProgress")
        if "nextFinishTimeStamp" not in ext:
            raise ContractError("宝箱缺少 nextFinishTimeStamp，无法确认冷却")
        end = 0 if ext["nextFinishTimeStamp"] is None else _nonnegative(ext["nextFinishTimeStamp"], "nextFinishTimeStamp")
        now = _nonnegative(data.get("systemTimeStamp"), "systemTimeStamp") if end else 0
        status = strict_int(task.get("taskStatus"), "taskStatus")
        return response, {"current": current, "total": total, "end": end, "now": now, "status": status}

    def treasure():
        response, before = treasure_snapshot()
        if before is None:
            rt.record("video", "EMPTY", "查询成功，没有宝箱任务")
            return
        if before["current"] >= before["total"]:
            rt.record("video", "QUOTA_EXHAUSTED", "宝箱次数已用完")
            return
        if before["end"] > before["now"]:
            rt.record("video", "COOLDOWN", "宝箱冷却中", next_eligible_at=before["end"])
            return
        if before["status"] != 10:
            rt.record("video", "UNSUPPORTED", "宝箱状态不可执行", task_status=before["status"])
            return

        def verify():
            _, after = treasure_snapshot()
            if after is None:
                return Verification("UNKNOWN", "宝箱任务消失")
            if after["current"] > before["current"]:
                return Verification("SUCCESS", "宝箱领取进度已增加", after)
            return Verification("PENDING", "宝箱领取进度未增加", after)

        identity = "treasure:%s:%s" % (before["current"], before["end"])
        service.action("treasure_reward", {"bundleVersion": "0.0.9237", "taskType": 1},
                       identity, verify, rt.business_day(response))

    _subtask(rt, "video", "宝箱", treasure)

    def panel():
        response = service.query("turntable_query", {"action": 0, "clientVersion": "0.0.178"})
        data = object_field(response, "data")
        times = _nonnegative(_field_alias(data, ("remainTimes", "leftTimes"), "转盘次数"), "转盘次数")
        return response, times

    def turntable():
        response, remaining = panel()
        cycle = rt.business_day(response)
        if remaining == 0:
            rt.record("video", "QUOTA_EXHAUSTED", "转盘无剩余次数")
        for _ in range(min(remaining, rt.config.max_draws)):
            rt.check_deadline()
            if remaining <= 0:
                break
            before = remaining

            def verify(baseline=before):
                _, after = panel()
                if after == baseline - 1:
                    return Verification("SUCCESS", "查询确认转盘次数减少一次", {"before": baseline, "after": after})
                if after == baseline:
                    return Verification("PENDING", "转盘次数未减少", {"remaining": after})
                return Verification("UNKNOWN", "转盘次数变化与本次操作不一致", {"before": baseline, "after": after})

            identity = rt.ledger.repeat_identity(rt.account.key, "video.turntable_draw", cycle,
                                                  "turntable:remaining:" + str(before))
            outcome = service.action("turntable_draw", {"action": 1, "clientVersion": "0.0.178"},
                                     identity, verify, cycle)
            if outcome.state != "SUCCESS":
                break
            _, remaining = panel()

    _subtask(rt, "video", "大转盘", turntable)
    rt.record("video", "UNSUPPORTED", "翻卡缺少已确认的接口与规则，未实现")
    if not service.assets_found:
        rt.record("video", "UNSUPPORTED", "现有查询未返回金币资产；watchRecordV2 语义未知，未调用")


# =============================================================================
# 13 · 鸡蛋活动：喂食、收蛋与快照
# =============================================================================

class EggsService:
    """鸡蛋活动适配：状态快照、喂食与收蛋请求构造。"""

    def __init__(self, rt):
        self.rt, self.ac = rt, rt.account

    def headers(self):
        return {"Content-Type": "application/json", "User-Agent": APP_UA,
                "token": self.ac.token, "csecuuid": self.ac.uuid,
                "userid": self.ac.uid, "csecuserid": self.ac.uid}

    def params(self):
        return {"yodaReady": "h5", "csecplatform": "4", "csecversion": "4.3.0"}

    def body(self, extra=None):
        body = dict(extra or {})
        body["mtToken"] = self.ac.token
        return body

    def snapshot(self):
        """校验鸡蛋、饲料字段并保存快照，返回当前活动状态。"""
        response = require_result(self.rt.query("eggs.query", self.body(),
                                  headers=self.headers(), params=self.params()))
        data = object_field(response, "data")
        eggs = _nonnegative(data.get("eggNum"), "eggNum")
        food = _nonnegative(data.get("foodNum"), "foodNum")
        self.rt.asset("鸡蛋", eggs, "个")
        self.rt.asset("饲料", food, "接口原始单位")
        return response, data, eggs, food

    def action(self, name, extra, identity, verify, cycle):
        outcome = self.rt.action("eggs." + name, self.body(extra), identity, verify,
                                 headers=self.headers(), params=self.params(), cycle=cycle)
        if outcome.state == "AUTH_EXPIRED":
            raise ModuleError("AUTH_EXPIRED", "鸡蛋活动认证失效")
        return outcome


def run_eggs(rt):
    """按饲料和可收状态执行有限动作，未确认的三餐打卡保持禁用。"""
    service = EggsService(rt)
    first, initial, eggs, food = service.snapshot()
    cycle = rt.business_day(first)

    def feed():
        for _ in range(rt.config.max_feeds):
            rt.check_deadline()
            _, data, before_eggs, before_food = service.snapshot()
            if before_food < 10:
                rt.record("eggs", "SKIPPED", "饲料不足原脚本阈值 10，未喂食", food=before_food)
                break
            if "canFeed" in data and not _flag(data["canFeed"], "canFeed"):
                rt.record("eggs", "SKIPPED", "服务端显示当前不可喂食")
                break

            def verify(baseline=before_food):
                _, latest, after_eggs, after_food = service.snapshot()
                if after_food < baseline:
                    return Verification("SUCCESS", "查询确认饲料已消耗", {"before_food": baseline, "after_food": after_food})
                return Verification("PENDING", "饲料未减少，无法确认喂食", {"after_food": after_food})

            identity = rt.ledger.repeat_identity(rt.account.key, "eggs.feed", cycle,
                                                  "feed:%s:%s" % (before_eggs, before_food))
            outcome = service.action("feed", {"mode": 1}, identity, verify, cycle)
            if outcome.state != "SUCCESS":
                break

    _subtask(rt, "eggs", "喂食", feed)

    def collect():
        response, data, before_eggs, before_food = service.snapshot()
        can_collect = _flag(_field_alias(data, ("canCollectEgg", "collectable"), "收蛋状态"), "收蛋状态")
        if not can_collect:
            rt.record("eggs", "EMPTY", "查询确认当前没有可收鸡蛋")
            return

        def verify():
            _, latest, after_eggs, after_food = service.snapshot()
            can = _flag(_field_alias(latest, ("canCollectEgg", "collectable"), "收蛋状态"), "收蛋状态")
            if after_eggs > before_eggs and not can:
                return Verification("SUCCESS", "查询确认鸡蛋增加且待收状态清空", {"before_eggs": before_eggs, "after_eggs": after_eggs})
            return Verification("PENDING", "未确认收蛋完成", {"before_eggs": before_eggs, "after_eggs": after_eggs, "can_collect": can})

        service.action("collect", {}, "collect:eggs:" + str(before_eggs), verify, rt.business_day(response))

    _subtask(rt, "eggs", "收蛋", collect)
    rt.record("eggs", "UNSUPPORTED", "三餐打卡缺少可确认时段和结果的查询接口，未自动请求")
    _subtask(rt, "eggs", "最终资产", service.snapshot)


# =============================================================================
# 14 · 历史未知动作恢复与核验
# =============================================================================

def reconcile_module(rt, name):
    """
    按历史账本中的原身份与基线核验动作，绝不发送新的写请求。
    
    只有能够确认的同业务周期状态才更新为成功。旧周期、任务消失或
    部分批次结果保留 UNKNOWN，并继续阻止同端点的新写操作。
    """
    rows = [row for row in rt.ledger.pending(rt.account.key)
            if row["endpoint"].split(".", 1)[0] == name]
    if not rows or rt.config.mode == "plan":
        return
    services = {"coin": CoinService, "paybonus": PaybonusService,
                "video": VideoService, "eggs": EggsService}
    if name not in services:
        return
    service = services[name](rt)

    def unresolved(row, message, evidence=None):
        rt.ledger.finish(row["key"], "UNKNOWN", message, evidence or {})
        rt.record(name, "UNKNOWN", message, endpoint=row["endpoint"], key=row["key"],
                  evidence=evidence or {})

    try:
        rt.check_deadline()
        if name in ("coin", "video"):
            service.login()
    except (ModuleError, ContractError) as exc:
        for row in rows:
            unresolved(row, "历史动作认证或查询失败，保留未知状态")
        return

    def same_cycle(row, response):
        return str(row["cycle"]) == rt.business_day(response)

    def inspect(row):
        endpoint, identity = row["endpoint"], row["identity"]
        if endpoint in ("video.turntable_draw", "eggs.feed"):
            # 旧版基线身份与新增重复序号共用原核验规则，账本 key 保持不变。
            identity = re.sub(r":repeat:[1-9][0-9]*$", "", identity)
        if name == "coin":
            if endpoint in ("coin.complete", "coin.reward") and identity.startswith("task:"):
                response, tasks = service.tasks()
                if not same_cycle(row, response):
                    return Verification("UNKNOWN", "历史浏览任务业务日已变化，不能确认旧动作")
                task_id = identity[5:]
                task = tasks.get(task_id)
                if task is None:
                    return Verification("UNKNOWN", "历史浏览任务已消失，不能证明已领奖")
                status = strict_int(task.get("taskStatus"), "taskStatus")
                return Verification("SUCCESS" if status == 4 else "UNKNOWN",
                                    "历史浏览任务查询确认已完成" if status == 4 else "历史浏览任务尚未确认完成",
                                    {"task_id": task_id, "taskStatus": status})
            if endpoint == "coin.tomorrow_receive" and identity == "tomorrow":
                response = service.query("tomorrow_info")
                if not same_cycle(row, response):
                    return Verification("UNKNOWN", "历史明日奖励业务日已变化，不能确认旧动作")
                info = object_field(object_field(response, "data"), "tomorrowRewardInfo")
                rewards = list_field(info, "todayRewards")
                return Verification("SUCCESS" if not rewards else "UNKNOWN",
                                    "历史明日奖励查询确认待领奖励清空" if not rewards else "历史明日奖励仍待核验",
                                    {"pending_count": len(rewards)})

        elif name == "paybonus" and endpoint == "paybonus.collect" and identity.startswith("bonus:"):
            if row["cycle"] != "reward-id":
                return Verification("UNKNOWN", "历史气泡记录缺少稳定奖励周期")
            ids = [_identifier(value, "历史 bonusId") for value in identity[6:].split(",")]
            _, remaining = service.pending()
            pending = sorted(set(ids).intersection(remaining))
            removed = sorted(set(ids).difference(remaining))
            return Verification("SUCCESS" if not pending else "UNKNOWN",
                                "历史气泡查询确认整批奖励已清空" if not pending else "历史气泡仍有未确认奖励，未重复写入",
                                {"collected_ids": removed, "pending_ids": pending})

        elif name == "video":
            if endpoint == "video.sign_reward" and identity == "daily-sign":
                response = service.query("sign_query", {"signEntranceType": 2, "version_name": "12.70.402"})
                if not same_cycle(row, response):
                    return Verification("UNKNOWN", "历史签到业务日已变化，不能确认旧动作")
                data = object_field(response, "data")
                field = rt.config.sign_status_field
                status = strict_int(data.get(field), field)
                done = status in rt.config.sign_done_values
                return Verification("SUCCESS" if done else "UNKNOWN",
                                    "历史签到查询确认已完成" if done else "历史签到未确认完成", {field: status})
            if endpoint == "video.treasure_reward" and identity.startswith("treasure:"):
                parts = identity.split(":")
                if len(parts) != 3:
                    raise ContractError("历史宝箱 identity 格式不正确")
                before = _nonnegative(parts[1], "历史宝箱进度")
                _nonnegative(parts[2], "历史宝箱冷却时间")
                response = service.query("treasure_query", {"bundleVersion": "0.0.9237"})
                if not same_cycle(row, response):
                    return Verification("UNKNOWN", "历史宝箱业务日已变化，不能确认旧动作")
                tasks = list_field(object_field(response, "data"), "taskInfoList")
                matches = [task for task in tasks if isinstance(task, dict)
                           and strict_int(task.get("taskType"), "taskType") == 1]
                if len(matches) != 1:
                    return Verification("UNKNOWN", "无法唯一确定历史宝箱任务")
                current = _nonnegative(object_field(matches[0], "ext").get("currentProgress"), "currentProgress")
                done = current > before
                return Verification("SUCCESS" if done else "UNKNOWN",
                                    "历史宝箱查询确认领取进度增加" if done else "历史宝箱进度未确认增加",
                                    {"before": before, "after": current})
            if endpoint == "video.turntable_draw" and identity.startswith("turntable:remaining:"):
                before = _nonnegative(identity[len("turntable:remaining:"):], "历史转盘次数")
                response = service.query("turntable_query", {"action": 0, "clientVersion": "0.0.178"})
                if not same_cycle(row, response):
                    return Verification("UNKNOWN", "历史转盘业务日已变化，不能确认旧动作")
                data = object_field(response, "data")
                after = _nonnegative(_field_alias(data, ("remainTimes", "leftTimes"), "转盘次数"), "转盘次数")
                done = before > 0 and after == before - 1
                return Verification("SUCCESS" if done else "UNKNOWN",
                                    "历史转盘查询确认次数减少一次" if done else "历史转盘次数变化不能确认旧动作",
                                    {"before": before, "after": after})

        elif name == "eggs":
            if endpoint == "eggs.feed" and identity.startswith("feed:"):
                parts = identity.split(":")
                if len(parts) != 3:
                    raise ContractError("历史喂食 identity 格式不正确")
                before_eggs = _nonnegative(parts[1], "历史鸡蛋数")
                before_food = _nonnegative(parts[2], "历史饲料数")
                response, data, eggs, food = service.snapshot()
                if not same_cycle(row, response):
                    return Verification("UNKNOWN", "历史喂食业务日已变化，不能确认旧动作")
                done = food < before_food
                return Verification("SUCCESS" if done else "UNKNOWN",
                                    "历史喂食查询确认饲料消耗" if done else "历史喂食未确认饲料消耗",
                                    {"before_eggs": before_eggs, "after_eggs": eggs, "before_food": before_food, "after_food": food})
            if endpoint == "eggs.collect" and identity.startswith("collect:eggs:"):
                before = _nonnegative(identity[len("collect:eggs:"):], "历史鸡蛋数")
                response, data, eggs, food = service.snapshot()
                if not same_cycle(row, response):
                    return Verification("UNKNOWN", "历史收蛋业务日已变化，不能确认旧动作")
                can = _flag(_field_alias(data, ("canCollectEgg", "collectable"), "收蛋状态"), "收蛋状态")
                done = eggs > before and not can
                return Verification("SUCCESS" if done else "UNKNOWN",
                                    "历史收蛋查询确认鸡蛋增加且待收状态清空" if done else "历史收蛋尚未确认完成",
                                    {"before_eggs": before, "after_eggs": eggs, "can_collect": can})
        return Verification("UNKNOWN", "历史动作格式或端点未被识别，保留未知状态")

    for row in rows:
        try:
            rt.check_deadline()
            verification = inspect(row)
            if verification.state == "SUCCESS":
                rt.ledger.finish(row["key"], "SUCCESS", verification.message, rt.clean(verification.evidence))
                rt.record(name, "SUCCESS", verification.message, endpoint=row["endpoint"], key=row["key"],
                          evidence=verification.evidence, recovered=True)
            else:
                unresolved(row, verification.message, rt.clean(verification.evidence))
        except (ModuleError, ContractError) as exc:
            unresolved(row, "历史动作核验失败，未重复写入")


MODULES = {"coin": run_coin, "paybonus": run_paybonus, "video": run_video, "eggs": run_eggs}



# =============================================================================
# 15 · 命令行解析与环境配置
# =============================================================================

def _env_number(env, name, default, integer=False):
    """读取环境变量中的数值，格式错误统一转换为配置异常。"""
    value = env.get(name, str(default))
    try:
        return int(value) if integer else float(value)
    except (ValueError, TypeError):
        raise ConfigError("%s 数值格式错误" % name) from None


def _env_states(env, name, default):
    """读取逗号分隔的明确整数状态，不接受布尔值或模糊映射。"""
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return tuple(strict_int(value, name) for value in raw.split(","))
    except ContractError:
        raise ConfigError("%s 需要逗号分隔的整数状态值" % name) from None


def parse_config(argv=None, environ=None):
    """解析命令行及环境配置；命令行选项优先于同名环境变量。"""
    env = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(description="美团日常任务 v2：默认巡检，执行领取需明确指定 execute")
    parser.add_argument("--mode", choices=("plan", "inspect", "execute"), help="plan=离线缓存；inspect=巡检；execute=执行并核验")
    parser.add_argument("--modules", help="活动列表：coin,paybonus,video,eggs")
    parser.add_argument("--state-dir", type=Path, help="SQLite 账本与缓存目录")
    parser.add_argument("--budget", type=float, help="每账号运行预算，秒")
    parser.add_argument("--max-draws", type=int, help="每轮最多转盘次数")
    parser.add_argument("--max-feeds", type=int, help="每轮最多喂食次数")
    parser.add_argument("--batch-size", type=int, help="每批气泡数量")
    parser.add_argument("--json-report", type=Path, help="脱敏 JSON 报告输出路径")
    parser.add_argument("--log-level", choices=tuple(LOG_LEVELS), help="终端日志等级，默认 INFO；JSON 报告不受过滤影响")
    args = parser.parse_args(argv)
    module_names = args.modules if args.modules is not None else env.get("MT_MODULES", "coin,paybonus,video,eggs")
    modules = tuple(dict.fromkeys(m.strip() for m in module_names.split(",") if m.strip()))
    return Config(
        mode=resolve_mode(args.mode, env),
        state_dir=args.state_dir or env.get("MT_STATE_DIR") or Path(__file__).resolve().parent / ".meituan_state",
        connect_timeout=_env_number(env, "MT_CONNECT_TIMEOUT", 5),
        read_timeout=_env_number(env, "MT_READ_TIMEOUT", 15),
        query_retries=_env_number(env, "MT_QUERY_RETRIES", 2, True),
        verify_attempts=_env_number(env, "MT_VERIFY_ATTEMPTS", 2, True),
        run_budget=args.budget if args.budget is not None else _env_number(env, "MT_BUDGET", 180),
        max_actions=_env_number(env, "MT_MAX_ACTIONS", 30, True),
        max_draws=args.max_draws if args.max_draws is not None else _env_number(env, "MT_MAX_DRAWS", 3, True),
        max_feeds=args.max_feeds if args.max_feeds is not None else _env_number(env, "MT_MAX_FEEDS", 1, True),
        batch_size=args.batch_size if args.batch_size is not None else _env_number(env, "MT_BATCH_SIZE", 20, True),
        enabled_modules=modules,
        sign_status_field=env.get("MT_SIGN_STATUS_FIELD", "signStatus"),
        sign_ready_values=_env_states(env, "MT_SIGN_READY_VALUES", (1,)),
        sign_done_values=_env_states(env, "MT_SIGN_DONE_VALUES", (2,)),
        coin_ready_values=_env_states(env, "MT_COIN_READY_VALUES", (1, 2)),
        auth_codes=_env_states(env, "MT_AUTH_CODES", ()),
        json_report=args.json_report or (Path(env["MT_JSON_REPORT"]) if env.get("MT_JSON_REPORT") else None),
        log_level=args.log_level if args.log_level is not None else env.get("MT_LOG_LEVEL", "INFO"),
    )


# =============================================================================
# 16 · 报告输出与离线缓存计划
# =============================================================================

def validate_report_path(path, state_dir=None):
    """报告不能覆盖当前脚本、账本、SQLite 附属文件或账号锁目录。"""
    target = Path(path).expanduser().resolve()
    protected = {Path(__file__).resolve()}
    if state_dir is not None:
        directory = Path(state_dir).expanduser().resolve()
        protected.update(directory / name for name in ("ledger.sqlite3", "ledger.sqlite3-wal",
                                                       "ledger.sqlite3-shm", "ledger.sqlite3-journal"))
        lock_dir = directory / "locks"
        if target == lock_dir or lock_dir in target.parents:
            raise ConfigError("报告路径不能位于账号锁目录")
    for source in protected:
        if target == source or (target.exists() and source.exists() and target.samefile(source)):
            raise ConfigError("报告路径不能覆盖脚本、账本或其附属文件")
    if target.is_dir():
        raise ConfigError("报告路径必须是文件，不能是目录")
    return target


def read_cached_object(value, label):
    """将损坏的本地 JSON 转为可报告的存储错误，避免原始堆栈退出。"""
    try:
        payload = json.loads(value)
    except (ValueError, TypeError):
        raise ConfigError("本地缓存或账本记录损坏：%s；请先检查该条记录" % label) from None
    if not isinstance(payload, dict):
        raise ConfigError("本地缓存或账本记录不是对象：%s" % label)
    return payload


def write_report(path, report):
    """先写临时文件，再替换目标报告，输出前统一脱敏。"""
    path = validate_report_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".%s.tmp" % os.getpid())
    try:
        temporary.write_text(json.dumps(redact(report), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def cached_candidates(name, payload, config):
    """从旧缓存提取候选动作；执行前必须重新查询当前服务端状态。"""
    data = object_field(payload, "data")
    candidates = []

    def add(endpoint, reason, **details):
        candidates.append(dict(endpoint=endpoint, reason=reason, details=details,
                               requirement="仅为缓存候选，执行前必须实时重新查询"))

    if name == "coin.tasks":
        for task in list_field(data, "taskFrontConfigList"):
            if not isinstance(task, dict):
                raise ContractError("缓存任务不是对象")
            if strict_int(task.get("type"), "type") != 103:
                continue
            status = strict_int(task.get("taskStatus"), "taskStatus")
            if status == 3 or status in config.coin_ready_values:
                task_id = _identifier(task.get("taskId"), "taskId")
                add("coin.reward" if status == 3 else "coin.complete", "缓存浏览任务待处理", task_id=task_id)
    elif name == "coin.tomorrow_info":
        if list_field(object_field(data, "tomorrowRewardInfo"), "todayRewards"):
            add("coin.tomorrow_receive", "缓存有当天待领奖励")
    elif name == "paybonus.overview":
        ids = set()
        for item in list_field(data, "bonusList"):
            if not isinstance(item, dict):
                raise ContractError("缓存气泡不是对象")
            if "canCollect" in item and not _flag(item["canCollect"], "canCollect"):
                continue
            value = _field_alias(item, ("bonusIds", "bonusIdStr"), "气泡ID")
            if isinstance(value, str):
                value = value.split(",") if value else []
            if not isinstance(value, list):
                raise ContractError("缓存气泡ID类型错误")
            ids.update(_identifier(item, "bonusId") for item in value)
        if ids:
            add("paybonus.collect", "缓存有待领取气泡", bonus_ids=sorted(ids))
    elif name == "video.sign_query":
        status = strict_int(data.get(config.sign_status_field), config.sign_status_field)
        if status in config.sign_ready_values:
            add("video.sign_reward", "缓存签到状态可领取")
    elif name == "video.turntable_query":
        times = _nonnegative(_field_alias(data, ("remainTimes", "leftTimes"), "转盘次数"), "转盘次数")
        if times > 0 and config.max_draws:
            add("video.turntable_draw", "缓存有转盘次数", planned_limit=min(times, config.max_draws))
    elif name == "video.treasure_query":
        for task in list_field(data, "taskInfoList"):
            if not isinstance(task, dict) or strict_int(task.get("taskType"), "taskType") != 1:
                continue
            ext = object_field(task, "ext")
            if strict_int(task.get("taskStatus"), "taskStatus") == 10:
                current = _nonnegative(ext.get("currentProgress"), "currentProgress")
                total = _nonnegative(ext.get("totalProgress"), "totalProgress")
                if current < total:
                    add("video.treasure_reward", "缓存宝箱未达上限，冷却须实时核验")
    elif name == "eggs.query":
        food = _nonnegative(data.get("foodNum"), "foodNum")
        if food >= 10 and config.max_feeds and ("canFeed" not in data or _flag(data["canFeed"], "canFeed")):
            add("eggs.feed", "缓存饲料达到原脚本阈值", planned_limit=config.max_feeds)
        if "canCollectEgg" in data or "collectable" in data:
            if _flag(_field_alias(data, ("canCollectEgg", "collectable"), "收蛋状态"), "收蛋状态"):
                add("eggs.collect", "缓存显示有蛋可收")
    return candidates


def offline_plan(config):
    """通过只读数据库连接生成缓存计划，不创建请求会话或状态目录。"""
    path = config.state_dir / "ledger.sqlite3"
    plan = {"version": VERSION, "mode": "plan", "time": datetime.now(BUSINESS_TZ).isoformat(),
            "note": "以下为本地缓存，不代表当前服务端状态；不会执行网络请求", "accounts": []}
    if not path.is_file():
        log("尚无本地缓存，请先完成巡检；本轮未发送网络请求",
            module="plan", state="EMPTY", threshold=config.log_level)
        return plan
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        keys = [row[0] for row in db.execute("SELECT account FROM cache UNION SELECT account FROM actions")]
        for index, account in enumerate(keys, 1):
            label = "缓存账号%d" % index
            cached = [{"endpoint": row["name"], "cached_at": datetime.fromtimestamp(row["updated"], BUSINESS_TZ).isoformat(),
                       "payload": read_cached_object(row["payload"], row["name"])}
                      for row in db.execute("SELECT name,payload,updated FROM cache WHERE account=?", (account,))
                      if row["name"].startswith("asset:") or row["name"].split(".")[0] in config.enabled_modules]
            pending = [dict(row) for row in db.execute(
                "SELECT key,endpoint,state,cycle,message FROM actions WHERE account=? AND state IN ('SENDING','UNKNOWN')", (account,))]
            proposed, errors = [], []
            for snapshot in cached:
                if snapshot["endpoint"].startswith("asset:"):
                    continue
                try:
                    for action in cached_candidates(snapshot["endpoint"], snapshot["payload"], config):
                        action["cached_at"] = snapshot["cached_at"]
                        proposed.append(action)
                except ContractError as error:
                    errors.append({"endpoint": snapshot["endpoint"], "message": str(error)})
            plan["accounts"].append({"account_key": account, "cached_snapshots": cached,
                                     "candidate_actions": proposed, "cache_errors": errors, "pending_actions": pending})
            log("缓存候选=%d项 | 待核验=%d项 | 缓存异常=%d项；候选动作需要实时复查" %
                (len(proposed), len(pending), len(errors)), level="ERROR" if errors else "WARNING" if pending else "INFO",
                account=label, module="plan", threshold=config.log_level)
            for action in proposed:
                detail = format_event_details(dict(action["details"], endpoint=action["endpoint"]))
                log("%s | %s | 缓存时间=%s" % (action["reason"], detail, action["cached_at"]),
                    account=label, module=action["endpoint"].split(".")[0], state="PLANNED",
                    threshold=config.log_level)
            for error in errors:
                log("%s：%s" % (error["endpoint"], error["message"]), account=label, module="plan",
                    state="CONTRACT_ERROR", threshold=config.log_level)
    finally:
        db.close()
    return redact(plan)


# =============================================================================
# 17 · 主流程调度与退出状态
# =============================================================================

def mode_explanation(mode):
    """把内部运行模式翻译成简短、明确的用户提示。"""
    return {
        "plan": "只读取本地缓存，不联网，也不会领取",
        "inspect": "检查活动但不自动领取；登录时可能刷新会话",
        "execute": "会尝试执行领取，并在操作后检查结果",
    }[mode]


def main(argv=None, environ=None):
    """运行入口：加载配置、按账号加锁、恢复历史动作、调度模块并汇总。"""
    started = time.monotonic()
    try:
        config = parse_config(argv, environ)
        if config.mode == "plan":
            log_banner("美团日常任务助手 v%s" % VERSION,
                       ["运行模式：离线计划（" + mode_explanation(config.mode) + "）",
                        "检查范围：" + "、".join(MODULE_LABELS[name] for name in config.enabled_modules),
                        "运行时间：" + datetime.now(BUSINESS_TZ).strftime("%Y-%m-%d %H:%M:%S")],
                       threshold=config.log_level)
            plan = offline_plan(config)
            code = 1 if any(account["pending_actions"] or account["cache_errors"] for account in plan["accounts"]) else 0
            plan.update(exit_code=code, duration_seconds=round(max(0, time.monotonic() - started), 3),
                        actions_sent=0)
            if config.json_report:
                write_report(config.json_report, plan)
                log("脱敏报告已保存：%s" % config.json_report, module="report", threshold=config.log_level)
            log_section("离线计划结果", threshold=config.log_level)
            log("缓存账号：%d个；建议复查的候选动作：%d项；上次待核实：%d项；用时：%s" %
                (len(plan["accounts"]), sum(len(account["candidate_actions"]) for account in plan["accounts"]),
                 sum(len(account["pending_actions"]) for account in plan["accounts"]),
                 format_duration(time.monotonic() - started)),
                level="ERROR" if code else "INFO", module="summary", threshold=config.log_level)
            if code:
                log("候选动作来自旧缓存，不能代表当前状态；请运行巡检后再决定是否执行。",
                    level="ERROR", module="summary", threshold=config.log_level)
            return code
        accounts = load_accounts(environ)
        if requests is None:
            raise ConfigError("缺少 requests；请先执行 python -m pip install requests")
        if any(ac.proxy.startswith(("socks5://", "socks5h://")) for ac in accounts):
            try:
                import socks  # 发送网络请求前，先确认可选 SOCKS 依赖已安装。
            except ImportError:
                raise ConfigError("SOCKS 代理缺少依赖；请先执行 python -m pip install \"requests[socks]\"") from None
    except (ConfigError, sqlite3.Error, OSError) as error:
        log("配置或本地存储错误：" + str(error), level="ERROR", module="system")
        return 2
    secrets = set().union(*(account_secrets(account) for account in accounts))
    log_banner("美团日常任务助手 v%s" % VERSION,
               ["运行时间：" + datetime.now(BUSINESS_TZ).strftime("%Y-%m-%d %H:%M:%S"),
                "运行模式：%s（%s）" % (MODE_LABELS[config.mode], mode_explanation(config.mode)),
                "账号数量：%d个" % len(accounts),
                "检查范围：" + "、".join(MODULE_LABELS[name] for name in config.enabled_modules),
                "单个账号运行上限：" + format_duration(config.run_budget)],
               threshold=config.log_level, secrets=secrets)
    reports, locked = [], False
    ledger = None
    try:
        ledger = Ledger(config.state_dir / "ledger.sqlite3")
        for account_index, account in enumerate(accounts, 1):
            runtime = None
            try:
                ledger.acquire(account.key)
                runtime = Runtime(account, config, ledger, shared_secrets=secrets)
                log_section("账号 %d/%d：%s" % (account_index, len(accounts), account.name),
                            threshold=config.log_level, secrets=runtime.secrets())
                log("开始处理这个账号", account=account.name, module="account",
                    secrets=runtime.secrets(), threshold=config.log_level)
                for index, name in enumerate(config.enabled_modules):
                    module_started = time.monotonic()
                    log_section("活动：" + MODULE_LABELS[name], threshold=config.log_level,
                                secrets=runtime.secrets())
                    log("正在检查活动和上次未确认的操作", account=account.name, module=name,
                        secrets=runtime.secrets(), threshold=config.log_level)
                    try:
                        runtime.check_deadline()
                        reconcile_module(runtime, name)
                        MODULES[name](runtime)
                    except ModuleError as error:
                        runtime.record(name, error.state, error.message, **error.details)
                    except ContractError as error:
                        runtime.record(name, "CONTRACT_ERROR", str(error))
                    except Exception as error:
                        runtime.record(name, "FAILED", "%s：%s" % (type(error).__name__, str(error)))
                    log("本模块处理结束 | 耗时=%s" % format_duration(time.monotonic() - module_started),
                        level="DEBUG", account=account.name, module=name,
                        secrets=runtime.secrets(), threshold=config.log_level)
                    if getattr(runtime.client, "account_expired", False):
                        runtime.record("account", "AUTH_EXPIRED", "平台登录凭据失效，停止本账号其余模块",
                                       skipped_modules=list(config.enabled_modules[index + 1:]))
                        break
                    if time.monotonic() - runtime.started >= config.run_budget:
                        remaining = config.enabled_modules[index + 1:]
                        if remaining:
                            runtime.record("account", "FAILED", "时间预算已耗尽，后续模块未运行",
                                           skipped_modules=list(remaining))
                        break
                reports.append(runtime.summary())
            except LockBusy as error:
                locked = True
                log(str(error), account=account.name, module="account", state="LOCKED",
                    secrets=secrets, threshold=config.log_level)
                reports.append({"account": redact(account.name, secrets), "account_key": account.key,
                                "counts": {"LOCKED": 1}, "message": redact(str(error), secrets),
                                "duration_seconds": 0, "actions_sent": 0})
            finally:
                if runtime is not None:
                    runtime.client.close()
                ledger.release(account.key)
        counts = Counter()
        for report in reports:
            # 后续认证可能新增业务凭据，保存前再清理文本，保留机器状态和计数。
            for key in ("account", "message", "assets", "confirmed_rewards"):
                if key in report:
                    report[key] = redact(report[key], secrets)
            for event in report.get("events", []):
                event["message"] = redact(event["message"], secrets)
                event["details"] = redact(event["details"], secrets)
            for row in report.get("pending_actions", []):
                for key in ("identity", "before", "message", "evidence"):
                    row[key] = redact(row[key], secrets)
            counts.update(report.get("counts", {}))
        code = 1 if any(counts[state] for state in ERROR_STATES + ("UNKNOWN",)) else 3 if locked else 0
        summary = {"version": VERSION, "mode": config.mode, "time": datetime.now(BUSINESS_TZ).isoformat(),
                   "counts": dict(counts), "accounts": reports, "exit_code": code,
                   "duration_seconds": round(max(0, time.monotonic() - started), 3),
                   "actions_sent": sum(report["actions_sent"] for report in reports)}
        if config.json_report:
            write_report(config.json_report, summary)
            log("脱敏报告已保存：%s" % config.json_report, module="report",
                secrets=secrets, threshold=config.log_level)
        # 非零退出原因即使在 ERROR 等级下也可见，并明确告诉用户下一步。
        pending_total = sum(len(report.get("pending_actions", [])) for report in reports)
        log_section("本次运行结果", threshold=config.log_level, secrets=secrets)
        if code == 0:
            result_text = "运行已结束；没有发现失败或尚未确认的操作。"
        elif code == 3:
            result_text = "账号正在被另一个脚本实例使用；请等待它结束后再运行。"
        elif pending_total or counts["UNKNOWN"]:
            result_text = "运行已结束，但有操作结果待核实；请勿手动重复领取，下次运行会先检查。"
        else:
            result_text = "运行未全部成功；请查看上方标记为“失败”或“登录失效”的提示。"
        log(result_text, level="ERROR" if code else counts_level(counts), module="summary",
            secrets=secrets, threshold=config.log_level)
        log("账号处理：%d/%d个；结果：%s；操作请求：%d次；待核实：%d项；用时：%s" %
            (len(reports) - counts["LOCKED"], len(accounts), format_counts(counts),
             summary["actions_sent"], pending_total, format_duration(summary["duration_seconds"])),
            level="ERROR" if code else counts_level(counts), module="summary",
            secrets=secrets, threshold=config.log_level)
        log("退出代码：%d（0=正常结束，1=有失败或待核实，2=配置/本地错误，3=账号正在运行）" % code,
            level="ERROR" if code else "INFO", module="summary",
            secrets=secrets, threshold=config.log_level)
        return code
    except (sqlite3.Error, OSError, ConfigError) as error:
        log("运行或本地存储错误：" + str(error), level="ERROR", module="system",
            secrets=secrets, threshold=config.log_level)
        return 2
    finally:
        if ledger is not None:
            ledger.close()


# =============================================================================
# 18 · 命令行启动与手动中断
# =============================================================================

if __name__ == "__main__":
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.exit(main())
    except KeyboardInterrupt:
        log("手动中断；未确认的写操作将在下次运行核验", level="WARNING", module="system")
        sys.exit(130)
