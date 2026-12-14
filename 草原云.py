#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""草原云 · 多账号任务助手

功能概览
    1. 签到：查询当日状态，提交签到并复核结果。
    2. 阅读：获取任务、记录足迹、等待阅读时间并上报，逐项查询完成状态。
    3. 验证：接入既有验证模块，或使用按账号与用途配置的人工有效凭证。
    4. 抽奖：查询可用次数，逐次提交并核对扣次情况。
    5. 金币与兑现：查询余额、预览可兑档位，可选提交兑现申请。
    6. 报告：汇总各步骤状态，并按配置发送 PushPlus 通知。

执行顺序
    配置检查 → 账号独立上下文 → 代理选择 → App 登录 → 活动身份初始化
    → 签到 → 阅读任务 → 抽奖 → 金币查询 → 可选兑现 → 汇总推送

账号配置
    默认读取 accounts.json，兼容 {"accounts": [...]} 与纯数组两种结构，
    字段用 mobile / password，可附带 remark 等备注字段（登录时忽略）。
    账号文件缺失时回退解析 caoyuanyun_read.js 的 DEFAULT_CYY_ACCOUNT。
    CYY=手机号#密码 可显式覆盖，使用 & 或换行分隔，优先于上述文件来源。
    显式 CYY_* 配置优先于 CAOYUANYUN_* 兼容配置。

常用配置
    CYY_READ_SECONDS       阅读等待秒数，默认 60；支持 60,70 区间。
    CYY_MAX_TASKS          本次最多处理的未完成任务数，0 表示不设数量限制。
    CYY_NO_SIGNIN          1 跳过签到，默认 0。
    CYY_NO_TASKS           1 跳过阅读，默认 0。
    CYY_NO_LOTTERY         1 跳过抽奖，默认 0。
    CYY_WORKERS            账号并发数，默认 1；同一账号内部顺序执行。
    CYY_WITHDRAW           1 允许提交兑现申请；默认 0，仅预览。
    CYY_STATE_DIR          断点记录和运行锁目录，默认位于脚本旁。
    PUSH_PLUS_TOKEN        可选，配置后发送执行报告。

结果状态
    SUCCESS  已确认完成       PARTIAL  部分完成       FAILED  已确认失败
    SKIPPED  跳过或无需执行   BLOCKED  缺少必要条件   UNKNOWN  结果待确认

运行边界
    HTTP 获取页面与等待不会执行页面 JavaScript；任务完成以服务端状态为准。
    写请求超时可能已被服务器处理，先复核状态，避免直接重复提交。
    金币查询失败显示未知；兑现申请受理不代表实际到账。
    每次启动执行一轮；每日运行由青龙或系统任务计划调度。

依赖与维护
    必需：requests、pycryptodome；既有验证模块另需 Pillow、numpy。
    活动 ID、接口响应和验证凭证有效性依赖平台规则，请按平台信息维护。
    完整配置、离线测试和恢复说明见《使用与优化说明.md》。
"""

import base64
import builtins
import hashlib
import json
import math
import os
import random
import re
import secrets
import sqlite3
import sys
import threading
import time
import uuid
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
try:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import pad, unpad
    HAS_CRYPTO = True
except ImportError:
    HAS_CRYPTO = False
try:
    from PIL import Image
    import numpy as np
    HAS_PIL = True
except ImportError:
    HAS_PIL = False
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, 'reconfigure'):
        try:
            stream.reconfigure(encoding='utf-8')
        except (ValueError, OSError):
            pass


# ============================================================================
# 01 · 配置兼容与参数解析
# ============================================================================

def _compat_env():
    """兼容网页版环境变量，并保留显式 CYY_* 配置的优先级。

    将正向的签到、阅读开关转换为脚本使用的跳过标记。
    """
    mapping = {
        'CYY': 'CAOYUANYUN_ACCOUNTS',
        'CYY_READ_SECONDS': 'CAOYUANYUN_READ_SECONDS',
        'CYY_MAX_TASKS': 'CAOYUANYUN_MAX_TASKS',
        'CYY_PROXY': 'CAOYUANYUN_PROXY',
    }
    for dst, src in mapping.items():
        if dst not in os.environ and src in os.environ:
            os.environ[dst] = os.environ[src]
    for dst, src in [('CYY_NO_SIGNIN', 'CAOYUANYUN_SIGNIN'),
                     ('CYY_NO_TASKS', 'CAOYUANYUN_DO_TASKS')]:
        if dst not in os.environ and src in os.environ:
            value = os.environ[src].strip().lower()
            os.environ[dst] = '0' if value in ('1', 'true', 'yes', 'on') else '1'
    if 'CYY_NO_TASKS' not in os.environ and 'CYY_DO_TASKS' in os.environ:
        os.environ['CYY_NO_TASKS'] = '0' if os.environ['CYY_DO_TASKS'].strip().lower() in (
            '1', 'true', 'yes', 'on') else '1'


CONFIG_ERRORS = []                                                              # 收集配置错误，启动检查统一报告。


def _env_int(name, default, minimum=0, maximum=None):
    """读取并校验整数配置；无效时记录配置错误并返回默认值。"""
    try:
        value = int(os.getenv(name, str(default)))
        if value < minimum or (maximum is not None and value > maximum):
            raise ValueError()
        return value
    except (TypeError, ValueError):
        CONFIG_ERRORS.append(f'{name} 必须是有效范围内的整数')
        return default


def _env_float(name, default, minimum=0, maximum=None):
    """读取有限数值配置，并检查上下限；无效配置留待启动时统一报告。"""
    try:
        value = float(os.getenv(name, str(default)))
        if not math.isfinite(value) or value < minimum or (maximum is not None and value > maximum):
            raise ValueError()
        return value
    except (TypeError, ValueError):
        CONFIG_ERRORS.append(f'{name} 必须是有效范围内的数字')
        return default


def _env_bool(name, default=False):
    """读取布尔配置，支持 0/1、false/true、no/yes 和 off/on。"""
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in ('1', 'true', 'yes', 'on'):
        return True
    if value in ('0', 'false', 'no', 'off'):
        return False
    CONFIG_ERRORS.append(f'{name} 必须为 0/1 或 false/true')
    return default


def parse_cyy(value):
    """按 & 或换行拆分账号配置，去除空白项。"""
    return [part.strip() for part in re.split(r'[&\r\n]+', value or '') if part.strip()]


def _normalize_account(entry):
    """把单条账号记录规范化为 手机号#密码，兼容备注字段与字符串写法。

    账号文件中的备注、昵称、设备指纹等字段不参与登录，这里一律丢弃；
    字符串写法按第一个 # 拆分，额外分段（备注）同样丢弃。
    """
    if isinstance(entry, str):
        parts = [part.strip() for part in entry.split('#')]
        mobile = parts[0] if parts else ''
        password = parts[1] if len(parts) > 1 else ''
        return f'{mobile}#{password}' if mobile and password else ''
    if not isinstance(entry, dict):
        return ''
    mobile = str(entry.get('mobile') or entry.get('phone') or entry.get('account')
                 or entry.get('username') or entry.get('手机号') or '').strip()
    password = str(entry.get('password') or entry.get('pwd') or entry.get('密码') or '').strip()
    return f'{mobile}#{password}' if mobile and password else ''


def _accounts_from_json(path):
    """从 accounts.json 读取账号，兼容 {"accounts": [...]} 与纯数组两种结构。"""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):
        data = data.get('accounts') or data.get('list') or []
    if not isinstance(data, list):
        return []
    accounts = []
    for entry in data:
        account = _normalize_account(entry)
        if account:
            accounts.append(account)
    return accounts


def _accounts_from_js(path):
    """从 caoyuanyun_read.js 的 DEFAULT_CYY_ACCOUNT 定义中解析账号表。"""
    try:
        text = Path(path).read_text(encoding='utf-8')
    except OSError:
        return []
    match = re.search(r'DEFAULT_CYY_ACCOUNT\s*=\s*(.*?);', text, re.S)
    if not match:
        return []
    raw = ''.join(re.findall(r"'([^']*)'", match.group(1)))
    accounts = []
    for part in parse_cyy(raw):
        account = _normalize_account(part)
        if account:
            accounts.append(account)
    return accounts


def _accounts_file_candidates():
    """列出 accounts.json 候选路径：显式配置、脚本同目录、账号脚本同目录。"""
    candidates = []
    if CYY_ACCOUNTS_FILE:
        candidates.append(Path(CYY_ACCOUNTS_FILE).expanduser())
    candidates.append(Path(__file__).resolve().parent / 'accounts.json')
    candidates.append(Path(CYY_ACCOUNTS_JS).expanduser().parent / 'accounts.json')
    return candidates


def load_accounts():
    """按优先级读取账号，返回账号列表与来源说明。

    优先级：显式 CYY 环境变量 → accounts.json → caoyuanyun_read.js 默认账号表。
    CYY 沿用 & 或换行分隔；文件来源统一规范化为 手机号#密码。
    """
    explicit = [_normalize_account(part) for part in parse_cyy(os.getenv('CYY', ''))]
    explicit = [account for account in explicit if account]
    if explicit:
        return explicit, 'CYY 环境变量'
    for path in _accounts_file_candidates():
        accounts = _accounts_from_json(path)
        if accounts:
            return accounts, f'账号文件 {path}'
    accounts = _accounts_from_js(CYY_ACCOUNTS_JS)
    if accounts:
        return accounts, f'默认账号表 {CYY_ACCOUNTS_JS}'
    return [], '未找到账号来源'


def _parse_read_seconds(raw):
    """解析固定阅读时长或两个端点的区间，返回升序的秒数范围。"""
    try:
        parts = [int(x.strip()) for x in (raw or '60').split(',')]
        if len(parts) not in (1, 2) or min(parts) < 1 or max(parts) > 86400:
            raise ValueError()
        return min(parts), max(parts)
    except (TypeError, ValueError):
        CONFIG_ERRORS.append('CYY_READ_SECONDS 必须是正整数或两个正整数的区间')
        return 60, 60


_compat_env()

# ============================================================================
# 02 · 账号、业务开关与运行配置
# ============================================================================

CYY_ACCOUNTS_FILE = os.getenv('CYY_ACCOUNTS_FILE', '').strip()                   # 可选：accounts.json 完整路径；留空则自动查找候选位置。
CYY_ACCOUNTS_JS = os.getenv('CYY_ACCOUNTS_JS', 'D:/nvm/test/caoyuanyun_read.js')  # 账号回退来源：caoyuanyun_read.js 的默认账号表。
CYY, CYY_ACCOUNTS_SOURCE = load_accounts()                                      # 账号列表：手机号#密码，来源见 CYY_ACCOUNTS_SOURCE。
APP_NAME = '草原云（内蒙古日报）'                                               # 应用显示名称。
CYY_READ_SECONDS = _parse_read_seconds(os.getenv('CYY_READ_SECONDS', '60'))     # 阅读等待区间，单位为秒。
CYY_MIN_READ_SECONDS = _env_int('CYY_MIN_READ_SECONDS', 60, 1, 86400)           # 阅读等待下限，默认 60 秒。
CYY_ALLOW_FAST_READ = _env_bool('CYY_ALLOW_FAST_READ')                          # 是否取消配置的阅读下限；服务端规则仍需满足。
CYY_MAX_TASKS = _env_int('CYY_MAX_TASKS', 0)                                    # 本次最多处理的未完成任务数；0 不设数量限制。
CYY_NO_SIGNIN = _env_bool('CYY_NO_SIGNIN')                                      # 为 true 时跳过签到。
CYY_NO_TASKS = _env_bool('CYY_NO_TASKS')                                        # 为 true 时跳过阅读任务。
CYY_DO_TASKS = not CYY_NO_TASKS                                                 # 阅读正向开关，与 CYY_NO_TASKS 保持相反含义。
CYY_NO_LOTTERY = _env_bool('CYY_NO_LOTTERY')                                    # 为 true 时跳过抽奖。
CYY_WITHDRAW = _env_bool('CYY_WITHDRAW')                                        # 是否允许提交兑现申请；默认仅预览。
CYY_WITHDRAW_RATE = _env_int('CYY_WITHDRAW_RATE', 100, 1)                       # 每元对应的金币数，须与活动兑换比例一致。
CYY_WORKERS = _env_int('CYY_WORKERS', 1, 1, 64)                                 # 账号并发数；默认 1，同一账号仍顺序执行。
CYY_PAGE_SIZE = _env_int('CYY_PAGE_SIZE', 30, 1, 100)                           # 任务列表每页数量。
CYY_MAX_PAGES = _env_int('CYY_MAX_PAGES', 100, 1, 100)                          # 任务列表查询页数上限。
CYY_CONFIRM_ATTEMPTS = _env_int('CYY_CONFIRM_ATTEMPTS', 3, 1, 10)               # 服务端状态复核次数上限。
CYY_CONFIRM_GAP = _env_float('CYY_CONFIRM_GAP', 2, 0, 60)                       # 相邻状态复核的等待间隔，单位为秒。
CYY_QUERY_RETRIES = _env_int('CYY_QUERY_RETRIES', 2, 0, 5)                      # 只读查询失败后的额外重试次数。
CYY_LOTTERY_GAP = _env_float('CYY_LOTTERY_GAP', 8, 0, 600)                      # 相邻抽奖提交的等待间隔，单位为秒。
# 每账号、每业务日期的累计抽奖提交上限。
CYY_MAX_LOTTERY_ATTEMPTS = _env_int('CYY_MAX_LOTTERY_ATTEMPTS', 100, 1, 1000)
# 建立连接的超时秒数。
CYY_HTTP_CONNECT_TIMEOUT = _env_float('CYY_HTTP_CONNECT_TIMEOUT', 5, 0.1, 120)
CYY_HTTP_READ_TIMEOUT = _env_float('CYY_HTTP_READ_TIMEOUT', 20, 0.1, 300)       # 读取响应的超时秒数。
REQUEST_TIMEOUT = (CYY_HTTP_CONNECT_TIMEOUT, CYY_HTTP_READ_TIMEOUT)             # requests 使用的连接、读取超时组合。
CYY_TRUST_ENV = _env_bool('CYY_TRUST_ENV')                                      # 是否继承系统代理等环境配置。
CYY_ALLOW_DIRECT_FALLBACK = _env_bool('CYY_ALLOW_DIRECT_FALLBACK', True)        # 代理获取失败且无静态代理时，是否允许直连回退。
CYY_START_DELAY_MIN = _env_int('CYY_START_DELAY_MIN', 5, 0, 3600)               # 每账号启动延迟的最小秒数。
CYY_START_DELAY_MAX = _env_int('CYY_START_DELAY_MAX', 10, 0, 3600)              # 每账号启动延迟的最大秒数。
if CYY_START_DELAY_MIN > CYY_START_DELAY_MAX:
    CONFIG_ERRORS.append('CYY_START_DELAY_MIN 不能大于 CYY_START_DELAY_MAX')
CYY_OPTION_ID = os.getenv('CYY_OPTION_ID', '').strip()                          # 可选：明确指定服务器返回的任务活动选项。
CYY_TIMEZONE = os.getenv('CYY_TIMEZONE', 'Asia/Shanghai')                       # 业务日期与日志时间使用的时区。
# SQLite 断点记录与运行锁的保存目录。
CYY_STATE_DIR = Path(os.getenv('CYY_STATE_DIR', str(Path(__file__).resolve().parent / '.caoyuanyun_state'))).expanduser()
PUSH_PLUS_TOKEN = os.getenv('PUSH_PLUS_TOKEN', '')                              # 可选的 PushPlus 凭证；完整值不应进入日志。
CYY_ACTIVITY_ID = os.getenv('CYY_ACTIVITY_ID', '11106724')                      # 阅读活动 ID，换期后按平台信息维护。
CYY_MODULE_ID = os.getenv('CYY_MODULE_ID', '41603')                             # 任务活动未提供模块 ID 时使用的配置。
CYY_SIGN_ACTIVITY_ID = _env_int('CYY_SIGN_ACTIVITY_ID', 10609053, 1)            # 签到活动 ID。
CYY_WITHDRAW_ID = _env_int('CYY_WITHDRAW_ID', 13109571, 1)                      # 兑现活动 ID。
CYY_LOTTERY_ID = os.getenv('CYY_LOTTERY_ID', 'baae103051104c234c7408')          # 抽奖活动 ID。

# ============================================================================
# 03 · 平台地址、协议常量与接口路径
# ============================================================================

CYY_BASE = 'https://cyy.nmgcyy.com.cn'                                          # 草原云 App 接口域名。
CYY_API_BASE = 'https://ya.iyunxh.com'                                          # 活动平台接口域名。
CYY_H5_DOMAIN = 'https://nmgrb.y-h5.iyunxh.com'                                 # 活动页面来源域名。
CYY_APP_ID = 'nmgrb'                                                            # 活动平台应用标识。
CYY_APPKEY = 'c17eb7a4cfa2d9fe5d1b4a078b017117'                                 # 协议要求的应用参数，用于活动签名。
CYY_T_ID = '2433'                                                               # 活动平台租户标识。
LOGIN_URL = CYY_BASE + '/member/login/memberLogin'                              # App 账号密码登录接口。
DEVICE_DT_URL = CYY_API_BASE + '/api/aosbase/_auth_dt'                          # 设备身份初始化接口。
APPUSER_INIT_URL = CYY_API_BASE + '/api/aosbase/_auth_appuserinit'              # 使用 App 身份兑换活动平台身份。
SIGN_TIMES_URL = CYY_API_BASE + '/api/aossignin/user_times'                     # 查询当日签到次数与状态。
SIGN_URL = CYY_API_BASE + '/api/aossignin/ac_sub'                               # 提交签到。
USER_INFO_URL = CYY_API_BASE + '/api/aosbase/user_info'                         # 查询用户信息与金币余额。
OPTIONP_LIST_URL = CYY_API_BASE + '/api/aoslearnfoot/_optionp_list'             # 查询阅读活动的任务选项。
OPTIONP_DETAIL_URL = CYY_API_BASE + '/api/aoslearnfoot/optionp_detail'          # 查询指定任务选项的详情。
TASK_LIST_URL = CYY_API_BASE + '/api/aosbasemodule/_task_list'                  # 分页查询任务列表与完成状态。
TASK_CREATE_URL = CYY_API_BASE + '/api/aosbasemodule/task_create'               # 创建任务记录。
TASK_DONE_URL = CYY_API_BASE + '/api/aosbasemodule/task_done'                   # 提交任务完成。
ADD_FOOTPRINT_URL = CYY_BASE + '/fcpublic/Memberfootprint/addfootprint'         # 提交 App 阅读足迹。
COMPLETE_READING_URL = CYY_BASE + '/fcpublic/yundian/complateReading'           # 上报 App 阅读完成。
CAPTCHA_GET_URL = CYY_API_BASE + '/api/basemodule/_captcha_get'                 # 获取验证图片与相关参数。
CAPTCHA_CHECK_URL = CYY_API_BASE + '/api/basemodule/_captcha_check'             # 提交验证数据供服务端校验。
# 兑换业务验证凭证。
CAPTCHA_VERIFY_URL = CYY_API_BASE + '/api/aosbasemodule/intelverifcode_check'
LOTTERY_TIMES_URL = CYY_API_BASE + '/api/aoslottery/ac_lottery_times'           # 查询可用抽奖次数。
LOTTERY_SUB_URL = CYY_API_BASE + '/api/aoslottery/ac_sub'                       # 提交一次抽奖。
# 查询兑现档位的静态 JSON。
WITHDRAW_PACKAGE_URL = CYY_API_BASE + f'/api/static_3/aosbasemodule/_withdrawal_package_show/{CYY_WITHDRAW_ID}.json'
WITHDRAW_SUB_URL = CYY_API_BASE + '/api/aosbasemodule/withdrawal_sub'           # 提交兑现申请。
# 活动页面请求使用的客户端标识。
CYY_USER_AGENT = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) '
                  'AppleWebKit/605.1.15 (KHTML, like Gecko) TMAppName/caoyuanyun '
                  'TMAppName/caoyuanyun tm_language/zh-cn')
CYY_APP_USER_AGENT = 'TMProject/4.7.0 (iPhone; iOS 17.0; Scale/3.00)'           # App 阅读接口使用的客户端标识。
CAPTCHA_AES_KEY = '7Pf0cfZPHy1L7PS2PfCfP8r2BGi461LG'.encode()                   # 既有验证协议使用的加密参数。
CAPTCHA_AES_IV = '8RsVKSCH8mQ4l7cu'.encode()                                    # 既有验证协议使用的初始化向量。
TC_CHARSET = 'abcdefhijkmnprstwxyz2345678'                                      # TransCode 随机字符串的协议字符集。


def get_read_seconds():
    """从配置区间随机选择等待秒数，并按开关应用阅读时长下限。"""
    value = random.randint(*CYY_READ_SECONDS)
    return value if CYY_ALLOW_FAST_READ else max(value, CYY_MIN_READ_SECONDS)


# ============================================================================
# 04 · App 请求加解密与身份字段
# ============================================================================

def _md5(text: str) -> str:
    """计算 UTF-8 文本的 MD5 十六进制摘要，与登录协议保持一致。"""
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _b64encode_str(text: str) -> str:
    """将 UTF-8 文本编码为 Base64 字符串。"""
    return base64.b64encode(text.encode("utf-8")).decode("utf-8")


def _random_string(n: int = 16) -> str:
    """使用登录协议规定的字符集生成随机字符串。"""
    return "".join(random.choice(TC_CHARSET) for _ in range(n))


class TransCode:
    """封装草原云 App 登录协议的请求加密与响应解密。

    算法：AES-128-CBC + PKCS7；加密 JSON 后输出 Base64 密文。
    timestamp 为毫秒时间戳字符串，random_num 为本次请求的随机字符串。

    请求密钥与初始化向量：
        key = md5(base64(timestamp) + md5(random_num))[:16]
        iv  = md5(base64(random_num) + md5(timestamp))[:16]
    响应密钥与初始化向量：
        key = md5(base64(timestamp) + md5(timestamp))[:16]
        iv  = md5(random_num)[:16]

    请求和响应使用不同的派生公式；头部参数须与本次加解密保持配套。
    """

    def __init__(self):
        """生成本次请求的毫秒时间戳、随机数和协议校验字段。"""
        self.timestamp = str(int(time.time() * 1000))
        self.random_num = _random_string(16)
        self.tmencryptkey = _md5(
            _b64encode_str(_md5(self.timestamp) + self.random_num) + self.random_num
        )

    def headers(self) -> Dict[str, str]:
        """生成登录协议要求的 tm* 请求头。"""
        return {
            "tmencrypt": "1",
            "tmtimestamp": self.timestamp,
            "tmrandomnum": self.random_num,
            "tmencryptkey": self.tmencryptkey,
            "tmtimestampnew": self.timestamp,
            "tmrandomnumnew": self.random_num,
            "tmencryptkeynew": self.tmencryptkey,
        }

    def encrypt(self, data: Any) -> str:
        """序列化并加密请求数据，返回 Base64 密文。"""
        if isinstance(data, (dict, list)):
            plaintext = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
        else:
            plaintext = str(data)

        key = _md5(_b64encode_str(self.timestamp) + _md5(self.random_num))[:16]
        iv = _md5(_b64encode_str(self.random_num) + _md5(self.timestamp))[:16]

        cipher = AES.new(key.encode("utf-8"), AES.MODE_CBC, iv.encode("utf-8"))
        ct = cipher.encrypt(pad(plaintext.encode("utf-8"), AES.block_size))
        return base64.b64encode(ct).decode("utf-8")

    def decrypt(self, ciphertext: str) -> Any:
        """按响应协议解密密文，解析并返回 JSON 数据。"""
        key = _md5(_b64encode_str(self.timestamp) + _md5(self.timestamp))[:16]
        iv = _md5(self.random_num)[:16]

        cipher = AES.new(key.encode("utf-8"), AES.MODE_CBC, iv.encode("utf-8"))
        pt = unpad(cipher.decrypt(base64.b64decode(ciphertext)), AES.block_size)
        return json.loads(pt.decode("utf-8"))


def _gen_device_num() -> str:
    """生成 16 位十六进制设备编号。"""
    return secrets.token_hex(8)


def _gen_mac_no() -> str:
    """生成协议字段使用的 32 位大写十六进制编号。"""
    return secrets.token_hex(16).upper()


def extract_token(data: Any) -> Optional[str]:
    """兼容多种登录响应结构，提取首个有效的身份 token。"""
    if not isinstance(data, dict):
        return None

    candidates = [
        data.get("token"),
        data.get("accessToken"),
        data.get("access_token"),
        data.get("jwt"),
    ]

    inner = data.get("data")
    if isinstance(inner, dict):
        candidates.extend([
            inner.get("token"),
            inner.get("accessToken"),
            inner.get("access_token"),
            inner.get("jwt"),
        ])

        user = inner.get("user")
        if isinstance(user, dict):
            candidates.extend([
                user.get("token"),
                user.get("accessToken"),
                user.get("access_token"),
                user.get("jwt"),
            ])

    for item in candidates:
        if item and item != "null":
            return str(item)

    return None


def extract_member_id(raw_login: Any) -> int:
    """从当前或旧版登录响应中提取 member_id；无法识别时返回 0。"""
    if not isinstance(raw_login, dict):
        return 0

    # 账号密码登录：直接从解密数据的 member_info 提取会员标识。
    member = raw_login.get("member_info")
    if isinstance(member, dict):
        try:
            return int(member.get("member_id") or 0)
        except (TypeError, ValueError):
            return 0

    # 兼容旧响应：从 data.member_info 提取会员标识。
    inner = raw_login.get("data")
    if not isinstance(inner, dict):
        return 0
    member = inner.get("member_info")
    if isinstance(member, dict):
        try:
            return int(member.get("member_id") or 0)
        except (TypeError, ValueError):
            return 0
    return 0


# ============================================================================
# 05 · 活动平台签名与请求头
# ============================================================================

def md5(text: str) -> str:
    """计算活动平台签名使用的 UTF-8 文本 MD5 摘要。"""
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def guid32() -> str:
    """生成活动平台使用的 32 位随机字母数字字符串。"""
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    return "".join(random.choice(alphabet) for _ in range(32))


def get_aas_key(appkey: str) -> str:
    """按偶数位、奇数位重排 appkey，再计算活动平台签名所需的摘要。"""
    if not appkey:
        return ""
    even = "".join(appkey[i] for i in range(0, len(appkey), 2))
    odd = "".join(appkey[i] for i in range(1, len(appkey), 2))
    return md5(even + odd)


def urlencode_component(value: Any) -> str:
    """按活动前端规则编码参数值，将空格转为 +。"""
    text = quote(str(value), safe="~")
    text = text.replace("!", "%21").replace("'", "%27").replace("(", "%28").replace(")", "%29") \
        .replace("*", "%2A").replace("%20", "+")
    return text


def ksort(params: Dict[str, Any]) -> Dict[str, Any]:
    """按参数名称升序返回字典，用于构造稳定的签名输入。"""
    return {k: params[k] for k in sorted(params.keys())}


def obj_to_query(params: Dict[str, Any], leading_qmark: bool = False) -> str:
    """按键名排序并编码参数，拼接为查询字符串。"""
    parts = []
    for k in sorted(params.keys()):
        parts.append(k + "=" + urlencode_component(params[k]))
    query = "&".join(parts)
    return ("?" if leading_qmark else "") + query


def make_signature() -> str:
    """生成活动平台请求签名。

    签名包含应用标识、随机数、毫秒时间戳及摘要，应在发送请求时重新生成。
    """
    aaskey = get_aas_key(CYY_APPKEY)
    nonce = guid32()
    ts = int(time.time() * 1000)
    sig = md5(CYY_APP_ID + nonce + str(ts) + aaskey)
    return f"{CYY_APP_ID};{nonce};{ts};{sig}"


def iyunxh_headers(
    access_token: str,
    user_id: int,
    access_api_dt: str,
) -> Dict[str, str]:
    """组合活动平台的用户、设备、租户与客户端请求头。"""
    return {
        "Access-Token": access_token,
        "Access-User-Id": str(user_id),
        "Access-T-Id": CYY_T_ID,
        "Access-T-Id-In": CYY_T_ID,
        "Access-Api-Unique-Token": "1",
        "Access-Wxclient-Type": "wx_app",
        "Access-Api-Signature": make_signature(),
        "Access-Api-Dt": access_api_dt,
        "Content-Type": "application/json",
        "User-Agent": CYY_USER_AGENT,
        "Origin": CYY_H5_DOMAIN,
        "Referer": CYY_H5_DOMAIN + "/",
    }


# ============================================================================
# 06 · 业务接口基础调用
# ============================================================================

def signin_times(account: str, headers: Dict[str, str]) -> Dict[str, Any]:
    """查询签到状态和当天剩余次数。"""
    sign_headers = dict(headers)
    sign_headers["X-Requested-With"] = "com.innermongoliadaily.activity"
    url = f"{SIGN_TIMES_URL}?{urlencode({'activity_id': CYY_SIGN_ACTIVITY_ID})}"
    return api_get(account, url, sign_headers)


def signin(account: str, headers: Dict[str, str]) -> Dict[str, Any]:
    """提交一次签到请求，返回原始业务响应。"""
    sign_headers = dict(headers)
    sign_headers["X-Requested-With"] = "com.innermongoliadaily.activity"
    return api_post(account, SIGN_URL, sign_headers, {
        "id": CYY_SIGN_ACTIVITY_ID,
        "afs_tokenid": "",
        "collect_info": "",
        "longitude": 0,
        "latitude": 0,
    })


def lottery_times(account: str, headers: Dict[str, str]) -> Dict[str, Any]:
    """查询当前抽奖活动的剩余次数。"""
    url = f"{LOTTERY_TIMES_URL}?{urlencode({'id': CYY_LOTTERY_ID})}"
    return api_get(account, url, headers)


def get_user_info(account: str, headers: Dict[str, str]) -> Dict[str, Any]:
    """查询活动平台用户信息，供金币余额解析使用。"""
    return api_get(account, USER_INFO_URL, headers)


def get_optionp_list(account: str, headers: Dict[str, str]) -> Dict[str, Any]:
    """查询配置阅读活动下服务器提供的任务选项列表。"""
    url = f"{OPTIONP_LIST_URL}?{urlencode({'activity_id': CYY_ACTIVITY_ID})}"
    return api_get(account, url, headers)


def get_optionp_detail(account: str, headers: Dict[str, str], option_id: Any) -> Dict[str, Any]:
    """查询指定任务选项的详情和完成数量。"""
    url = f"{OPTIONP_DETAIL_URL}?{urlencode({'id': option_id})}"
    return api_get(account, url, headers)


def task_create(account: str, headers: Dict[str, str], task_id: Any) -> Dict[str, Any]:
    """为指定任务创建记录，返回服务器分配的任务记录信息。"""
    return api_post(account, TASK_CREATE_URL, headers, {"task_id": task_id})


def task_done(
    account: str,
    headers: Dict[str, str],
    task_record_id: str,
    afs_tokenid: str = "",
) -> Dict[str, Any]:
    """提交任务完成请求及当前业务的验证凭证。"""
    return api_post(account, TASK_DONE_URL, headers, {
        "task_record_id": task_record_id,
        "collect_info": "",
        "afs_tokenid": afs_tokenid,
        "device_token": "",
    })


def add_foot_print(
    account: str,
    app_user_token: str,
    member_id: int,
    article_id: int,
    title: str,
    news_url: str,
) -> Dict[str, Any]:
    """向 App 接口提交文章阅读足迹。

    请求使用 App 身份和登录协议的 tm* 字段；足迹受理不等于任务已完成。
    """
    param = {"h5url": news_url, "type": 1}
    body = {
        "app_id": "fcinformation",
        "native": 1,
        "src": "NewsI004WKDetailViewController",
        "paramStr": json.dumps(param, ensure_ascii=False),
        "title": title,
        "pic": "",
        "member_id": member_id,
        "intro": " ",
        "article_id": article_id,
        "article_type": "1",
        "wwwFolder": "wwwFolder",
    }
    # tm* 请求头使用 TransCode 的时间戳与随机数派生规则。
    # 时间戳、随机数及派生参数必须保持配套，不能随意替换。
    tc = TransCode()
    headers = {
        "token": app_user_token,
        "User-Agent": CYY_APP_USER_AGENT,
        **tc.headers(),
    }
    return api_post(account, ADD_FOOTPRINT_URL, headers, body)


def complete_reading(
    account: str,
    app_user_token: str,
    member_id: int,
    article_id: int,
) -> Dict[str, Any]:
    """向 App 接口上报文章阅读完成信号。

    接口受理后，仍需查询活动平台的任务状态确认最终完成结果。
    """
    headers = {
        "token": app_user_token,
        "guid": str(uuid.uuid4()),
        "User-Agent": CYY_APP_USER_AGENT,
    }
    return api_post(account, COMPLETE_READING_URL, headers, {
        "content_id": article_id,
        "member_id": member_id,
    })


# ============================================================================
# 07 · 验证接入与图片处理
# ============================================================================

def solve_captcha(account: str, headers: Dict[str, str]) -> str:
    """使用既有验证适配器取得服务端确认的 afs_tokenid。

    流程：获取图片 → 计算候选位置 → 提交校验 → 换取业务验证凭证。
    对应接口：_captcha_get → _captcha_check → intelverifcode_check。
    图片使用当前账号的会话与代理；候选位置仅供校验，不保证验证成功。
    """
    if not HAS_PIL:
        raise RuntimeError("需要 pillow/numpy 才能自动求解滑块(pip install pillow numpy)")

    def _aes_cbc_encrypt(plaintext: bytes) -> bytes:
        """按既有验证协议对提交数据执行 AES-CBC 加密。"""
        if HAS_CRYPTO:
            cipher = AES.new(CAPTCHA_AES_KEY, AES.MODE_CBC, CAPTCHA_AES_IV)
            return cipher.encrypt(pad(plaintext, 16))
        raise VerificationBlocked("缺少 pycryptodome，不能执行验证")

    def _aes_encrypt_b64(obj: Any, url_quote: bool = False) -> str:
        """将验证数据序列化、加密并编码为 Base64，按需进行 URL 编码。"""
        text = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        value = base64.b64encode(_aes_cbc_encrypt(text)).decode()
        return quote(value) if url_quote else value

    def _captcha_random_string(n: int) -> str:
        """生成验证请求使用的随机字符串。"""
        alphabet = "twxyz2345678"
        return "".join(random.choice(alphabet) for _ in range(n))

    def _find_gap(bg_img: Any, block_img: Any) -> Tuple[int, int, Any]:
        """用透明度掩码加权相似度及亮度低谷计算横向候选位置。

        返回相似度最大位置、亮度候选位置和各位置得分；结果仅供后续服务端校验。
        """
        bg = np.asarray(bg_img.convert("RGB"), dtype=np.float64)
        rgba = np.asarray(block_img.convert("RGBA"), dtype=np.float64)
        alpha = rgba[:, :, 3:4] / 255.0
        piece = rgba[:, :, :3]
        bw = rgba.shape[1]
        h, width = bg.shape[0], bg.shape[1]
        scores = []
        for x in range(0, width - bw + 1):
            win = bg[:, x:x + bw]
            m = alpha
            num = (m * piece * win).sum()
            d1 = (m * piece * piece).sum()
            d2 = (m * win * win).sum()
            scores.append(num / math.sqrt(d1 * d2) if d1 > 0 and d2 > 0 else 0.0)
        x_max = int(np.argmax(scores))
        colmean = bg.mean(axis=(0, 2))
        from numpy.lib.stride_tricks import sliding_window_view
        sw = sliding_window_view(colmean, min(bw, 20)).mean(axis=1)
        x_bright = int(np.argmin(sw))
        return x_max, x_bright, scores

    def _build_track(target_x: float, width: int) -> List[Dict[str, Any]]:
        """按既有协议构造位置与时间采样序列，最多保留 100 个点。"""
        track = []
        x = 0.0
        accel = random.uniform(1.4, 1.8)
        decel_start = target_x * 0.72
        while x < target_x - 0.5 and len(track) < 99:
            if x < decel_start:
                v = accel + random.uniform(-0.2, 0.2)
                x += v * 1.0
            else:
                x += max(0.2, accel * (target_x - x) / (target_x - decel_start + 1)) + random.uniform(-0.15, 0.15)
            track.append({"x": round(x, 1), "y": 0, "time": 100})
        if track:
            track[-1]["x"] = target_x
        else:
            track.append({"x": target_x, "y": 0, "time": 100})
        return track

    referer = CYY_H5_DOMAIN + "/module-study/pass-detail/pass-detail"
    now = int(time.time())
    params = {"once": _captcha_random_string(10), "referer": referer,
              "timestamp": now, "type": "1"}
    sig = _aes_encrypt_b64(params, url_quote=True)
    url = CAPTCHA_GET_URL + "?" + urlencode({
        "once": params["once"], "referer": referer,
        "timestamp": now, "type": "1", "signature": sig})

    get_resp = api_get(account, url, headers)
    if get_resp.get("code") not in ("0", 0):
        raise RuntimeError("获取验证码失败: %s" % json_preview(get_resp, 300))
    data = get_resp.get("data") or {}
    token = data.get("token")
    bg_url = data.get("background")
    blk_url = data.get("block")
    if not token or not bg_url or not blk_url:
        raise RuntimeError("验证码数据不完整: %s" % json_preview(data, 300))

    # 验证图片通过当前账号的统一请求层下载，使用相同会话和代理。
    bg = Image.open(BytesIO(_download_captcha_image(bg_url)))
    blk = Image.open(BytesIO(_download_captcha_image(blk_url)))

    x_max, x_bright, scores = _find_gap(bg, blk)
    bg_w = bg.width
    candidates = [("ncc_max", x_max), ("bright_min", x_bright),
                  ("ncc_min", int(np.argmin(scores)))]
    for name, x in candidates:
        if x + 60 > bg_w - 1:
            continue
        log_event("verification", "正在校验验证候选", "RUNNING")
        track = _build_track(x, bg_w)
        payload = {"x": x, "width": bg_w, "track": track}
        enc = _aes_encrypt_b64(payload)
        check_body = {"token": token, "data": enc,
                      "referer": referer, "type": "1"}
        check_resp = api_post(account, CAPTCHA_CHECK_URL, headers, check_body)
        if check_resp.get("code") in ("0", 0) and safe_data(check_resp).get("result"):
            validate = safe_data(check_resp).get("token") or ""
            log_event("verification", "图形验证已通过，继续校验活动凭证")
            verify_resp = api_post(account, CAPTCHA_VERIFY_URL, headers, {
                "validate": validate, "verif_type": 3,
                "afs_uuid": "", "source": "yundian"})
            if verify_resp.get("code") in ("0", 0):
                tokenid = safe_data(verify_resp).get("tokenid") or ""
                log_event("verification", "活动验证接口已通过", "SUCCESS")
                return str(tokenid)
            log_event("verification", "活动凭证校验未通过：" + api_message(verify_resp), "WARN")
        else:
            log_event("verification", "当前候选校验未通过：" + api_message(check_resp), "WARN")
    raise RuntimeError("全部候选位置验证失败")


def _jl_accounts():
    """解析蛟龙服务账号配置，每行使用账号与密码组成一组。"""
    raw = (os.getenv("JL_ACCOUNT") or "").strip()
    out = []
    for line in raw.replace("\r", "").split("\n"):
        line = line.strip()
        if not line:
            continue
        parts = re.split(r"[&|,]", line)
        if len(parts) >= 2 and parts[0].strip() and parts[1].strip():
            out.append((parts[0].strip(), parts[1].strip()))
    return out


def _norm_proxy(s):
    """补齐代理协议前缀，生成 HTTP、HTTPS 共用的 requests 代理配置。"""
    s = (s or "").strip().strip("'\"")
    if not s:
        return None
    if "://" not in s:
        s = "http://" + s
    return {"http": s, "https": s}


# ============================================================================
# 08 · 日志脱敏、时间与通用响应处理
# ============================================================================

_TL = threading.local()                                                         # 线程局部账号上下文，避免不同账号相互覆盖。
_PRINT_LOCK = threading.RLock()                                                 # 串行输出日志，避免并发文本交错。
_SECRET_LOCK = threading.RLock()                                                # 保护敏感值登记集合。
_SECRETS = set()                                                                # 仅用于输出脱敏的敏感值集合。
_STOP_EVENT = threading.Event()                                                 # 运行中断标记，阻止后续请求与等待。


def register_secret(value):
    """登记需要脱敏的敏感值，供统一日志与报告输出使用。"""
    if value and len(str(value)) >= 3:
        with _SECRET_LOCK:
            _SECRETS.add(str(value))


def mask(value):
    """生成手机号或其他标识的简短脱敏展示文本。"""
    value = str(value or '')
    if not value:
        return '-'
    if re.fullmatch(r'\+?\d{6,20}', value):
        return '***' + value[-4:]
    return '***' if len(value) < 8 else value[:3] + '***' + value[-3:]


def redact(value):
    """隐藏已登记凭证及常见敏感字段，过滤手机号、代理认证和带凭证的 URL。"""
    text = str(value or '')
    with _SECRET_LOCK:
        secrets_to_hide = sorted(_SECRETS, key=len, reverse=True)
    for secret in secrets_to_hide:
        text = text.replace(secret, '[已隐藏]')
    text = re.sub(r'(?<!\d)(1\d{10})(?!\d)', lambda m: mask(m.group()), text)
    text = re.sub(r'(?i)([?&](?:token|fc_token|access_token|password|app_user_token)=)[^&#\s]+', r'\1[已隐藏]', text)
    text = re.sub(r'(?i)((?:https?|socks5h?)://)[^\s/@]+:[^\s/@]+@', r'\1***@', text)
    text = re.sub(r'(?<![\w/])[^\s:@/]+:[^\s@/]+@([^\s/]+)', r'***@\1', text)
    text = re.sub(r'(?i)((?:password|access_token|app_user_token|afs_tokenid|token|signature|PUSH_PLUS_TOKEN)[\"\']?\s*[:=]\s*)[\"\']?[^\s,}\"\']+', r'\1[已隐藏]', text)
    return text


def _print(*args, **kwargs):
    """通过统一脱敏入口输出日志，使用线程锁避免多账号输出交错，并默认实时刷新。"""
    with _PRINT_LOCK:
        kwargs.setdefault('flush', True)
        builtins.print(*(redact(arg) for arg in args), **kwargs)


LOG_STATUS_LABELS = {
    'INFO': '信息', 'RUNNING': '进行中', 'WAITING': '等待', 'WARN': '提醒',
    'SUCCESS': '成功', 'PARTIAL': '部分完成', 'FAILED': '失败',
    'BLOCKED': '受阻', 'UNKNOWN': '待确认', 'SKIPPED': '跳过',
}
LOG_STEP_LABELS = {
    'startup': '启动', 'config': '配置', 'account': '账号', 'proxy': '代理',
    'auth': '登录', 'signin': '签到', 'tasks': '阅读任务', 'lottery': '抽奖',
    'gold': '金币', 'withdraw': '提现', 'execution': '执行', 'summary': '汇总',
    'push': '推送', 'verification': '验证',
}


def _log_clean(value):
    """清理日志中的终端控制序列、控制字符和双向文本标记。

    清理前后分别脱敏，防止敏感值被控制字符拆分后进入输出。
    """
    text = redact('' if value is None else str(value))
    text = re.sub(r'\x1b\][^\x07]*(?:\x07|\x1b\\)', '', text)
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text)
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]', '', text)
    # 控制字符可能把敏感值拆开，清理后再次脱敏，再拆分输出行。
    return redact(text)


def _log_duration(elapsed):
    """将有限、非负的耗时转换为中文秒数；无效耗时返回 None。"""
    if (isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool)
            and math.isfinite(elapsed) and elapsed >= 0):
        return f'{elapsed:.1f} 秒'
    return None


def log_event(step, message, status='INFO', ctx=None, index=None, total=None, elapsed=None):
    """按时间、账号、中文步骤和状态生成统一日志前缀。

    每行都保留上下文；同一事件一次打印并实时刷新，避免并发日志交错。
    进度状态只用于展示，未知状态按待确认处理。
    """
    ctx = ctx if ctx is not None else current_context()
    index = index if index is not None else getattr(ctx, 'index', None)
    total = total if total is not None else getattr(ctx, 'total', None)
    try:
        timestamp = now_text().rsplit(' ', 1)[-1]
    except ValueError:
        timestamp = datetime.now(timezone(timedelta(hours=8))).strftime('%H:%M:%S')
    scope = '系统'
    if ctx is not None or index is not None:
        progress = f'{index}/{total}' if total else str(index or '-')
        account = f' {mask(ctx.account)}' if ctx is not None else ''
        scope = f'账号 {progress}{account}'
    step_label = _log_clean(LOG_STEP_LABELS.get(str(step), str(step))).replace('\n', ' ')
    status_label = LOG_STATUS_LABELS.get(str(status).upper(), '待确认')
    prefix = f'[{timestamp}] [{scope}] [{step_label}] [{status_label}] '
    lines = _log_clean(message).splitlines() or ['']
    duration = _log_duration(elapsed)
    if duration:
        lines[-1] += f'（耗时 {duration}）'
    # 整条事件一次打印；多行也都有账号前缀，且不会与其他账号交错。
    _print('\n'.join(prefix + line for line in lines), flush=True)


def _log_value(value, limit=180):
    """将允许展示的标量转换为简短诊断文本，隐藏敏感值并限制长度。"""
    if value is None:
        return '未知'
    if isinstance(value, bool):
        return '是' if value else '否'
    if not isinstance(value, (str, int, float, Decimal)):
        return None
    text = _log_clean(value).replace('\n', ' ').strip()
    return text if len(text) <= limit else text[:limit] + '…'


def _log_counts(counts):
    """按固定顺序生成成功、部分完成、失败、受阻、待确认和跳过的中文统计。"""
    counts = counts if isinstance(counts, dict) else {}
    values = []
    for key in ('SUCCESS', 'PARTIAL', 'FAILED', 'BLOCKED', 'UNKNOWN', 'SKIPPED'):
        value = counts.get(key, 0)
        count = value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else '未知'
        values.append(f'{LOG_STATUS_LABELS[key]} {count}')
    return ' / '.join(values)


def _log_details(name, result):
    """按业务白名单提取可展示的诊断信息，避免输出完整响应对象。

    异常子项最多展示 5 条，其余只提示数量；字段值统一清理、脱敏并截断。
    """
    data = result.get('data') if isinstance(result, dict) else None
    data = data if isinstance(data, dict) else {}
    fields = {
        'signin': [('activity_id', '活动'), ('server_code', '服务端代码'),
                   ('after_signed', '签到标记'), ('proof', '确认来源'),
                   ('legacy_quota_success_ignored', '已兼容旧误判缓存')],
        'tasks': [('attempted', '本轮尝试'), ('confirmed', '已确认完成')],
        'lottery': [('confirmed_draws', '已确认次数'), ('attempts', '累计提交'),
                    ('remaining', '剩余次数'), ('known_reported_gold', '接口报告金币'),
                    ('unknown_reward_draws', '奖励未知次数')],
        'withdraw': [('price', '申请金额'), ('needed_gold', '所需金币'),
                     ('application_accepted', '申请已受理')],
    }
    proof_labels = {'query_signed_flag': '状态查询明确标记',
                    'query_daily_count': '本期签到日计数查询',
                    'submit_signed_flag': '提交响应明确标记',
                    'already_signed_message': '接口明确已签到',
                    'submit_success_message': '接口明确签到成功'}
    details = []
    values = []
    for key, label in fields.get(name, []):
        if key in data:
            value = proof_labels.get(data[key], data[key]) if key == 'proof' and isinstance(data[key], str) else data[key]
            rendered = _log_value(value)
            if rendered is not None:
                values.append(f'{label}={rendered}')
    if values:
        details.append('；'.join(values))
    if name == 'signin':
        for key, label in [('before_query', '本次状态查询'), ('submit_response', '签到提交回执'),
                           ('after_query', '复核状态查询')]:
            snapshot = data.get(key)
            if not isinstance(snapshot, dict):
                if key == 'submit_response' and data.get('write_started'):
                    details.append('签到提交回执：旧记录未保存业务字段；本次未重复提交')
                continue
            fields = snapshot.get('data_fields')
            fields = [field for field in fields if isinstance(field, str)
                      and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', field)][:40] if isinstance(fields, list) else []
            values = [f'code={_log_value(snapshot.get("code"))}',
                      f'data类型={_log_value(snapshot.get("data_type"))}',
                      'data字段=' + (','.join(fields) or '空')]
            for field in ('gold', 'times', 'day_remain'):
                rendered = _log_value(snapshot[field]) if field in snapshot else '未返回'
                values.append(f'{field}={rendered or "字段格式异常"}')
            details.append(label + '：' + '；'.join(values))
    if isinstance(data.get('counts'), dict):
        details.append('明细统计：' + _log_counts(data['counts']))
    if result.get('status') in ('FAILED', 'UNKNOWN', 'BLOCKED', 'PARTIAL'):
        for key, label in [('server_message', '服务器'), ('query_error', '查询原因')]:
            rendered = _log_value(data[key]) if key in data else None
            if rendered and rendered != result.get('message'):
                details.append(f'{label}：{rendered}')
    items = data.get('items') if isinstance(data.get('items'), list) else []
    problems = [item for item in items if isinstance(item, dict)
                and item.get('status') in ('FAILED', 'UNKNOWN', 'BLOCKED', 'PARTIAL')]
    for item in problems[:5]:
        evidence = item.get('data') if isinstance(item.get('data'), dict) else item
        task_id = _log_value(item.get('task_id', evidence.get('task_id')))
        label = '任务 ' + task_id if task_id and task_id != '未知' else '子项'
        message = _log_value(item.get('message', ''), 240) or '缺少结果说明'
        details.append(f'{label} [{LOG_STATUS_LABELS[item["status"]]}] {message}')
    if len(problems) > 5:
        details.append(f'另有 {len(problems) - 5} 个异常子项，请查看任务记录')
    return details


def log_step_result(ctx, name, result, elapsed=None):
    """将步骤结果与受限诊断明细合并，按统一日志格式输出并按需附加耗时。"""
    message = result.message
    duration = _log_duration(elapsed)
    if duration:
        message += f'（耗时 {duration}）'
    lines = [message] + ['  ' + line for line in _log_details(name, result.as_dict())]
    log_event(name, '\n'.join(lines), result.status, ctx=ctx)


def json_preview(data, limit=800):
    """序列化、脱敏并截断数据，生成用于诊断的安全预览文本。"""
    try:
        text = json.dumps(data, ensure_ascii=False)
    except Exception:
        text = str(data)
    return redact(text)[:limit]


def to_float(value):
    """尝试转换为浮点数；无法转换时返回 0.0。"""
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def safe_data(resp):
    """安全提取响应中的字典型 data，其他结构返回空字典。"""
    data = resp.get('data') if isinstance(resp, dict) else None
    return data if isinstance(data, dict) else {}


def api_ok(resp, app=False):
    """按对应接口的业务成功码判断响应，传输异常不视为成功。"""
    return isinstance(resp, dict) and not resp.get('_transport_error') and str(resp.get('code')) == ('200' if app else '0')


def api_message(resp):
    """从响应中提取并脱敏错误说明，限制展示长度。"""
    if not isinstance(resp, dict):
        return '响应格式异常'
    return redact(resp.get('msg') or resp.get('message') or resp.get('_transport_error') or '缺少业务响应')[:240]


def business_timezone():
    """取得配置的业务时区；上海时区缺少数据库时使用 UTC+8 回退。"""
    try:
        return ZoneInfo(CYY_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        if CYY_TIMEZONE == 'Asia/Shanghai':
            return timezone(timedelta(hours=8))
        raise ValueError('CYY_TIMEZONE 无效或缺少时区数据')


def now_text():
    """返回业务时区下的当前时间文本。"""
    return datetime.now(business_timezone()).strftime('%Y-%m-%d %H:%M:%S')


def sleep(seconds):
    """执行可被中断信号唤醒的等待，拒绝无效等待时长。"""
    if seconds < 0 or not math.isfinite(seconds):
        raise ValueError('等待时间无效')
    if _STOP_EVENT.wait(seconds):
        raise InterruptedError('运行已中止')


# ============================================================================
# 09 · 步骤结果与账号独立上下文
# ============================================================================

@dataclass
class StepResult:
    """保存单个业务步骤的结构化结果。

    状态区分成功、部分完成、失败、跳过、受阻和待确认，避免以流程结束代替业务成功。
    """
    status: str
    message: str
    data: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        """规范并校验状态名称，对结果说明统一脱敏。"""
        self.status = str(self.status).upper()
        if self.status not in {'SUCCESS', 'PARTIAL', 'FAILED', 'SKIPPED', 'BLOCKED', 'UNKNOWN'}:
            raise ValueError('非法业务结果状态')
        self.message = redact(self.message)

    def as_dict(self):
        """将步骤状态、说明和证据数据转换为报告使用的字典。"""
        return {'status': self.status, 'message': self.message, 'data': self.data}


def aggregate_steps(items, label='任务'):
    """按各步骤的实际状态计算汇总结果。

    待确认状态优先保留；部分成功与全部成功分别统计，跳过项不参与成功条件判断。
    """
    active = [item for item in items if item.status != 'SKIPPED']
    counts = {status: sum(item.status == status for item in items) for status in (
        'SUCCESS', 'PARTIAL', 'FAILED', 'SKIPPED', 'BLOCKED', 'UNKNOWN')}
    if not active:
        status = 'SKIPPED'
    elif any(item.status == 'UNKNOWN' for item in active):
        status = 'UNKNOWN'
    elif all(item.status == 'SUCCESS' for item in active):
        status = 'SUCCESS'
    elif any(item.status in ('SUCCESS', 'PARTIAL') for item in active):
        status = 'PARTIAL'
    elif any(item.status == 'BLOCKED' for item in active):
        status = 'BLOCKED'
    else:
        status = 'FAILED'
    return StepResult(status, f'{label}：成功 {counts["SUCCESS"]}，失败 {counts["FAILED"]}，'
                      f'受阻 {counts["BLOCKED"]}，待确认 {counts["UNKNOWN"]}，跳过 {counts["SKIPPED"]}',
                      {'counts': counts, 'items': [item.as_dict() for item in items]})


@dataclass
class AccountContext:
    """保存单个账号独享的运行上下文。

    包含两套身份、Session、代理、验证凭证、业务日期和步骤结果。
    账号序号与总数用于日志展示；上下文随工作线程绑定，不共享认证或抽奖状态。
    """
    account: str
    password: str = field(default='', repr=False)
    index: int = 0
    store: Any = field(default=None, repr=False)
    app_token: str = field(default='', repr=False)
    member_id: int = 0
    access_token: str = field(default='', repr=False)
    user_id: int = 0
    device_token: str = field(default='', repr=False)
    headers: Dict[str, str] = field(default_factory=dict, repr=False)
    verification_token: str = field(default='', repr=False)
    verification_tokens: Dict[str, str] = field(default_factory=dict, repr=False)
    used_verification_tokens: set = field(default_factory=set, repr=False)
    session: Any = field(default=None, repr=False)
    proxies: Any = field(default=None, repr=False)
    results: Dict[str, StepResult] = field(default_factory=dict)
    business_date: str = field(default_factory=lambda: datetime.now(business_timezone()).date().isoformat())
    auth_generation: int = 0
    proxy_lease: Any = field(default=None, repr=False)
    total: int = 0

    def __post_init__(self):
        """登记敏感值，并为账号准备独立 Session 和状态存储。"""
        register_secret(self.account)
        register_secret(self.password)
        if self.session is None:
            self.session = requests.Session()
            self.session.trust_env = CYY_TRUST_ENV
        if self.store is None:
            self.store = StateStore(CYY_STATE_DIR / 'operations.sqlite3')


@contextmanager
def bind_context(ctx):
    """临时绑定当前线程的账号上下文，并在退出时恢复之前的绑定。"""
    previous = getattr(_TL, 'context', None)
    previous_proxy = getattr(_TL, 'proxies', None)
    _TL.context = ctx
    _TL.proxies = ctx.proxies
    try:
        yield ctx
    finally:
        _TL.context = previous
        _TL.proxies = previous_proxy


def current_context():
    """返回当前线程绑定的账号上下文；未绑定时返回 None。"""
    return getattr(_TL, 'context', None)


def _px():
    """取得当前账号的代理配置，未绑定账号时使用线程局部配置。"""
    ctx = current_context()
    return ctx.proxies if ctx is not None else getattr(_TL, 'proxies', None)


def _set_px(proxies):
    """同步更新当前线程及账号上下文的代理配置。"""
    _TL.proxies = proxies
    ctx = current_context()
    if ctx is not None:
        ctx.proxies = proxies


# ============================================================================
# 10 · 断点状态与跨进程运行锁
# ============================================================================

class StateStore:
    """使用 SQLite 保存业务进度与操作证据。

    记录按账号摘要、业务日期、活动和操作标识隔离，不保存密码或临时身份凭证。
    本地记录用于恢复与防止重复提交，不能替代服务端状态核实。
    """
    def __init__(self, path):
        """准备状态目录和业务操作表。"""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute('''CREATE TABLE IF NOT EXISTS operations (
                account TEXT, day TEXT, activity TEXT, kind TEXT, opkey TEXT,
                status TEXT NOT NULL, payload TEXT NOT NULL, updated TEXT NOT NULL,
                PRIMARY KEY (account, day, activity, kind, opkey))''')

    @contextmanager
    def _connect(self):
        """创建事务连接，配置忙等待，并确保退出时关闭数据库。"""
        connection = sqlite3.connect(str(self.path), timeout=20)
        try:
            connection.execute('PRAGMA busy_timeout=20000')
            with connection:
                yield connection
        finally:
            connection.close()

    def _key(self, ctx, kind, key, activity):
        """生成账号、日期、活动、操作类型与操作标识组成的隔离键。"""
        return (hashlib.sha256(ctx.account.encode()).hexdigest(), ctx.business_date,
                str(activity), str(kind), str(key))

    def get(self, ctx, kind, key, activity=''):
        """读取指定操作的状态与证据；没有记录时返回 None。"""
        with self._connect() as connection:
            row = connection.execute('SELECT status,payload FROM operations WHERE '
                                     'account=? AND day=? AND activity=? AND kind=? AND opkey=?',
                                     self._key(ctx, kind, key, activity)).fetchone()
        return {'status': row[0], 'data': json.loads(row[1])} if row else None

    def put(self, ctx, kind, key, status, data=None, activity=''):
        """清理敏感字段后，在事务中写入或更新操作状态。"""
        def clean(value):
            """递归过滤敏感字段，并对字符串证据执行脱敏。"""
            if isinstance(value, dict):
                return {str(k): clean(v) for k, v in value.items() if not re.search(
                    r'password|token|signature|secret|proxy|credential', str(k), re.I)}
            if isinstance(value, (list, tuple)):
                return [clean(v) for v in value]
            return redact(value) if isinstance(value, str) else value
        payload = json.dumps(clean(data or {}), ensure_ascii=False, default=str)
        with self._connect() as connection:
            connection.execute('INSERT INTO operations VALUES (?,?,?,?,?,?,?,?) '
                               'ON CONFLICT(account,day,activity,kind,opkey) DO UPDATE SET '
                               'status=excluded.status,payload=excluded.payload,updated=excluded.updated',
                               (*self._key(ctx, kind, key, activity), str(status), payload, now_text()))


def _pid_alive(pid):
    """辅助检查指定进程是否仍存在，兼容 Windows 与类 Unix 系统。"""
    if pid == os.getpid():
        return True
    if os.name == 'nt':
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return ctypes.windll.kernel32.GetLastError() == 5
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


_RUN_LOCK_GUARD = threading.RLock()                                             # 保护本进程内的运行锁登记。
_RUN_LOCK_PATHS = set()                                                         # 本进程当前占用的锁路径。


class RunLock:
    """通过操作系统占用锁阻止账号或代理节点被同时使用。

    锁文件可以长期保留；上下文退出或进程结束后释放占用。
    同一状态目录下的脚本副本共享锁保护。
    """
    def __init__(self, path):
        """准备锁文件路径及当前占用标识。"""
        self.path = Path(path)
        self.owned = False
        self.nonce = secrets.token_hex(16)
        self.file = None
        self.key = str(self.path.resolve()).casefold() if os.name == 'nt' else str(self.path.resolve())

    def __enter__(self):
        """取得进程内与操作系统锁，占用冲突时明确报错。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _RUN_LOCK_GUARD:
            if self.key in _RUN_LOCK_PATHS:
                raise RuntimeError('已有运行正在处理该账号，请等待结束')
            _RUN_LOCK_PATHS.add(self.key)
        try:
            self.file = self.path.open('a+b')
            self.file.seek(0, os.SEEK_END)
            if not self.file.tell():
                self.file.write(b'\0')
                self.file.flush()
            self.file.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.owned = True
            self.file.seek(1)
            self.file.truncate()
            self.file.write(json.dumps({'pid': os.getpid(), 'nonce': self.nonce}).encode())
            self.file.flush()
            return self
        except (OSError, RuntimeError):
            if self.file is not None:
                self.file.close()
                self.file = None
            self.owned = False
            with _RUN_LOCK_GUARD:
                _RUN_LOCK_PATHS.discard(self.key)
            raise RuntimeError('已有运行正在处理该账号，或运行锁不可用') from None

    def __exit__(self, exc_type, exc, tb):
        """释放操作系统占用并关闭文件，清理当前进程的锁登记。"""
        if self.file is not None:
            try:
                if self.owned:
                    self.file.seek(0)
                    if os.name == 'nt':
                        import msvcrt
                        msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
            finally:
                self.file.close()
                self.file = None
                self.owned = False
                with _RUN_LOCK_GUARD:
                    _RUN_LOCK_PATHS.discard(self.key)


# ============================================================================
# 11 · 统一请求、重试与签名刷新
# ============================================================================

def _request(method, url, headers=None, json=None, write=False, timeout=None,
             params=None, return_response=False, refresh=True):
    """统一发送当前账号的 HTTP 请求并规范异常结果。

    活动请求在发送时刷新签名和身份字段；只读查询允许有限重试。
    写请求不自动重放，无法确认结果时保留待确认标记。
    非账号请求使用临时 Session，结束时关闭连接。
    """
    if _STOP_EVENT.is_set():
        raise InterruptedError('运行已中止')
    method = method.upper()
    ctx = current_context()
    session = ctx.session if ctx is not None else requests.Session()
    if ctx is None:
        session.trust_env = CYY_TRUST_ENV
    activity_request = urlsplit(url).hostname == urlsplit(CYY_API_BASE).hostname
    attempts = 1 if write or method not in ('GET', 'HEAD') else CYY_QUERY_RETRIES + 1
    auth_refreshed = False
    try:
        for attempt in range(attempts):
            request_headers = requests.structures.CaseInsensitiveDict(headers or {})
            if activity_request:
                if ctx is not None and ctx.access_token and 'Access-Token' in request_headers:
                    for key in ('Access-Token', 'Access-User-Id', 'Access-Api-Dt'):
                        if key in ctx.headers:
                            request_headers[key] = ctx.headers[key]
                request_headers['Access-Api-Signature'] = make_signature()
            try:
                response = session.request(method, url, headers=request_headers,
                                           json=json, params=params, timeout=timeout or REQUEST_TIMEOUT,
                                           proxies=ctx.proxies if ctx is not None else _px(),
                                           allow_redirects=return_response)
                status = response.status_code
                if status >= 300:
                    result = {'code': -1, 'msg': f'HTTP {status}', '_http_status': status,
                              '_transport_error': f'HTTP {status}', '_uncertain': bool(write)}
                    if not write and status in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
                        retry_after = response.headers.get('Retry-After', '')
                        try:
                            wait = min(max(float(retry_after), 0), 30)
                        except (ValueError, TypeError):
                            wait = min(2 ** attempt + random.random(), 10)
                        sleep(wait)
                        continue
                    return result
                if return_response:
                    return response
                try:
                    result = response.json()
                except (ValueError, TypeError):
                    return {'code': -1, 'msg': '响应不是有效 JSON', '_transport_error': '响应解析失败',
                            '_http_status': status, '_uncertain': bool(write)}
                if not isinstance(result, dict):
                    return {'code': -1, 'msg': '响应必须是 JSON 对象', '_transport_error': '响应结构异常',
                            '_http_status': status, '_uncertain': bool(write)}
                result = dict(result)
                result['_http_status'] = status
                configured_expired = {x.strip() for x in os.getenv('CYY_AUTH_EXPIRED_CODES', '').split(',') if x.strip()}
                if (not write and refresh and not auth_refreshed and ctx is not None
                        and url != APPUSER_INIT_URL and str(result.get('code')) in configured_expired):
                    auth_refreshed = True
                    refresh_identity(ctx)
                    return _request(method, url, headers=request_headers, json=json, write=False,
                                    timeout=timeout, params=params, return_response=return_response, refresh=False)
                for key in ('access_token', 'token', 'tokenid'):
                    register_secret(safe_data(result).get(key))
                return result
            except requests.RequestException as exc:
                if not write and attempt + 1 < attempts:
                    sleep(min(2 ** attempt + random.random(), 10))
                    continue
                return {'code': -1, 'msg': f'{type(exc).__name__}：请求未得到确定响应',
                        '_transport_error': type(exc).__name__, '_uncertain': bool(write)}
        return {'code': -1, 'msg': '查询重试次数已用完', '_transport_error': '重试耗尽', '_uncertain': bool(write)}
    finally:
        if ctx is None:
            session.close()


def api_get(account, url, headers):
    """校验请求账号与当前上下文一致，再发送只读查询。"""
    ctx = current_context()
    if ctx is not None and str(account) != ctx.account:
        raise RuntimeError('请求账号与当前上下文不一致')
    return _request('GET', url, headers=headers)


def api_post(account, url, headers, payload):
    """校验请求账号与当前上下文一致，再提交一次写请求。"""
    ctx = current_context()
    if ctx is not None and str(account) != ctx.account:
        raise RuntimeError('请求账号与当前上下文不一致')
    return _request('POST', url, headers=headers, json=payload, write=True)


# ============================================================================
# 12 · 登录认证、验证凭证与阅读等待
# ============================================================================

def login_by_password(account, password):
    """加密提交手机号与密码，取得 App token 和登录资料。

    缺少加密依赖、登录失败或响应无有效 token 时返回明确失败信息。
    """
    if not HAS_CRYPTO:
        return None, {'code': -1, 'msg': '缺少登录依赖 pycryptodome'}
    register_secret(password)
    tc = TransCode()
    body = {'mobile': account, 'state': 2, 'site_code': '0' * 32, 'code': '', 'password': password,
            'channel_sources': 'Default', 'device_num': _gen_device_num(),
            'device_no': _gen_device_num(), 'imei_no': '', 'mac_no': _gen_mac_no()}
    result = _request('POST', LOGIN_URL, headers={'content-type': 'application/json; charset=utf-8',
                       'user-agent': 'okhttp/3.12.13', **tc.headers()},
                      json={'tm_encrypt_data': tc.encrypt(body)}, write=True)
    if str(result.get('tmencrypt')) == '1' and result.get('data'):
        try:
            result['data'] = tc.decrypt(result['data'])
        except (ValueError, TypeError, KeyError):
            return None, {'code': -1, 'msg': '登录响应解密失败'}
    if not api_ok(result, app=True):
        return None, result
    data = safe_data(result)
    token = extract_token(data) or extract_token(result)
    if not token:
        return None, {'code': -1, 'msg': '登录响应没有有效 token'}
    register_secret(token)
    return token, data


def fetch_device_dt(account):
    """初始化设备身份，并按现有协议提取 Access-Api-Dt。"""
    device_id = str(int(time.time() * 1000)) + str(random.randint(10 ** 8, 10 ** 9 - 1))
    result = api_get(account, DEVICE_DT_URL, {'Access-T-Id': CYY_T_ID, 'Access-T-Id-In': CYY_T_ID,
                     'Access-Api-Unique-Token': '1', 'Access-Api-Dt': device_id, 'User-Agent': CYY_USER_AGENT})
    if not api_ok(result):
        raise RuntimeError('设备身份初始化失败：' + api_message(result))
    value = result.get('data')
    if not isinstance(value, str) or len(value) < 68:
        raise RuntimeError('设备身份响应结构异常')
    token = value[32:68]
    register_secret(token)
    return token


def appuser_init(account, app_user_token):
    """用 App token 兑换活动平台 token 与 user_id。

    请求体按参数排序生成签名，缺少有效用户身份时停止初始化。
    """
    params = {'app_user_token': app_user_token, 'appid': CYY_APP_ID, 'noncestr': guid32(),
              'phone': '', 'portrait_url': '/images/default/head.jpg', 'timestamp': int(time.time()),
              'user_id': 0, 'user_name': '微信用户', 'wx_openid': '', 'wx_unionid': ''}
    params = ksort(params)
    params['signature'] = md5(obj_to_query(params) + '&appkey=' + CYY_APPKEY)
    result = api_post(account, APPUSER_INIT_URL, {'Access-T-Id': CYY_T_ID, 'Access-T-Id-In': CYY_T_ID,
                     'Access-Api-Unique-Token': '1', 'Access-Wxclient-Type': 'wx_app',
                     'Content-Type': 'application/json', 'User-Agent': CYY_USER_AGENT,
                     'Origin': CYY_H5_DOMAIN, 'Referer': CYY_H5_DOMAIN + '/'}, params)
    if not api_ok(result):
        raise RuntimeError('活动身份初始化失败：' + api_message(result))
    data = safe_data(result)
    token = data.get('access_token')
    user_id = (data.get('data') or {}).get('user_id') if isinstance(data.get('data'), dict) else None
    if not token or not user_id:
        raise RuntimeError('活动身份响应缺少 token 或 user_id')
    register_secret(token)
    return str(token), int(user_id)


def refresh_identity(ctx):
    """刷新当前账号的活动身份，并清空旧验证状态。

    刷新后若 user_id 发生变化则停止，防止上下文身份不一致。
    """
    token, user_id = appuser_init(ctx.account, ctx.app_token)
    if ctx.user_id and str(user_id) != str(ctx.user_id):
        raise RuntimeError('身份刷新返回了不同用户，已停止该账号')
    ctx.access_token, ctx.user_id = token, user_id
    ctx.auth_generation += 1
    ctx.verification_token = ''
    ctx.headers = iyunxh_headers(token, user_id, ctx.device_token)
    register_secret(token)


class VerificationBlocked(RuntimeError):
    """表示当前业务缺少可用验证条件或服务端未确认验证通过。"""
    pass


def get_verification(ctx, purpose, task_id=''):
    """取得当前账号、当前业务使用的验证凭证。

    人工配置优先，并按账号和业务日期持久化使用指纹；未配置时使用既有适配器。
    无需验证的抽奖可以返回空值；人工凭证的有效性仍由服务端校验。
    """
    values = ctx.verification_tokens
    key = f'{purpose}:{task_id}' if task_id else purpose
    value = values.get(key) or values.get(purpose)
    if value:
        fingerprint = hashlib.sha256(str(value).encode()).hexdigest()
        consumed = ctx.store.get(ctx, 'verification', fingerprint, activity='verification')
        if fingerprint in ctx.used_verification_tokens or consumed is not None:
            raise VerificationBlocked('提供的验证凭证已经使用，请完成本次独立验证')
        ctx.used_verification_tokens.add(fingerprint)
        ctx.store.put(ctx, 'verification', fingerprint, 'USED', {'purpose': purpose}, activity='verification')
        register_secret(value)
        return str(value)
    if purpose == 'lottery':
        return ''
    if not HAS_CRYPTO or not HAS_PIL:
        raise VerificationBlocked('当前验证能力不可用，需要依赖或有效的人工验证凭证')
    try:
        token = solve_captcha(ctx.account, ctx.headers)
    except InterruptedError:
        raise
    except Exception as exc:
        raise VerificationBlocked(redact(str(exc))) from None
    if not token:
        raise VerificationBlocked('服务端未确认验证通过')
    register_secret(token)
    ctx.verification_token = token
    return token


def _download_captcha_image(url):
    """通过当前账号的统一请求层下载验证图片，并检查结果与大小。"""
    response = _request('GET', url, return_response=True)
    if isinstance(response, dict):
        raise VerificationBlocked('验证码图片下载失败：' + api_message(response))
    if len(response.content) > 5 * 1024 * 1024:
        raise VerificationBlocked('验证码图片超过允许大小')
    return response.content


def parse_rule(rule):
    """兼容字典或 JSON 任务规则，提取文章地址、文章 ID、标题与动作。"""
    try:
        rule = rule if isinstance(rule, dict) else json.loads(rule or '{}')
    except (ValueError, TypeError):
        return {}
    if not isinstance(rule, dict):
        return {}
    news_url = str(rule.get('news_id') or '').strip()
    match = re.search(r'ArticleDetail/?(\d+)', news_url)
    content = rule.get('content_info') if isinstance(rule.get('content_info'), dict) else {}
    return {'news_url': news_url, 'article_id': int(match.group(1)) if match else 0,
            'title': content.get('title') or '', 'action': rule.get('action') or ''}


def simulate_read(rule, app_user_token, member_id, read_seconds=0):
    """请求文章 HTML，并用单调时钟等待配置的阅读时长。

    返回页面请求情况和实际等待秒数，不执行页面 JavaScript。
    等待结束仅表示该步骤完成，任务是否完成仍以服务端复核为准。
    """
    info = parse_rule(rule)
    seconds = read_seconds or get_read_seconds()
    parsed_rule = rule if isinstance(rule, dict) else {}
    try:
        required = int(parsed_rule.get('time_limit') or 0)
        if required > 0:
            seconds = max(seconds, required)
    except (TypeError, ValueError):
        pass
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or not 0 < seconds <= 86400:
        raise ValueError('阅读等待时间必须在 1 秒到 24 小时之间')
    start = time.monotonic()
    requested = False
    url = info.get('news_url') or ''
    if urlsplit(url).scheme in ('http', 'https'):
        response = _request('GET', url.split('#', 1)[0], headers={'User-Agent': CYY_APP_USER_AGENT},
                            timeout=REQUEST_TIMEOUT, return_response=True)
        requested = not isinstance(response, dict)
    log_event('tasks', f'阅读等待 {seconds} 秒，完成状态将在提交后查询确认', status='WAITING')
    deadline = start + seconds
    while time.monotonic() < deadline:
        sleep(min(10, max(0, deadline - time.monotonic())))
    return {'elapsed': time.monotonic() - start, 'page_requested': requested}


def lottery_sub(account, headers, afs_tokenid=''):
    """使用当前账号的身份和本次验证凭证提交一次抽奖。"""
    uid = str(headers.get('Access-User-Id') or '')
    device_token = 'cyy' + hashlib.md5(('lottery_device_' + uid).encode()).hexdigest()
    return api_post(account, LOTTERY_SUB_URL, headers, {'id': CYY_LOTTERY_ID, 'verif_uuid': '',
                    'verif_code': '', 'afs_tokenid': afs_tokenid, 'collect_info': '',
                    'longitude': 0, 'latitude': 0, 'device_token': device_token})


# 业务处理约定：状态记录仅保存操作证据，不保存密码或会话凭证。
# 未确认的写请求先查询服务端状态，不在恢复时自动重放。


# 查询兑现档位的静态 JSON。
WITHDRAW_PACKAGE_URL = (
    f"{CYY_API_BASE}/api/static_3/aosbasemodule/_withdrawal_package_show/{CYY_WITHDRAW_ID}.json"
)
WITHDRAW_SUB_URL = f"{CYY_API_BASE}/api/aosbasemodule/withdrawal_sub"           # 提交兑现申请。


# ============================================================================
# 13 · 业务状态复核与任务执行
# ============================================================================

def _biz_data(response):
    """提取业务响应中的字典型 data。"""
    data = response.get("data") if isinstance(response, dict) else None
    return data if isinstance(data, dict) else {}


def _biz_list(response):
    """兼容 data 列表或 list/items 字段，提取业务列表。"""
    data = response.get("data") if isinstance(response, dict) else None
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for name in ("list", "items"):
            if isinstance(data.get(name), list):
                return data[name]
    return None


def _biz_int(value):
    """解析非负整数业务值，拒绝布尔值、非有限数值与小数。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
        if number.is_finite() and number >= 0 and number == number.to_integral_value():
            return int(number)
    except Exception:
        pass
    return None


def _biz_true(value):
    """按既有业务字段规则识别布尔值或 1/true 文本。"""
    return value is True or (not isinstance(value, bool) and str(value).lower() in ("1", "true"))


def _biz_uncertain(response):
    """判断响应是否存在传输异常或结果不确定标记。"""
    if not isinstance(response, dict):
        return True
    return bool(response.get("_uncertain") or response.get("_transport_error"))


def _biz_block_message(exc):
    """将验证受阻异常转换为可展示的脱敏说明。"""
    return api_message({"msg": str(exc), "code": "verification_required"})


def _biz_reward(data, option=None):
    """优先读取明确的奖励数值字段，再兼容解析奖品标题。

    没有奖励证据时返回 None，避免将未知奖励统计为零。
    """
    data = data if isinstance(data, dict) else {}
    option = option if isinstance(option, dict) else {}
    for payload in (data, option):
        for field in ("reward_gold", "gold"):
            if field in payload:
                value = _biz_int(payload[field])
                if value is not None:
                    return value, field
    for payload in (option, data):
        for field in ("goods_title", "title"):
            title = str(payload.get(field) or "")
            match = re.search(r"金币[:：]?\s*(\d+)", title)
            if match:
                return int(match.group(1)), field
    return None, None


def _biz_elapsed(reading):
    """校验阅读等待证据，拒绝布尔值、负数、NaN 和无穷大时长。"""
    if not isinstance(reading, dict) or isinstance(reading.get("elapsed"), bool):
        return None
    try:
        elapsed = float(reading.get("elapsed"))
        if 0 <= elapsed < float("inf"):
            return elapsed
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _biz_call(function, *args):
    """规范业务调用返回值并隐藏异常中的敏感信息；中断异常继续向上抛出。"""
    try:
        response = function(*args)
        if isinstance(response, dict):
            return response
        return {"code": -1, "msg": "接口响应结构异常", "_uncertain": True}
    except InterruptedError:
        raise
    except Exception as exc:
        # 异常文本可能含签名 URL 或凭证，仅记录异常类型。
        return {"code": -1, "msg": type(exc).__name__, "_transport_error": True,
                "_uncertain": True}


def _biz_put(ctx, kind, key, status, data, activity):
    """统一写入当前账号、当前活动的业务状态与证据。"""
    ctx.store.put(ctx, kind, str(key), status, dict(data), activity=str(activity))


def _biz_write(ctx, kind, key, activity, data, phase, function, *args):
    """在提交写请求前，先持久化待确认状态和操作阶段。

    即使进程在请求期间中断，恢复时也能先核实原操作，避免直接重复提交。
    """
    pending = dict(data)
    pending.update({"phase": phase, "write_started": True})
    # 先保存待确认状态，再发送写请求；进程中断后仍可复核。
    _biz_put(ctx, kind, key, "UNKNOWN", pending, activity)
    return _biz_call(function, *args), pending


def get_task_list(account, headers, module_id, activity_id):
    """分页获取任务并按 ID 去重，限制查询页数。

    重复页面、列表结构异常或总数矛盾会明确标记，不能把截断列表当作完整结果。
    """
    page_size = max(1, min(int(CYY_PAGE_SIZE), 100))
    max_pages = max(1, min(int(CYY_MAX_PAGES), 100))
    tasks, seen = [], set()
    for page in range(max_pages):
        url = TASK_LIST_URL + "?" + urlencode({
            "offset": page * page_size, "count": page_size,
            "module_id": module_id, "activity_id": activity_id,
        })
        response = _biz_call(api_get, account, url, headers)
        if not api_ok(response):
            response = dict(response)
            response["_partial_data"] = tasks
            return response
        batch = _biz_list(response)
        if batch is None or any(not isinstance(item, dict) for item in batch):
            return {"code": -1, "msg": "任务列表结构异常", "_partial_data": tasks}
        added = 0
        for item in batch:
            task_id = item.get("id")
            if task_id is None or isinstance(task_id, bool) or not str(task_id).strip():
                return {"code": -1, "msg": "任务缺少有效 ID", "_partial_data": tasks}
            identity = str(task_id)
            if identity not in seen:
                seen.add(identity)
                tasks.append(item)
                added += 1
        total = _biz_int(_biz_data(response).get("total"))
        if total is None:
            total = _biz_int(response.get("total"))
        if total is not None and total < len(tasks):
            return {"code": 0, "data": tasks, "_pagination_complete": False,
                    "msg": "任务总数与返回列表不一致，未判定全部取完", "_pages": page + 1}
        if not batch or (total is not None and len(tasks) == total) or len(batch) < page_size:
            return {"code": 0, "data": tasks, "_pagination_complete": True,
                    "_pages": page + 1}
        if not added:
            return {"code": 0, "data": tasks, "_pagination_complete": False,
                    "msg": "服务器重复返回同一页，已停止翻页", "_pages": page + 1}
    return {"code": 0, "data": tasks, "_pagination_complete": False,
            "msg": "已达到分页上限，列表可能不完整", "_pages": max_pages}


def get_gold(account, headers):
    """返回已确认的非负金币余额；查询失败或字段异常时返回 None。"""
    response = _biz_call(get_user_info, account, headers)
    if not api_ok(response):
        return None
    return _biz_int(_biz_data(response).get("gold"))


def _signin_snapshot(response):
    """保存签到查询或提交响应的业务字段快照。

    保留原脚本关注的 gold、times、day_remain 等数值以及明确状态；字段缺失与零值分开记录。
    仅保存受限字段名称和业务白名单，不复制原始响应或密码、token 等凭证值。
    """
    response = response if isinstance(response, dict) else {}
    raw_data = response.get("data")
    data = raw_data if isinstance(raw_data, dict) else {}
    code = response.get("code")
    raw_message = response.get("msg") or response.get("message")
    message = (api_message(response) if raw_message is None or isinstance(raw_message, (str, int, float, bool))
               else "响应消息格式异常")
    snapshot = {"code": redact(str(code))[:40] if isinstance(code, (str, int)) else None,
                "message": message,
                "data_type": "missing" if "data" not in response else type(raw_data).__name__,
                "data_fields": sorted(name for name in data
                                      if isinstance(name, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name))[:40]}
    # 只保留原脚本关心的业务数值与明确状态，绝不复制原始响应或凭证。
    for name in ("gold", "times", "day_remain", "show_remain", "day_times", "total_times"):
        if name in data:
            snapshot[name] = _biz_int(data[name])
    for name in ("is_signin", "is_signed", "has_signin", "signed"):
        if name in data:
            value = str(data[name]).strip().lower()
            snapshot[name] = True if value in ("1", "true") else False if value in ("0", "false") else None
    return snapshot


def _signin_state(response):
    """优先解析明确的签到标记；冲突或无效时返回 None。

    对已通过实际日志与 App 核对的活动 10609053，且同时返回 all_remain/day_remain 时，
    日计数 0 表示未签、1 表示已签。此规则不应用于其他活动或单独的配额字段。
    """
    if not api_ok(response) or _biz_uncertain(response):
        return None
    data = _biz_data(response)
    states = set()
    for name in ("is_signin", "is_signed", "has_signin", "signed"):
        if name not in data:
            continue
        value = str(data[name]).strip().lower()
        if value in ("1", "true"):
            states.add(True)
        elif value in ("0", "false"):
            states.add(False)
        else:
            return None
    if states:
        return states.pop() if len(states) == 1 else None
    # 实际日志与 App 已核对：本期 user_times 的日计数在签到后由 0 变为 1。
    # 仅匹配已验证的活动与响应结构，其他活动的同名配额字段不套用此含义。
    if str(CYY_SIGN_ACTIVITY_ID) == "10609053" and "all_remain" in data and "day_remain" in data:
        daily_count = _biz_int(data["day_remain"])
        if daily_count in (0, 1):
            return daily_count == 1
    return None


def _signin_ack(response):
    """解析签到提交接口的明确完成回执，返回证明来源。

    仅接受明确签到标记或完整的肯定签到消息；1007 和已签到子串不单独证明成功。
    无效或矛盾的状态字段不能被肯定消息覆盖，通用受理和奖励字段也不单独证明完成。
    """
    if not isinstance(response, dict) or _biz_uncertain(response):
        return None
    state = _signin_state(response)
    if state is True:
        return "submit_signed_flag"
    if state is False:
        return None
    if any(name in _biz_data(response) for name in ("is_signin", "is_signed", "has_signin", "signed")):
        # 出现无效或矛盾的状态字段时，不用肯定消息覆盖这些疑点。
        return None
    message = api_message(response).strip(" \t\r\n!！。.")
    if re.fullmatch(
        r"(?:您)?(?:(?:今日|今天)(?:已(?:经)?签到|签到已完成)|已(?:经)?签到)"
        r"(?:[，,；;]\s*(?:请勿重复签到|明天再来))?", message,
    ):
        return "already_signed_message"
    if api_ok(response) and re.fullmatch(
        r"(?:今日|今天)?签到成功"
        r"(?:[，,；;]\s*(?:金币\s*\+\s*\d+|获得\s*\d+\s*金币))?", message,
    ):
        return "submit_success_message"
    return None


def _signin_legacy_success(previous):
    """识别旧版仅以零配额推断成功的缓存记录。

    严格限制旧证据字段，不把带真实写入标记或新证明的记录当作可重试记录。
    """
    if not previous or previous.get("status") != "SUCCESS":
        return False
    data = previous.get("data")
    return (isinstance(data, dict) and data.get("confirmed") is True
            and _biz_int(data.get("day_remain")) == 0
            and set(data) <= {"confirmed", "day_remain", "recovered"})


def _confirm_signin(ctx):
    """在有限次数内查询明确签到标记或本期已验证的日计数，返回结果及最后一次响应。

    日计数为零不会被判为已签，其他活动的配额字段也不自动确认完成。
    """
    last = None
    for attempt in range(max(1, min(int(CYY_CONFIRM_ATTEMPTS), 10))):
        if attempt:
            sleep(CYY_CONFIRM_GAP)
        last = _biz_call(signin_times, ctx.account, ctx.headers)
        if _signin_state(last) is True:
            return True, last
    return False, last


# ── 签到与当日状态确认 ────────────────────────────────────

def do_signin(ctx):
    """执行一次签到或复核当天已有记录，并保留真实写入证据。

    合法查询仅提供配额时允许提交；旧版零配额误判缓存不再阻止签到。
    真实待确认写入先复核，缺少完成证据时不重发；结果附活动和脱敏服务器原因。
    """
    if CYY_NO_SIGNIN:
        return StepResult("SKIPPED", "已配置跳过签到")
    activity, key = str(CYY_SIGN_ACTIVITY_ID), str(ctx.business_date)
    previous = ctx.store.get(ctx, "signin", key, activity=activity)
    evidence = dict(previous.get("data") or {}) if previous else {}
    evidence["activity_id"] = activity
    before = _biz_call(signin_times, ctx.account, ctx.headers)
    evidence["before_query"] = _signin_snapshot(before)
    state = _signin_state(before)
    if state is True:
        proof = ("query_signed_flag" if any(name in _biz_data(before) for name in
                 ("is_signin", "is_signed", "has_signin", "signed")) else "query_daily_count")
        evidence.update({"confirmed": True, "proof": proof, "after_signed": True,
                         "day_remain": _biz_data(before).get("day_remain")})
        evidence.pop("query_error", None)
        evidence.pop("after_query", None)
        if previous and previous.get("status") == "UNKNOWN":
            evidence["recovered"] = True
        _biz_put(ctx, "signin", key, "SUCCESS", evidence, activity)
        return StepResult("SUCCESS", "服务端查询确认今日已签到，未重复提交", evidence)
    legacy_success = _signin_legacy_success(previous)
    if previous and previous.get("status") in ("UNKNOWN", "SUCCESS") and not legacy_success:
        confirmed, checked = _confirm_signin(ctx)
        evidence["after_query"] = _signin_snapshot(checked)
        if confirmed:
            proof = ("query_signed_flag" if any(name in _biz_data(checked) for name in
                     ("is_signin", "is_signed", "has_signin", "signed")) else "query_daily_count")
            evidence.update({"confirmed": True, "recovered": True,
                             "proof": proof, "after_signed": True,
                             "day_remain": _biz_data(checked).get("day_remain")})
            evidence.pop("query_error", None)
            _biz_put(ctx, "signin", key, "SUCCESS", evidence, activity)
            return StepResult("SUCCESS", "已复核签到状态，未重复提交", evidence)
        evidence.update({"confirmed": False, "query_error": api_message(checked)})
        _biz_put(ctx, "signin", key, "UNKNOWN", evidence, activity)
        return StepResult("UNKNOWN", f"此前签到结果尚未确认，未重复提交（活动 {activity}）", evidence)
    if (not api_ok(before) or _biz_uncertain(before)
            or not isinstance(before.get("data"), dict)):
        evidence.update({"confirmed": False, "query_error": api_message(before)})
        return StepResult("UNKNOWN", f"签到查询失败，未提交（活动 {activity}）：{api_message(before)}",
                          evidence)
    # 仅兼容旧版配额误判记录；真实的待确认写请求仍禁止自动重发。
    pending = {"activity_id": activity, "before_remain": _biz_data(before).get("day_remain"),
               "before_query": evidence["before_query"]}
    if legacy_success:
        pending["legacy_quota_success_ignored"] = True
    response, evidence = _biz_write(
        ctx, "signin", key, activity, pending, "signin_sub",
        signin, ctx.account, ctx.headers,
    )
    acknowledgment = _signin_ack(response)
    evidence.update({"server_code": str(response.get("code")),
                     "server_message": api_message(response),
                     "response_accepted": api_ok(response) and not _biz_uncertain(response),
                     "submit_response": _signin_snapshot(response)})
    # 确认查询可能被中断，先保存已收到的业务回执，便于下次只读复核。
    _biz_put(ctx, "signin", key, "UNKNOWN", evidence, activity)
    confirmed, checked = _confirm_signin(ctx)
    evidence["after_query"] = _signin_snapshot(checked)
    checked_state = _signin_state(checked)
    query_conflict = (checked_state is False or (api_ok(checked) and not _biz_uncertain(checked)
                      and checked_state is not True
                      and any(name in _biz_data(checked) for name in
                              ("is_signin", "is_signed", "has_signin", "signed"))))
    if confirmed or (acknowledgment and not query_conflict):
        reported_gold, reward_source = _biz_reward(_biz_data(response))
        proof = ("query_signed_flag" if any(name in _biz_data(checked) for name in
                 ("is_signin", "is_signed", "has_signin", "signed")) else "query_daily_count")
        evidence.update({"confirmed": True,
                         "proof": proof if confirmed else acknowledgment, "after_signed": checked_state,
                         "day_remain": _biz_data(checked).get("day_remain"),
                         "reported_gold": reported_gold, "reward_source": reward_source})
        evidence.pop("query_error", None)
        _biz_put(ctx, "signin", key, "SUCCESS", evidence, activity)
        message = "服务端查询确认今日已签到" if confirmed else "签到接口明确确认已签到"
        return StepResult("SUCCESS", message, evidence)
    status = "UNKNOWN" if api_ok(response) or _biz_uncertain(response) or acknowledgment else "FAILED"
    evidence["confirmed"] = False
    evidence["after_signed"] = checked_state
    _biz_put(ctx, "signin", key, status, evidence, activity)
    if status == "UNKNOWN":
        message = f"签到已提交但未确认完成，未自动重发（活动 {activity}）：{api_message(response)}"
    else:
        message = f"签到失败（活动 {activity}，code={response.get('code')}）：{api_message(response)}"
    return StepResult(status, message, evidence)


# ── 阅读任务与逐项完成复核 ────────────────────────────────────

def _task_completed(task):
    """根据服务器返回的 user_done 字段判断任务完成状态。"""
    return _biz_true(task.get("user_done"))


def _confirm_task(ctx, module_id, option_id, task_id):
    """按指定任务 ID 查询完成状态，避免只凭活动总数判断成功。"""
    last_task, last_response = None, None
    for attempt in range(max(1, min(int(CYY_CONFIRM_ATTEMPTS), 10))):
        if attempt:
            sleep(CYY_CONFIRM_GAP)
        last_response = get_task_list(ctx.account, ctx.headers, module_id, option_id)
        if not api_ok(last_response):
            continue
        for task in _biz_list(last_response) or []:
            if str(task.get("id")) == str(task_id):
                last_task = task
                if _task_completed(task):
                    return True, last_task, last_response
                break
    return False, last_task, last_response


def _task_result(ctx, task, module_id, option_id):
    """推进或恢复单个阅读任务，并保存各阶段证据。

    创建记录、足迹上报、等待、阅读上报、验证和完成提交分别处理。
    未知写入先复核，只有服务器确认该任务完成才返回成功。
    """
    task_id, activity = str(task["id"]), str(option_id)
    previous = ctx.store.get(ctx, "task", task_id, activity=activity)
    evidence = dict(previous.get("data") or {}) if previous else {}
    evidence.update({"task_id": task_id, "option_id": activity})
    if _task_completed(task):
        evidence["confirmed"] = True
        _biz_put(ctx, "task", task_id, "SUCCESS", evidence, activity)
        return StepResult("SUCCESS", "任务已由服务器确认完成", evidence)
    if previous and previous.get("status") in ("UNKNOWN", "SUCCESS"):
        confirmed, checked_task, _ = _confirm_task(ctx, module_id, option_id, task_id)
        if confirmed:
            evidence.update({"confirmed": True, "recovered": True})
            _biz_put(ctx, "task", task_id, "SUCCESS", evidence, activity)
            return StepResult("SUCCESS", "已复核任务完成，未重复提交", evidence)
        # 只读查询明确返回任务记录时，才能恢复此前未确认的创建操作。
        recovered_record = (checked_task or {}).get("task_record_id")
        if evidence.get("phase") == "task_create" and recovered_record:
            evidence["record_id"] = str(recovered_record)
            _biz_put(ctx, "task", task_id, "CREATED", evidence, activity)
        else:
            return StepResult("UNKNOWN", "此前写入结果未确认，已复核并停止重复提交", evidence)
    rule = task.get("rule") or {}
    try:
        rule = rule if isinstance(rule, dict) else json.loads(rule)
    except Exception:
        return StepResult("FAILED", "任务规则不是有效 JSON", evidence)
    if not isinstance(rule, dict):
        return StepResult("FAILED", "任务规则结构异常", evidence)
    info = parse_rule(rule)
    if not info.get("article_id"):
        return StepResult("BLOCKED", "未找到可验证的文章 ID，未提交阅读任务", evidence)
    record_id = evidence.get("record_id")
    if not record_id:
        created, evidence = _biz_write(
            ctx, "task", task_id, activity, evidence, "task_create",
            task_create, ctx.account, ctx.headers, task_id,
        )
        record_id = _biz_data(created).get("task_record_id") if api_ok(created) else None
        if not record_id:
            # 接口返回成功但没有任务记录时，仍属待确认，不能统计为完成。
            status = "UNKNOWN" if api_ok(created) or _biz_uncertain(created) else "FAILED"
            _biz_put(ctx, "task", task_id, status, evidence, activity)
            return StepResult(status, "任务创建未取得有效记录，未计为完成", evidence)
        evidence["record_id"] = str(record_id)
        _biz_put(ctx, "task", task_id, "CREATED", evidence, activity)
    if not evidence.get("footprint_reported"):
        footprint, evidence = _biz_write(
            ctx, "task", task_id, activity, evidence, "footprint",
            add_foot_print, ctx.account, ctx.app_token, ctx.member_id,
            info["article_id"], info.get("title") or task.get("title") or "",
            info.get("news_url") or "",
        )
        if not api_ok(footprint, app=True):
            status = "UNKNOWN" if _biz_uncertain(footprint) else "FAILED"
            _biz_put(ctx, "task", task_id, status, evidence, activity)
            return StepResult(status, "阅读足迹未确认：" + api_message(footprint), evidence)
        evidence["footprint_reported"] = True
        _biz_put(ctx, "task", task_id, "FOOTPRINTED", evidence, activity)
    if not evidence.get("read_reported"):
        seconds = get_read_seconds()
        rule_seconds = _biz_int(rule.get("time_limit"))
        if rule_seconds is not None:
            seconds = max(seconds, rule_seconds)
        try:
            reading = simulate_read(rule, ctx.app_token, ctx.member_id, seconds)
        except InterruptedError:
            raise
        except Exception as exc:
            return StepResult("BLOCKED", "阅读等待中断：" + type(exc).__name__, evidence)
        elapsed = _biz_elapsed(reading)
        if (elapsed is None or not _biz_true(reading.get("page_requested"))
                or elapsed + 0.05 < seconds):
            _biz_put(ctx, "task", task_id, "READ_INTERRUPTED", evidence, activity)
            return StepResult("BLOCKED", "文章请求或等待未完成，未上报完成", evidence)
        evidence["read_elapsed"] = round(elapsed, 2)
        reported, evidence = _biz_write(
            ctx, "task", task_id, activity, evidence, "reading_report",
            complete_reading, ctx.account, ctx.app_token, ctx.member_id, info["article_id"],
        )
        if not api_ok(reported, app=True):
            status = "UNKNOWN" if _biz_uncertain(reported) else "FAILED"
            _biz_put(ctx, "task", task_id, status, evidence, activity)
            return StepResult(status, "阅读完成上报未确认：" + api_message(reported), evidence)
        evidence["read_reported"] = True
        _biz_put(ctx, "task", task_id, "READ_REPORTED", evidence, activity)
    try:
        refresh_identity(ctx)
        verification = get_verification(ctx, "task", task_id)
        if not verification:
            raise VerificationBlocked("未取得任务验证凭证")
    except InterruptedError:
        raise
    except VerificationBlocked as exc:
        _biz_put(ctx, "task", task_id, "READ_REPORTED", evidence, activity)
        return StepResult("BLOCKED", _biz_block_message(exc), evidence)
    except Exception as exc:
        _biz_put(ctx, "task", task_id, "READ_REPORTED", evidence, activity)
        return StepResult("FAILED", "任务身份刷新失败：" + type(exc).__name__, evidence)
    response, evidence = _biz_write(
        ctx, "task", task_id, activity, evidence, "task_done",
        task_done, ctx.account, ctx.headers, str(record_id), verification,
    )
    confirmed, _, checked = _confirm_task(ctx, module_id, option_id, task_id)
    if confirmed:
        option = _biz_data(response).get("option") or {}
        reward = str(option.get("goods_title") or "") if isinstance(option, dict) else ""
        reported_gold, reward_source = _biz_reward(_biz_data(response), option)
        evidence.update({"confirmed": True, "reported_reward": reward,
                         "reported_gold": reported_gold, "reward_source": reward_source})
        _biz_put(ctx, "task", task_id, "SUCCESS", evidence, activity)
        return StepResult("SUCCESS", "任务完成已逐项复核", evidence)
    status = "UNKNOWN" if api_ok(response) or _biz_uncertain(response) else "FAILED"
    evidence["response_accepted"] = api_ok(response)
    _biz_put(ctx, "task", task_id, status, evidence, activity)
    message = "任务已提交但服务端尚未确认，不自动重发" if status == "UNKNOWN" else api_message(response)
    if checked and not api_ok(checked):
        evidence["confirmation_error"] = api_message(checked)
    return StepResult(status, message, evidence)


def do_tasks(ctx):
    """遍历有效任务选项，按配置上限处理并汇总逐项结果。

    支持阅读开关、分页去重和指定 option_id；分页不完整会反映在结果中。
    """
    if CYY_NO_TASKS or not CYY_DO_TASKS:
        return StepResult("SKIPPED", "已配置跳过阅读任务")
    response = _biz_call(get_optionp_list, ctx.account, ctx.headers)
    if not api_ok(response):
        return StepResult("FAILED", "获取任务活动失败：" + api_message(response))
    options = _biz_list(response)
    if options is None or any(not isinstance(option, dict) for option in options):
        return StepResult("FAILED", "任务活动列表结构异常")
    wanted = str(globals().get("CYY_OPTION_ID") or "")
    if wanted:
        options = [option for option in options if str(option.get("id")) == wanted]
        if not options:
            return StepResult("FAILED", "配置的 option_id 不在服务器活动列表中，未猜测替代活动")
    if not options:
        return StepResult("SKIPPED", "服务器当前未提供阅读任务活动")
    items, visited, visited_options, attempted, confirmed = [], set(), set(), 0, 0
    limit = max(0, int(CYY_MAX_TASKS))
    limit_reached = False
    for option in options:
        option_id = option.get("id")
        if option_id is None or isinstance(option_id, bool) or not str(option_id).strip():
            items.append(StepResult("FAILED", "活动缺少 option_id"))
            continue
        if str(option_id) in visited_options:
            continue
        visited_options.add(str(option_id))
        module_id = option.get("m_id") or CYY_MODULE_ID
        if module_id is None or isinstance(module_id, bool) or not str(module_id).strip():
            items.append(StepResult("FAILED", "活动缺少有效 module_id"))
            continue
        listed = get_task_list(ctx.account, ctx.headers, module_id, option_id)
        if not api_ok(listed):
            items.append(StepResult("FAILED", "任务列表查询失败：" + api_message(listed)))
            continue
        for task in _biz_list(listed) or []:
            identity = (str(option_id), str(task.get("id")))
            if identity in visited:
                continue
            visited.add(identity)
            completed = _task_completed(task)
            if not completed and limit and attempted >= limit:
                limit_reached = True
                continue
            if not completed:
                attempted += 1
            try:
                result = _task_result(ctx, task, module_id, option_id)
            except InterruptedError:
                raise
            except Exception as exc:
                # 本地步骤异常时保留已持久化的 UNKNOWN，避免恢复后重复提交。
                saved = ctx.store.get(ctx, "task", str(task.get("id")), activity=str(option_id))
                status = "UNKNOWN" if saved and saved.get("status") == "UNKNOWN" else "FAILED"
                result = StepResult(status, "任务处理异常：" + type(exc).__name__,
                                    {"task_id": str(task.get("id")), "option_id": str(option_id)})
            items.append(result)
            if result.status == "SUCCESS":
                confirmed += 1
        if not listed.get("_pagination_complete", False):
            items.append(StepResult("PARTIAL", listed.get("msg") or "任务分页不完整"))
    if limit_reached:
        items.append(StepResult("SKIPPED", "其余未完成任务达到本次数量限制，已跳过"))
    if not items:
        return StepResult("SKIPPED", "服务器当前任务列表为空")
    result = aggregate_steps(items, "阅读任务")
    result.data.update({"attempted": attempted, "confirmed": confirmed,
                        "limit_reached": limit_reached,
                        "items": [{"status": item.status, "message": item.message,
                                   "task_id": item.data.get("task_id"),
                                   "option_id": item.data.get("option_id")} for item in items]})
    return result


# ── 抽奖次数与提交结果复核 ────────────────────────────────────

def _lottery_remaining(ctx):
    """查询抽奖剩余次数，无法确认数值时返回 None。"""
    response = _biz_call(lottery_times, ctx.account, ctx.headers)
    if not api_ok(response):
        return None, response
    data = _biz_data(response)
    value = data.get("show_remain")
    if value is None:
        value = data.get("day_remain")
    return _biz_int(value), response


def _confirm_lottery(ctx, before):
    """在有限次数内等待剩余次数变化，返回最新次数及查询响应。"""
    last_remaining, last_response = None, None
    for attempt in range(max(1, min(int(CYY_CONFIRM_ATTEMPTS), 10))):
        if attempt:
            sleep(CYY_CONFIRM_GAP)
        last_remaining, last_response = _lottery_remaining(ctx)
        if last_remaining is not None and last_remaining != before:
            return last_remaining, last_response
    return last_remaining, last_response


def _sync_lottery_rewards(evidence):
    """重算抽奖记录中的已知奖励和未知奖励次数，保留缺失证据。"""
    known_total, unknown_draws = 0, 0
    for draw in evidence.get("draws") or []:
        amount = _biz_int(draw.get("reported_gold")) if isinstance(draw, dict) else None
        if amount is None:
            unknown_draws += 1
        else:
            known_total += amount
    unknown_draws += max(0, evidence.get("confirmed_draws", 0) - len(evidence.get("draws") or []))
    evidence["known_reported_gold"] = known_total
    evidence["unknown_reward_draws"] = unknown_draws
    evidence["reported_gold"] = None if unknown_draws else known_total


def do_lottery(ctx):
    """按当前账号的剩余次数执行抽奖，并逐次复核扣次。

    未知提交先检查原基线；无法确认时停止重发。
    提交次数按账号和业务日期累计，奖品缺失时仍保留未知状态。
    """
    if CYY_NO_LOTTERY:
        return StepResult("SKIPPED", "已配置跳过抽奖")
    activity, key = str(CYY_LOTTERY_ID), str(ctx.business_date)
    previous = ctx.store.get(ctx, "lottery", key, activity=activity)
    evidence = dict(previous.get("data") or {}) if previous else {}
    evidence.setdefault("confirmed_draws", 0)
    evidence.setdefault("attempts", 0)
    evidence.setdefault("draws", [])
    _sync_lottery_rewards(evidence)
    remaining, query = _lottery_remaining(ctx)
    if remaining is None:
        return StepResult("UNKNOWN", "抽奖剩余次数未知，未提交抽奖",
                          {**evidence, "query_error": api_message(query)})
    if previous and previous.get("status") == "UNKNOWN":
        pending_before = _biz_int(evidence.get("pending_before"))
        if pending_before is None:
            return StepResult("UNKNOWN", "此前抽奖缺少可复核基线，未重复提交", evidence)
        after, _ = _confirm_lottery(ctx, pending_before)
        if after is None or after != pending_before - 1:
            return StepResult("UNKNOWN", "此前抽奖扣次尚未明确确认，未重复提交", evidence)
        evidence["confirmed_draws"] += 1
        evidence["draws"].append({"sequence": evidence.get("pending_sequence"),
                                  "before": pending_before, "after": after,
                                  "prize": "次数已扣减，奖品未知", "reported_gold": None,
                                  "recovered": True})
        _sync_lottery_rewards(evidence)
        evidence.pop("pending_before", None)
        evidence.pop("pending_sequence", None)
        evidence["remaining"] = after
        _biz_put(ctx, "lottery", key, "READY", evidence, activity)
        remaining = after
    if remaining == 0:
        message = "无可用抽奖次数"
        if evidence["confirmed_draws"]:
            message = f"已确认抽奖 {evidence['confirmed_draws']} 次，剩余 0 次"
        return StepResult("SUCCESS" if evidence["confirmed_draws"] else "SKIPPED", message, evidence)
    max_attempts = max(1, min(int(globals().get("CYY_MAX_LOTTERY_ATTEMPTS", 100)), 1000))
    initial_remaining = remaining
    run_draws = 0
    while run_draws < initial_remaining and evidence["attempts"] < max_attempts:
        if run_draws or evidence["attempts"]:
            sleep(CYY_LOTTERY_GAP)
        before, query = _lottery_remaining(ctx)
        if before is None:
            return StepResult("UNKNOWN", "抽奖前次数查询失败，已停止提交", evidence)
        if before == 0:
            evidence["remaining"] = 0
            _biz_put(ctx, "lottery", key, "SUCCESS", evidence, activity)
            return StepResult("SUCCESS", f"已确认抽奖 {evidence['confirmed_draws']} 次，剩余 0 次", evidence)
        if before != remaining:
            return StepResult("UNKNOWN", "抽奖次数发生外部变化，已停止以避免误判", evidence)
        try:
            verification = get_verification(ctx, "lottery", str(evidence["attempts"] + 1))
        except InterruptedError:
            raise
        except VerificationBlocked as exc:
            return StepResult("PARTIAL" if run_draws else "BLOCKED", _biz_block_message(exc), evidence)
        except Exception as exc:
            return StepResult("PARTIAL" if run_draws else "FAILED",
                              "抽奖验证状态异常：" + type(exc).__name__, evidence)
        evidence.update({"pending_before": before,
                         "pending_sequence": evidence["attempts"] + 1,
                         "attempts": evidence["attempts"] + 1})
        response, evidence = _biz_write(
            ctx, "lottery", key, activity, evidence, "lottery_sub",
            lottery_sub, ctx.account, ctx.headers, verification or "",
        )
        after, checked = _confirm_lottery(ctx, before)
        if after != before - 1:
            status = "UNKNOWN"
            if after == before and not api_ok(response) and not _biz_uncertain(response):
                status = "FAILED"
            evidence["remaining"] = after
            evidence["response_accepted"] = api_ok(response)
            _biz_put(ctx, "lottery", key, status, evidence, activity)
            message = "抽奖扣次未确认，已停止且不自动重发" if status == "UNKNOWN" else "抽奖被拒绝且扣次未变化，已停止"
            return StepResult("PARTIAL" if run_draws and status == "FAILED" else status, message, evidence)
        prize_data = _biz_data(response) if api_ok(response) else {}
        prize = str(prize_data.get("goods_title") or prize_data.get("title") or "次数已扣减，奖品未知")
        reported_gold, reward_source = _biz_reward(prize_data)
        evidence["confirmed_draws"] += 1
        evidence["draws"].append({"sequence": evidence["pending_sequence"],
                                  "before": before, "after": after, "prize": prize,
                                  "reported_gold": reported_gold, "reward_source": reward_source})
        _sync_lottery_rewards(evidence)
        evidence.pop("pending_before", None)
        evidence.pop("pending_sequence", None)
        evidence["remaining"] = after
        _biz_put(ctx, "lottery", key, "READY", evidence, activity)
        remaining, run_draws = after, run_draws + 1
    status = "SUCCESS" if remaining == 0 else "PARTIAL"
    _biz_put(ctx, "lottery", key, status, evidence, activity)
    suffix = "" if remaining == 0 else "；达到本日提交上限或本轮基线，已停止"
    return StepResult(status, f"已确认抽奖 {evidence['confirmed_draws']} 次，剩余 {remaining} 次{suffix}", evidence)


# ── 兑现档位与申请状态 ────────────────────────────────────

def get_withdraw_packages(ctx):
    """查询兑现档位，区分接口失败与有效的空列表。

    对 HTTP 成功且缺少业务码的静态列表响应进行兼容规范化。
    """
    response = _biz_call(api_get, ctx.account, WITHDRAW_PACKAGE_URL, ctx.headers)
    http_status = _biz_int(response.get("_http_status"))
    if ("code" not in response and not _biz_uncertain(response)
            and http_status is not None and 200 <= http_status < 300
            and isinstance(response.get("data"), list)):
        response = {**response, "code": 0}
    if api_ok(response) and _biz_list(response) is None:
        return {"code": -1, "msg": "兑现档位响应结构异常"}
    return response


def _pkg_price(package):
    """解析有限的正数档位金额，使用 Decimal 保留精确数值。"""
    try:
        value = Decimal(str(package.get("price")))
        if value.is_finite() and value > 0:
            return value
    except Exception:
        pass
    return Decimal("0")


def do_withdraw(ctx, gold):
    """计算可负担档位，并按开关预览或提交兑现申请。

    余额未知时停止计算；当天已提交或待确认的申请不自动重复提交。
    接口受理仅表示申请已提交，实际到账仍需单独核实。
    """
    activity, key = str(CYY_WITHDRAW_ID), str(ctx.business_date)
    previous = ctx.store.get(ctx, "withdraw", key, activity=activity)
    if previous:
        evidence = dict(previous.get("data") or {})
        if previous.get("status") in ("SUBMITTED", "SUCCESS"):
            return StepResult("SUCCESS", "本日兑现申请已受理，到账尚未核实；未重复提交", evidence)
        if previous.get("status") == "UNKNOWN":
            return StepResult("UNKNOWN", "本日兑现提交结果未知；缺少可靠订单查询，未重复提交", evidence)
        if evidence.get("attempted"):
            return StepResult("FAILED", "本日兑现申请已提交并被拒绝，未再次提交", evidence)
    if gold is None or _biz_int(gold) is None:
        return StepResult("BLOCKED", "金币余额未知，未计算或提交兑现")
    response = get_withdraw_packages(ctx)
    if not api_ok(response):
        return StepResult("FAILED", "兑现档位查询失败：" + api_message(response))
    packages = _biz_list(response) or []
    valid = [package for package in packages if isinstance(package, dict)
             and package.get("id") is not None and _pkg_price(package) > 0]
    if not valid:
        return StepResult("SKIPPED", "服务器未提供有效兑现档位")
    try:
        rate = Decimal(str(CYY_WITHDRAW_RATE))
        if not rate.is_finite() or rate <= 0:
            raise ValueError("invalid rate")
    except Exception:
        return StepResult("BLOCKED", "兑换比例无效，未提交兑现")
    valid.sort(key=_pkg_price, reverse=True)
    affordable = [(package, int((_pkg_price(package) * rate).to_integral_value(rounding=ROUND_CEILING)))
                  for package in valid]
    affordable = [(package, needed) for package, needed in affordable if gold >= needed]
    if not affordable:
        minimum = int((min(_pkg_price(package) for package in valid) * rate).to_integral_value(rounding=ROUND_CEILING))
        return StepResult("SKIPPED", f"金币不足：当前 {gold}，最低档需要 {minimum}",
                          {"gold": gold, "minimum_gold": minimum})
    target, needed = affordable[0]
    price = _pkg_price(target)
    title = str(target.get("title") or f"{price}元")
    evidence = {"package_id": str(target["id"]), "price": str(price),
                "needed_gold": needed, "gold_before": gold,
                "arrival_confirmed": False}
    if not CYY_WITHDRAW:
        return StepResult("SKIPPED", f"可兑 {title}（{needed} 金币）；预览模式未提交", evidence)
    try:
        refresh_identity(ctx)
        verification = get_verification(ctx, "withdraw", str(target["id"]))
        if not verification:
            raise VerificationBlocked("未取得兑现验证凭证")
    except InterruptedError:
        raise
    except VerificationBlocked as exc:
        return StepResult("BLOCKED", _biz_block_message(exc), evidence)
    except Exception as exc:
        return StepResult("FAILED", "兑现身份或验证异常：" + type(exc).__name__, evidence)
    evidence["attempted"] = True
    payload = {"activity_id": activity, "package_id": target["id"],
               "price": str(price), "afs_tokenid": verification}
    response, evidence = _biz_write(
        ctx, "withdraw", key, activity, evidence, "withdrawal_sub",
        api_post, ctx.account, WITHDRAW_SUB_URL, ctx.headers, payload,
    )
    if api_ok(response):
        data = _biz_data(response)
        order_id = data.get("order_id") or data.get("withdrawal_id") or data.get("id")
        if order_id is not None:
            evidence["order_id"] = str(order_id)
        evidence["application_accepted"] = True
        _biz_put(ctx, "withdraw", key, "SUBMITTED", evidence, activity)
        return StepResult("SUCCESS", f"兑现申请已受理：{title}；到账尚未核实", evidence)
    status = "UNKNOWN" if _biz_uncertain(response) else "FAILED"
    _biz_put(ctx, "withdraw", key, status, evidence, activity)
    message = "兑现提交结果未知；本日不会重复提交" if status == "UNKNOWN" else "兑现申请被拒绝：" + api_message(response)
    return StepResult(status, message, evidence)


# ============================================================================
# 14 · 代理服务与节点占用管理
# ============================================================================

_JL_TOKEN_LOCK = threading.RLock()                                              # 保护代理服务登录与凭证缓存。
JL_CACHE = {}                                                                   # 按代理服务账号隔离的登录缓存。
JL_HOST = os.getenv('JL_HOST', 'https://api.jiaolongip.com').rstrip('/')        # 代理服务 API 地址。
# 代理服务请求的公共请求头。
JL_HEAD = {'User-Agent': 'Mozilla/5.0', 'Content-Type': 'application/json',
           'Origin': 'https://jiaolongip.com', 'Referer': 'https://jiaolongip.com/user/sk5/serviceInstance'}


def _service_request(method, url, **kwargs):
    """使用独立 Session 调用代理服务接口，并检查 HTTP 状态。"""
    with requests.Session() as session:
        session.trust_env = CYY_TRUST_ENV
        response = session.request(method, url, timeout=REQUEST_TIMEOUT, **kwargs)
        response.raise_for_status()
        return response.json()


def jl_login(user, password):
    """登录蛟龙服务，按服务账号隔离并缓存 token。"""
    register_secret(password)
    key = hashlib.sha256((user + '\0' + password).encode()).hexdigest()
    with _JL_TOKEN_LOCK:
        if key in JL_CACHE:
            return JL_CACHE[key]
        result = _service_request('POST', JL_HOST + '/api/user/login', headers=JL_HEAD,
                                  json={'username': user, 'password': password})
        token = (safe_data(result).get('userInfo') or {}).get('token')
        if not token:
            raise RuntimeError('代理服务登录失败')
        register_secret(token)
        JL_CACHE[key] = token
        return token


def jl_nodes(token):
    """查询蛟龙服务账号下可用的节点列表。"""
    result = _service_request('GET', JL_HOST + '/api/serviceInstance/index',
                             headers={**JL_HEAD, 'ba-user-token': token}, params={
                                 'page': 1, 'limit': 50, 'sort': 'weigh', 'order': 'asc',
                                 'search': json.dumps({'third_party_id': '', 'end_time_range': [],
                                                      'product_class': 0, 'product_type': 1,
                                                      'group_id': '', 'line': ''})})
    data = result.get('data')
    nodes = data.get('list') if isinstance(data, dict) else data
    return nodes if isinstance(nodes, list) else []


def jl_change_ip(token, user_no):
    """请求代理节点切换出口，返回节点地址及服务端结果。"""
    result = _service_request('POST', JL_HOST + '/api/serviceInstance/batchChangeIp',
                             headers={**JL_HEAD, 'ba-user-token': token}, json={'ids': [user_no]})
    if str(result.get('code')) != '1':
        return None, None, '节点切换失败'
    items = result.get('data') or []
    data = safe_data(items[0]) if items and isinstance(items[0], dict) else {}
    return data.get('ddns'), data.get('adslip'), ''


def _mask_proxy(value):
    """仅展示代理协议、主机和端口，隐藏认证信息。"""
    value = str(value or '').strip()
    normalized = value if '://' in value else 'http://' + value
    try:
        parsed = urlsplit(normalized)
        port = f':{parsed.port}' if parsed.port else ''
        return f'{parsed.scheme}://***@{parsed.hostname or "未知主机"}{port}'
    except ValueError:
        return '代理地址已隐藏'


def _proxy_alive(proxies, timeout=8):
    """通过诊断接口检查代理基本连通性。

    检测通过不代表草原云业务接口或当前活动一定可用。
    """
    with requests.Session() as session:
        session.trust_env = CYY_TRUST_ENV
        for url in ('https://api.ip.sb/ip', 'http://ip-api.com/json'):
            try:
                response = session.get(url, proxies=proxies, timeout=(min(timeout, 5), timeout))
                if response.status_code != 200:
                    continue
                if 'ip-api.com' in url:
                    data = response.json()
                    if data.get('status') == 'success' and data.get('query'):
                        return True
                else:
                    import ipaddress
                    ipaddress.ip_address(response.text.strip())
                    return True
            except (requests.RequestException, ValueError, TypeError):
                continue
    return False


def jl_acquire(index=0, verbose=True):
    """按账号分配服务账号与节点，取得节点占用后再检查连通性。

    成功节点的占用保持到账号执行结束，避免其他工作账号切换正在使用的出口。
    """
    if os.getenv('JL_ROTATE', '1').strip().lower() in ('0', 'false', 'no', 'off'):
        value = os.getenv('JL_PROXY', '').strip()
        return (value, '静态代理 ' + _mask_proxy(value)) if value else (None, None)
    accounts = _jl_accounts()
    if not accounts:
        return None, None
    ctx = current_context()
    start = max(index - 1, 0) % len(accounts)
    for user, password in accounts[start:] + accounts[:start]:
        try:
            token = jl_login(user, password)
            nodes = [node for node in jl_nodes(token) if node.get('user') and node.get('pass')]
        except (requests.RequestException, RuntimeError, ValueError, TypeError):
            continue
        if not nodes:
            continue
        node_start = max(index - 1, 0) % len(nodes)
        for node in nodes[node_start:] + nodes[:node_start]:
            lease = None
            try:
                node_id = str(node['user'])
                lock_key = hashlib.sha256((user + ':' + node_id).encode()).hexdigest()
                lease = RunLock(CYY_STATE_DIR / 'node_locks' / (lock_key + '.lock'))
                lease.__enter__()
                host, _, _ = jl_change_ip(token, node_id)
                if not host:
                    continue
                register_secret(node['pass'])
                proxy = f'{node_id}:{node["pass"]}@{host}:{node.get("port") or _env_int("JL_PORT", 9347, 1, 65535)}'
                if not _proxy_alive(_norm_proxy(proxy), timeout=6):
                    continue
                if ctx is not None:
                    ctx.proxy_lease = lease
                    lease = None
                return proxy, '蛟龙代理 ' + _mask_proxy(proxy)
            except (RuntimeError, requests.RequestException, ValueError, TypeError):
                continue
            finally:
                if lease is not None:
                    lease.__exit__(None, None, None)
    return None, None


def acquire_proxy(index=0, verbose=True):
    """按蛟龙、静态代理、允许的直连回退选择当前账号的网络配置。"""
    value, description = jl_acquire(index, verbose)
    if value:
        _set_px(_norm_proxy(value))
        return description
    lines = [line.strip() for line in os.getenv('CYY_PROXY', '').splitlines() if line.strip()]
    if lines:
        value = lines[max(index - 1, 0) % len(lines)]
        _set_px(_norm_proxy(value))
        return '静态代理 ' + _mask_proxy(value)
    if (_jl_accounts() or os.getenv('JL_PROXY')) and not CYY_ALLOW_DIRECT_FALLBACK:
        raise RuntimeError('配置的代理不可用，直连回退未开启')
    _set_px(None)
    return '系统网络配置' if CYY_TRUST_ENV else '直连'


# ============================================================================
# 15 · 账号执行、结果汇总与推送
# ============================================================================

def _load_verification_tokens():
    """读取按账号和用途组织的人工验证凭证 JSON，并登记敏感值。"""
    raw = os.getenv('CYY_VERIFICATION_TOKENS', '').strip()
    if not raw:
        return {}
    try:
        result = json.loads(raw)
        if not isinstance(result, dict) or any(not isinstance(values, dict) for values in result.values()):
            raise ValueError()
        for values in result.values():
            if any(not isinstance(value, str) for value in values.values()):
                raise ValueError()
            for value in values.values():
                register_secret(value)
        return result
    except (ValueError, TypeError):
        raise ValueError('CYY_VERIFICATION_TOKENS 必须是按账号、用途映射的 JSON 对象') from None


def _result_dict(ctx):
    """将当前账号的步骤结果汇总为兼容旧报告字段的字典。

    认证通过不单独计作业务成功，金币未知时保留未知展示。
    """
    business_results = [value for key, value in ctx.results.items() if key != 'auth']
    summary = aggregate_steps(business_results or list(ctx.results.values()), '账号执行')
    gold = ctx.results.get('gold')
    result = {'account': mask(ctx.account), 'status': summary.status,
              'success': summary.status == 'SUCCESS', 'steps': {
                  key: value.as_dict() for key, value in ctx.results.items()}, 'error': ''}
    mapping = {'signMsg': 'signin', 'tasksMsg': 'tasks', 'lotteryMsg': 'lottery',
               'withdrawMsg': 'withdraw'}
    for key, step in mapping.items():
        result[key] = ctx.results[step].message if step in ctx.results else '-'
    result['goldMsg'] = str(gold.data.get('gold')) if gold and gold.status == 'SUCCESS' else '未知'
    return result


def run_account(index, total, account_str):
    """在账号占用锁和独立上下文中执行一轮业务。

    依次初始化身份、签到、阅读、抽奖、查询金币和兑现，并记录各步骤状态与耗时。
    进度和最终结果分别输出；结束时汇总当前账号，并释放 Session 与代理节点占用。
    """
    started = time.monotonic()
    account, sep, password = account_str.partition('#')
    account = account.strip()
    register_secret(account)
    register_secret(password)
    if not sep or not account or not password:
        log_event('account', '账号格式应为手机号#密码', 'FAILED', index=index, total=total)
        return {'account': mask(account), 'status': 'FAILED', 'success': False, 'steps': {},
                'error': '账号格式应为手机号#密码', 'elapsed_seconds': round(time.monotonic() - started, 2)}
    ctx = AccountContext(account, password, index)
    ctx.total = total
    result = None
    lock_key = hashlib.sha256(account.encode()).hexdigest()
    log_event('account', '开始处理', 'RUNNING', ctx=ctx)
    try:
        with RunLock(CYY_STATE_DIR / 'account_locks' / (lock_key + '.lock')), bind_context(ctx):
            ctx.verification_tokens = _load_verification_tokens().get(account, {})
            log_event('proxy', acquire_proxy(index), ctx=ctx)
            delay = random.randint(CYY_START_DELAY_MIN, CYY_START_DELAY_MAX)
            if delay:
                log_event('account', f'启动等待 {delay} 秒', 'WAITING', ctx=ctx)
            sleep(delay)
            step_started = time.monotonic()
            log_event('auth', '正在登录并初始化活动身份', 'RUNNING', ctx=ctx)
            token, login_data = login_by_password(account, password)
            if not token:
                ctx.results['auth'] = StepResult('FAILED', '登录失败：' + api_message(login_data))
                log_step_result(ctx, 'auth', ctx.results['auth'], time.monotonic() - step_started)
                result = _result_dict(ctx)
                return result
            ctx.app_token, ctx.member_id = token, extract_member_id(login_data)
            if not ctx.member_id:
                raise RuntimeError('登录响应缺少有效 member_id')
            ctx.device_token = fetch_device_dt(account)
            refresh_identity(ctx)
            ctx.results['auth'] = StepResult('SUCCESS', '身份初始化成功')
            log_step_result(ctx, 'auth', ctx.results['auth'], time.monotonic() - step_started)
            steps = [('signin', lambda: do_signin(ctx)), ('tasks', lambda: do_tasks(ctx)),
                     ('lottery', lambda: do_lottery(ctx))]
            for name, action in steps:
                step_started = time.monotonic()
                log_event(name, '开始处理', 'RUNNING', ctx=ctx)
                try:
                    ctx.results[name] = action()
                except VerificationBlocked as exc:
                    ctx.results[name] = StepResult('BLOCKED', str(exc))
                except InterruptedError:
                    raise
                except Exception as exc:
                    ctx.results[name] = StepResult('UNKNOWN', f'{name}异常：{type(exc).__name__}')
                log_step_result(ctx, name, ctx.results[name], time.monotonic() - step_started)
            step_started = time.monotonic()
            log_event('gold', '正在查询余额', 'RUNNING', ctx=ctx)
            gold = get_gold(account, ctx.headers)
            ctx.results['gold'] = StepResult('SUCCESS' if gold is not None else 'UNKNOWN',
                                             f'金币：{gold}' if gold is not None else '金币查询失败，余额未知',
                                             {'gold': gold})
            log_step_result(ctx, 'gold', ctx.results['gold'], time.monotonic() - step_started)
            step_started = time.monotonic()
            log_event('withdraw', '开始检查兑现记录和可兑档位', 'RUNNING', ctx=ctx)
            try:
                ctx.results['withdraw'] = do_withdraw(ctx, gold)
            except VerificationBlocked as exc:
                ctx.results['withdraw'] = StepResult('BLOCKED', str(exc))
            except Exception as exc:
                ctx.results['withdraw'] = StepResult('UNKNOWN', f'兑现结果待确认：{type(exc).__name__}')
            log_step_result(ctx, 'withdraw', ctx.results['withdraw'], time.monotonic() - step_started)
            result = _result_dict(ctx)
            return result
    except (RuntimeError, ValueError, InterruptedError, OSError) as exc:
        ctx.results['execution'] = StepResult('BLOCKED' if isinstance(exc, RuntimeError) else 'FAILED',
                                             f'{type(exc).__name__}：{redact(str(exc))[:180]}')
        log_step_result(ctx, 'execution', ctx.results['execution'])
        result = _result_dict(ctx)
        result['error'] = ctx.results['execution'].message
        return result
    finally:
        elapsed = time.monotonic() - started
        if result is not None:
            result['elapsed_seconds'] = round(elapsed, 2)
            business_results = [value for key, value in ctx.results.items() if key != 'auth']
            counts = aggregate_steps(business_results or list(ctx.results.values())).data['counts']
            log_event('account', '处理结束；' + _log_counts(counts), result['status'], ctx=ctx, elapsed=elapsed)
        else:
            log_event('account', '执行未正常结束，结果待确认', 'UNKNOWN', ctx=ctx, elapsed=elapsed)
        try:
            if ctx.proxy_lease is not None:
                ctx.proxy_lease.__exit__(None, None, None)
        finally:
            ctx.session.close()


def build_notify(results):
    """生成按账号、中文步骤和状态组织的脱敏 Markdown 报告。

    报告展示余额、账号耗时、步骤结果与白名单诊断，不输出完整服务端响应。
    """
    labels = {key: LOG_STATUS_LABELS[key] for key in (
        'SUCCESS', 'PARTIAL', 'FAILED', 'BLOCKED', 'UNKNOWN', 'SKIPPED')}
    counts = {key: sum(result.get('status') == key for result in results) for key in labels}
    lines = ['## 草原云执行结果', '', f'执行时间：{now_text()}',
             ' / '.join(f'{labels[key]} {counts[key]}' for key in labels), '']
    for index, result in enumerate(results, 1):
        lines += [f'### 账号 {index}：{result.get("account", "***")}',
                  f'状态：{labels.get(result.get("status"), "待确认")}',
                  f'金币余额：{result.get("goldMsg", "未知")}',
                  f'账号耗时：{_log_duration(result.get("elapsed_seconds")) or "未知"}',
                  '', '| 项目 | 状态 | 结果 |',
                  '|---|---|---|']
        for name, step in result.get('steps', {}).items():
            messages = [step.get('message', '')] + _log_details(name, step)
            message = _log_clean('；'.join(messages)).replace('|', '／').replace('\n', ' ')
            label = LOG_STEP_LABELS.get(name, name)
            lines.append(f'| {label} | {labels.get(step.get("status"), "待确认")} | {message} |')
        if result.get('error'):
            lines += ['', redact(result['error'])]
        lines.append('')
    return _log_clean('\n'.join(lines))


def log_run_summary(results, elapsed):
    """输出本轮账号统计及各账号的脱敏摘要。

    控制台展示中文状态、金币余额和耗时；详细步骤表格留在推送报告中。
    """
    counts = {key: sum(result.get('status') == key for result in results) for key in (
        'SUCCESS', 'PARTIAL', 'FAILED', 'BLOCKED', 'UNKNOWN', 'SKIPPED')}
    log_event('summary', f'本轮结束，账号 {len(results)}；' + _log_counts(counts), elapsed=elapsed)
    for index, result in enumerate(results, 1):
        account = _log_clean(result.get('account', '***')).replace('\n', ' ')
        message = f'{account}；金币余额 {result.get("goldMsg", "未知")}'
        if result.get('error'):
            message += '；' + result['error']
        log_event('summary', message, result.get('status', 'UNKNOWN'),
                  index=index, total=len(results), elapsed=result.get('elapsed_seconds'))


def send_pushplus(title, content):
    """提交执行报告，并检查 HTTP 状态及推送服务业务响应。

    服务受理不等于终端已收到通知，未取得确定响应时保留待确认结果。
    """
    if not PUSH_PLUS_TOKEN:
        return StepResult('SKIPPED', '未配置 PushPlus')
    register_secret(PUSH_PLUS_TOKEN)
    try:
        with requests.Session() as session:
            session.trust_env = CYY_TRUST_ENV
            response = session.post('https://www.pushplus.plus/send',
                                    json={'token': PUSH_PLUS_TOKEN, 'title': title,
                                          'content': redact(content), 'template': 'markdown'},
                                    timeout=REQUEST_TIMEOUT)
            if response.status_code != 200:
                return StepResult('FAILED', f'推送 HTTP {response.status_code}')
            result = response.json()
            if not isinstance(result, dict):
                return StepResult('FAILED', '推送服务响应结构异常')
            if str(result.get('code')) != '200':
                return StepResult('FAILED', '推送服务拒绝：' + api_message(result))
            return StepResult('SUCCESS', '推送服务已受理')
    except (requests.RequestException, ValueError, TypeError):
        return StepResult('UNKNOWN', '推送未取得确定响应')


# ============================================================================
# 16 · 启动检查与多账号调度
# ============================================================================

def main():
    """校验配置与依赖，调度账号执行并输出本轮日志摘要及推送结果。

    启动信息、进度、异常和最终结果使用统一中文日志；每次运行执行一轮。
    返回码：0 表示全部成功或跳过，1 表示存在未完成状态，2 表示启动配置或依赖错误。
    """
    started = time.monotonic()
    for account_str in CYY:
        account, _, password = account_str.partition('#')
        register_secret(account)
        register_secret(password)
    if CONFIG_ERRORS:
        for error in CONFIG_ERRORS:
            log_event('config', '配置错误：' + error, 'FAILED')
        return 2
    try:
        business_timezone()
        _load_verification_tokens()
    except ValueError as exc:
        log_event('config', str(exc), 'FAILED')
        return 2
    if not CYY:
        log_event('config', '未找到账号：accounts.json 缺失且未设置 CYY 环境变量', 'SKIPPED')
        return 0
    if not HAS_CRYPTO:
        log_event('config', '缺少登录依赖，请安装 requirements.txt 中的 pycryptodome', 'FAILED')
        return 2
    seen = set()
    for account_str in CYY:
        account, sep, password = account_str.partition('#')
        if not sep or not re.fullmatch(r'\+?\d{6,20}', account) or not password:
            log_event('config', '账号格式错误，请检查手机号#密码', 'FAILED')
            return 2
        if account in seen:
            log_event('config', '同一个账号重复配置，请保留一份', 'FAILED')
            return 2
        seen.add(account)
    log_event('startup', f'草原云 | {now_text()} | 账号 {len(CYY)} | 并发 {min(CYY_WORKERS, len(CYY))}')
    log_event('startup', '账号来源：' + CYY_ACCOUNTS_SOURCE)
    log_event('startup', f'签到活动 {CYY_SIGN_ACTIVITY_ID} | 阅读活动 {CYY_ACTIVITY_ID} | 提现{"提交" if CYY_WITHDRAW else "预览"}模式')
    results = [None] * len(CYY)
    with ThreadPoolExecutor(max_workers=min(CYY_WORKERS, len(CYY))) as executor:
        futures = {executor.submit(run_account, index, len(CYY), value): index
                   for index, value in enumerate(CYY, 1)}
        try:
            for future in as_completed(futures):
                index = futures[future]
                try:
                    results[index - 1] = future.result()
                except Exception as exc:
                    results[index - 1] = {'account': mask(CYY[index - 1].split('#', 1)[0]),
                        'status': 'UNKNOWN', 'success': False, 'steps': {},
                        'error': f'执行异常：{type(exc).__name__}'}
                    log_event('execution', results[index - 1]['error'], 'UNKNOWN', index=index, total=len(CYY))
        except KeyboardInterrupt:
            _STOP_EVENT.set()
            log_event('execution', '收到中断，正在保存已执行操作状态', 'UNKNOWN')
            for future, index in futures.items():
                if results[index - 1] is None:
                    results[index - 1] = {'account': mask(CYY[index - 1].split('#', 1)[0]),
                        'status': 'UNKNOWN', 'success': False, 'steps': {}, 'error': '运行中断，恢复时需复核'}
    report = build_notify(results)
    log_run_summary(results, time.monotonic() - started)
    push = send_pushplus('草原云执行结果', report)
    log_step_result(None, 'push', push)
    return 0 if all(result['status'] in ('SUCCESS', 'SKIPPED') for result in results) else 1


if __name__ == '__main__':
    sys.exit(main())
