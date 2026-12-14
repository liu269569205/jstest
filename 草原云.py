# --- obfuscated decoder (auto-generated) ---
import base64 as _b64
def d(e):
    _k = "Cyy2026ObfKey"
    x = _b64.b64decode(e)
    return bytes(x[i] ^ ord(_k[i % len(_k)]) for i in range(len(x))).decode("utf-8")
# --- end decoder ---

# -*- coding: utf-8 -*-
"""
草原云(内蒙古日报) 每日阅读任务 自动完成脚本
===========================================
基于 StormSniffer HAR 抓包 + 前端 JS(index.*.js) 逆向还原:
  - Access-Api-Signature: md5(appid + guid32 + ts + getAASkey(appkey))
  - getAASkey(appkey) = md5(偶数位字符 + 奇数位字符)
  - 登录方式: 通过 _auth_appuserinit(需原生App登录后拿到的 app_user_token)
    / 或直接复用已有 access_token
  - 短信验证码登录(原生App tm_encrypt_data AES加密) 暂未实现

依赖: 仅标准库 (urllib/hashlib/json)
用法:
  python 草原云自动阅读.py                        # 从 token.txt 读 access_token
  python 草原云自动阅读.py --token <access_token>
  python 草原云自动阅读.py --app-user-token <app_user_token> --phone 130****  --user-id 2921482
  python 草原云自动阅读.py --activity 11106660 --read-seconds 65 --max-tasks 10
  
青龙面板环境变量说明：
  CAOYUAN_ACCOUNTS     多账号，格式：手机号#密码，多个账号换行分隔
                       也支持平铺：手机号1#密码1#手机号2#密码2
  CAOYUAN_ACCOUNT      单账号手机号（可选）
  CAOYUAN_PASSWORD     单账号密码（可选）
  CAOYUAN_READ_SECONDS 每篇文章模拟阅读秒数，默认 65
                       （活动 rule.time_limit=60，必须≥60 才算完成，低于会自动上调到 65）
  CAOYUAN_IGNORE_TIMELIMIT 设为 1 可忽略最短时长限制（调试用，会导致任务被拒）
  CAOYUAN_ACTIVITY     活动ID，默认 11106724（阅读领红包第八期）
  CAOYUAN_SIGNIN       是否每日签到，默认 true
  CAOYUAN_SIGNIN_ACTIVITY 签到活动ID，默认 10609053（签到金币第八期正式版）
                       留空则自动探测仍在期内的那一期
  CAOYUAN_ONLY_SIGNIN  设为 1 只做签到、不做阅读任务
  CAOYUAN_MAX_TASKS    最多完成任务数，默认 0 表示全部未完成
  CAOYUAN_PROXY        自定义代理 ip:port（可选）
  CAOYUAN_NO_PROXY     是否禁用代理，默认 false
  CAOYUAN_PROXY_MODE   account=每号自动换 IP（默认）/ fixed=用 CAOYUAN_PROXY / off=直连
  CAOYUAN_PROXY_API    代理提取接口（默认吃面板的 PROXY_API，会自动把 minute 抬到 15）
  CAOYUAN_PROXY_STRICT 1=拿不到代理就跳过该号（默认，绝不暴露服务器真实 IP）；0=允许直连兜底
  CAOYUAN_PROXY_RETRY  每个号最多提取几次代理，默认 5
  CAOYUAN_PUSH         战报推送：auto=用面板里已启用的推送通道（默认）；off=不推
  CYY_PUSH_DRY         设为 1 只渲染不真发（调试推送排版用）

单篇耗时说明：每篇需停留 ≥60 秒，10 篇约 11 分钟/账号，属正常节奏。

必装依赖：
  pycryptodome        账密登录 AES 加密
  Pillow              滑块验证码图片处理
  numpy               滑块验证码缺口识别
"""
import argparse
import base64
import gzip
import hashlib
import hmac
import json
import math
import os
import random
import re
import secrets
import string
import sys
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from io import BytesIO

# 面板容器内第三方依赖放在挂载卷 /app/Dumb-Panel/pylibs（重启不丢）
_pylibs = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pylibs")
if os.path.isdir(_pylibs) and _pylibs not in sys.path:
    sys.path.insert(0, _pylibs)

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

APP_ID = "nmgrb"
API_BASE = d(("Kw0NQkMIGWAbB2UMADYXAVoeUVki"))
STATIC_BASE = d(("Kw0NQkMIGWAREioRECBLVEtRHF82FwgzDVcgFhQ="))
H5_DOMAIN = d(("Kw0NQkMIGWAMCywXG20AVFoFHF82FwgzDVcgFhQ="))
CYY_BASE = d(("Kw0NQkMIGWABHzJLFy4eGktJHFUgD0goCw=="))
# 阅读领红包活动(每期会换ID)。第八期正式版: 2026-12-08 10:00 ~ 12-25 23:59
# 脚本会依次探测下列活动ID, 取第一个存在"进行中任务"的
ACTIVITY_ID = "11106724"          # 阅读领红包第八期正式版
ACTIVITY_IDS = ["11106724", "11106679", "11106660"]   # 新 -> 旧, 自动回退
MODULE_ID = "41603"               # 每日阅读任务列表 的 module_id
# 活动 rule.time_limit 要求阅读满 60s 才算完成任务(前端提示"阅读太快"), 默认留 5s 余量
DEFAULT_READ_SECONDS = 65
# 签到活动(每期会换)。第八期「签到金币第八期正式版」: 2026-12-08 10:00 ~ 12-25 23:59
# 旧 ID 10609043 / 10609026 已结束 -> 签到会报"活动已结束"
DEFAULT_SIGNIN_ACTIVITY = 10609053
SIGNIN_ACTIVITY_IDS = ["10609053", "10609043", "10609026"]   # 新 -> 旧, 自动回退
SIGNIN_MODULE_ID = "41002"       # 签到 module_id (m_id)
# 阅读任务完成后由服务端下发的绑定抽奖(活动详情 other_set.lottery.id 里读, 这里只做兜底)
LOTTERY_FALLBACK_ID = "baae103051104c234c7408"   # 阅读得金币第八期正式版
LOTTERY_MAX_DRAWS = 30
USER_AGENT = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
              "AppleWebKit/605.1.15 (KHTML, like Gecko) TMAppName/caoyuanyun "
              "TMAppName/caoyuanyun tm_language/zh-cn")
APP_USER_AGENT = "TMProject/4.7.0 (iPhone; iOS 17.0; Scale/3.00)"
# 文章页真实打开环境: App 内嵌 WebView(Android)
WEBVIEW_UA = ("Mozilla/5.0 (Linux; Android 12; Redmi K30 Pro Build/SKQ1.211006.001; wv) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/96.0.4664.104 "
              "Mobile Safari/537.36 AgentWeb/4.1.3  UCBrowser/11.6.4.950  AgentWeb/4.1.3  cyy_caoyuan")
OKHTTP_UA = "okhttp 4.7.6"
X_REQUESTED_WITH = "com.innermongoliadaily.activity"
REFERER = H5_DOMAIN + "/"

# 滑块验证码 AES 密钥(config pro)
CAPTCHA_AES_KEY = d(("dCkfAlNUbB8qH3opThMqS2JWcVAfWhR5Jz4qTU8DfHU=")).encode()
CAPTCHA_AES_IV = d(("eysKZHthdQdaCxpRFXQaDA==")).encode()


def _pure_aes_cbc_encrypt(plaintext: bytes) -> bytes:
    """纯python AES-256-CBC (无 pycryptodome 时兜底, 兼容 CryptoJS)"""
    SBOX = [
        0x63,0x7c,0x77,0x7b,0xf2,0x6b,0x6f,0xc5,0x30,0x01,0x67,0x2b,0xfe,0xd7,0xab,0x76,
        0xca,0x82,0xc9,0x7d,0xfa,0x59,0x47,0xf0,0xad,0xd4,0xa2,0xaf,0x9c,0xa4,0x72,0xc0,
        0xb7,0xfd,0x93,0x26,0x36,0x3f,0xf7,0xcc,0x34,0xa5,0xe5,0xf1,0x71,0xd8,0x31,0x15,
        0x04,0xc7,0x23,0xc3,0x18,0x96,0x05,0x9a,0x07,0x12,0x80,0xe2,0xeb,0x27,0xb2,0x75,
        0x09,0x83,0x2c,0x1a,0x1b,0x6e,0x5a,0xa0,0x52,0x3b,0xd6,0xb3,0x29,0xe3,0x2f,0x84,
        0x53,0xd1,0x00,0xed,0x20,0xfc,0xb1,0x5b,0x6a,0xcb,0xbe,0x39,0x4a,0x4c,0x58,0xcf,
        0xd0,0xef,0xaa,0xfb,0x43,0x4d,0x33,0x85,0x45,0xf9,0x02,0x7f,0x50,0x3c,0x9f,0xa8,
        0x51,0xa3,0x40,0x8f,0x92,0x9d,0x38,0xf5,0xbc,0xb6,0xda,0x21,0x10,0xff,0xf3,0xd2,
        0xcd,0x0c,0x13,0xec,0x5f,0x97,0x44,0x17,0xc4,0xa7,0x7e,0x3d,0x64,0x5d,0x19,0x73,
        0x60,0x81,0x4f,0xdc,0x22,0x2a,0x90,0x88,0x46,0xee,0xb8,0x14,0xde,0x5e,0x0b,0xdb,
        0xe0,0x32,0x3a,0x0a,0x49,0x06,0x24,0x5c,0xc2,0xd3,0xac,0x62,0x91,0x95,0xe4,0x79,
        0xe7,0xc8,0x37,0x6d,0x8d,0xd5,0x4e,0xa9,0x6c,0x56,0xf4,0xea,0x65,0x7a,0xae,0x08,
        0xba,0x78,0x25,0x2e,0x1c,0xa6,0xb4,0xc6,0xe8,0xdd,0x74,0x1f,0x4b,0xbd,0x8b,0x8a,
        0x70,0x3e,0xb5,0x66,0x48,0x03,0xf6,0x0e,0x61,0x35,0x57,0xb9,0x86,0xc1,0x1d,0x9e,
        0xe1,0xf8,0x98,0x11,0x69,0xd9,0x8e,0x94,0x9b,0x1e,0x87,0xe9,0xce,0x55,0x28,0xdf,
        0x8c,0xa1,0x89,0x0d,0xbf,0xe6,0x42,0x68,0x41,0x99,0x2d,0x0f,0xb0,0x54,0xbb,0x16,
    ]
    RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36]

    def _xtime(a):
        a = (a << 1) & 0xFF
        return a ^ 0x1B if a & 0x100 else a

    def _expand_key(key):
        nk, nr = 8, 14
        w = [[key[4*i+j] for j in range(4)] for i in range(nk)]
        for i in range(nk, 4*(nr+1)):
            temp = w[i-1][:]
            if i % nk == 0:
                temp = temp[1:] + temp[:1]
                temp = [SBOX[b] for b in temp]
                temp[0] ^= RCON[i//nk - 1]
            elif nk > 6 and i % nk == 4:
                temp = [SBOX[b] for b in temp]
            w.append([w[i-nk][j] ^ temp[j] for j in range(4)])
        return w

    def _block_encrypt(block, w):
        state = [[block[4*j+i] for j in range(4)] for i in range(4)]
        def ark(r):
            for i in range(4):
                for j in range(4):
                    state[i][j] ^= w[r*4+j][i]
        def sb():
            for i in range(4):
                for j in range(4):
                    state[i][j] = SBOX[state[i][j]]
        def sr():
            for i in range(1, 4):
                state[i] = state[i][i:] + state[i][:i]
        def mc():
            for j in range(4):
                col = [state[i][j] for i in range(4)]
                state[0][j] = _xtime(col[0]) ^ (_xtime(col[1]) ^ col[1]) ^ col[2] ^ col[3]
                state[1][j] = col[0] ^ _xtime(col[1]) ^ (_xtime(col[2]) ^ col[2]) ^ col[3]
                state[2][j] = col[0] ^ col[1] ^ _xtime(col[2]) ^ (_xtime(col[3]) ^ col[3])
                state[3][j] = (_xtime(col[0]) ^ col[0]) ^ col[1] ^ col[2] ^ _xtime(col[3])
        w = _expand_key(CAPTCHA_AES_KEY)
        ark(0)
        for rnd in range(1, 14):
            sb(); sr(); mc(); ark(rnd)
        sb(); sr(); ark(14)
        return b"".join(bytes([state[i][j] for j in range(4)]) for i in range(4))

    # PKCS7 pad
    pad_len = 16 - (len(plaintext) % 16)
    data = plaintext + bytes([pad_len]) * pad_len
    w = _expand_key(CAPTCHA_AES_KEY)
    out = b""
    iv = CAPTCHA_AES_IV
    for i in range(0, len(data), 16):
        block = bytes(data[i+j] ^ iv[j] for j in range(16))
        enc = _block_encrypt(block, w)
        out += enc
        iv = enc
    return out


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def md5(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def guid32():
    """前端 $u.guid(32,false): 32位随机字符串"""
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    return "".join(random.choice(alphabet) for _ in range(32))


def get_aas_key(appkey):
    """getAASkey(appkey) = md5(偶数位 + 奇数位)"""
    if not appkey:
        return ""
    even = "".join(appkey[i] for i in range(0, len(appkey), 2))
    odd = "".join(appkey[i] for i in range(1, len(appkey), 2))
    return md5(even + odd)


def urlencode_component(value):
    """前端 urlencode: encodeURIComponent 后把 !'()* 转 %XX, 空格转 +, ~ 转 %7E"""
    s = urllib.parse.quote(str(value), safe="~")
    s = s.replace("!", "%21").replace("'", "%27").replace("(", "%28").replace(")", "%29") \
         .replace("*", "%2A").replace("%20", "+").replace("~", "%7E")
    return s


def ksort(params):
    return {k: params[k] for k in sorted(params.keys())}


def obj_to_query(params, leading_qmark=False):
    """前端 objToQueryParams: a=b&c=d, 不编码? 前端是拼好后整体作为字符串再求md5, 键值要urlencode"""
    parts = []
    for k in sorted(params.keys()):
        parts.append(k + "=" + urlencode_component(params[k]))
    q = "&".join(parts)
    return ("?" if leading_qmark else "") + q


# ---------------------------------------------------------------------------
# 代理 (每次运行自动获取)
# ---------------------------------------------------------------------------

PROXY_API = ("http://api.xiequ.cn/VAD/GetIp.aspx?act=getturn51&uid=102538"
             "&vkey=CF5CBBA534E412A67377834BE6A9FBE7&num=1&time=6&plat=1"
             "&re=0&type=7&so=1&group=51&ow=1&spl=1&addr=&db=1")


def fetch_proxy(timeout=20):
    """从代理 API 获取一个代理, 返回 ip:port 或 None"""
    req = urllib.request.Request(PROXY_API, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", errors="replace").strip()
        if not raw or ":" not in raw:
            print("    [warn] 代理接口返回异常: %s" % raw[:100])
            return None
        return raw.split("\n")[0].strip()
    except Exception as e:
        print("    [warn] 获取代理失败: %s" % e)
        return None


# ---------------------------------------------------------------------------
# 原生App tm_encrypt_data 加解密 (Frida hook 还原, 4.7.0)
# 算法:
#   tmencryptkey = md5( base64(md5(ts)+rnd) + rnd )
#   aes_key = md5( base64(ts)+md5(rnd) )[:16]      # 请求加密 key
#   aes_iv  = md5( base64(rnd)+md5(ts) )[:16]      # 请求加密 iv
#   resp_key = md5( base64(ts)+md5(ts) )[:16]      # 响应解密 key
#   resp_iv  = md5( rnd )[:16]                     # 响应解密 iv
# ---------------------------------------------------------------------------

def tm_md5(s):
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def tm_b64(s):
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


def tm_random_string(n=16):
    alphabet = string.ascii_lowercase + string.digits
    return "".join(random.choice(alphabet) for _ in range(n))


def tm_build_headers(ts=None, rnd=None):
    """生成 memberLogin 需要的动态 header"""
    ts = ts or str(int(time.time() * 1000))
    rnd = rnd or tm_random_string()
    tmencryptkey = tm_md5(tm_b64(tm_md5(ts) + rnd) + rnd)
    return {
        "tmencrypt": "1",
        "tmtimestamp": ts,
        "tmrandomnum": rnd,
        "tmencryptkey": tmencryptkey,
    }


def tm_encrypt(plaintext, ts=None, rnd=None):
    """请求体加密: AES-CBC(key,iv) PKCS7 -> base64"""
    if not HAS_CRYPTO:
        raise ApiError("缺少 pycryptodome, 无法账密登录(安装: pip install pycryptodome)")
    ts = ts or str(int(time.time() * 1000))
    rnd = rnd or tm_random_string()
    aes_key = tm_md5(tm_b64(ts) + tm_md5(rnd))[:16]
    aes_iv = tm_md5(tm_b64(rnd) + tm_md5(ts))[:16]
    cipher = AES.new(aes_key.encode(), AES.MODE_CBC, aes_iv.encode())
    return base64.b64encode(cipher.encrypt(pad(plaintext.encode("utf-8"), 16))).decode("ascii")


def tm_decrypt(cipher_b64, ts, rnd):
    """响应解密: AES-CBC(resp_key, resp_iv) PKCS7"""
    if not HAS_CRYPTO:
        raise ApiError("缺少 pycryptodome")
    aes_key = tm_md5(tm_b64(ts) + tm_md5(ts))[:16]
    aes_iv = tm_md5(rnd)[:16]
    cipher = AES.new(aes_key.encode(), AES.MODE_CBC, aes_iv.encode())
    return unpad(cipher.decrypt(base64.b64decode(cipher_b64)), 16).decode("utf-8")


class HttpError(Exception):
    pass


class ApiError(Exception):
    pass


class HttpResponse:
    def __init__(self, status, body_bytes):
        self.status = status
        self.body_bytes = body_bytes

    def text(self):
        return self.body_bytes.decode("utf-8", errors="ignore")

    def json(self):
        return json.loads(self.text())


class Http:
    """极简 urllib 封装, 自动处理 gzip, 自动附带默认头, 支持代理"""

    def __init__(self, proxy=""):
        self.common_headers = {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh-Hans;q=0.9",
            "Origin": H5_DOMAIN,
            "Referer": REFERER,
        }
        self.proxy = proxy or ""

    def _opener(self):
        if self.proxy:
            handler = urllib.request.ProxyHandler({"http": "http://" + self.proxy,
                                                   "https": "http://" + self.proxy})
            return urllib.request.build_opener(handler)
        return urllib.request.build_opener()

    def request(self, method, url, headers=None, body=None, timeout=30):
        h = dict(self.common_headers)
        if headers:
            h.update(headers)
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        opener = self._opener()
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return HttpResponse(resp.status, raw)
        except urllib.error.HTTPError as ex:
            raw = ex.read()
            if ex.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return HttpResponse(ex.code, raw)
        except urllib.error.URLError as ex:
            raise HttpError("网络错误: %s" % ex)

    def get(self, url, headers=None, timeout=30):
        return self.request("GET", url, headers=headers, timeout=timeout)

    def post(self, url, body, headers=None, timeout=30):
        return self.request("POST", url, headers=headers, body=body, timeout=timeout)

    def post_raw(self, url, data, headers=None, timeout=30):
        """直接发送已编码的 body(表单/字符串), 不做 json.dumps"""
        h = dict(self.common_headers)
        if headers:
            h.update(headers)
        if isinstance(data, str):
            data = data.encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST", headers=h)
        opener = self._opener()
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return HttpResponse(resp.status, raw)
        except urllib.error.HTTPError as ex:
            raw = ex.read()
            if ex.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return HttpResponse(ex.code, raw)
        except urllib.error.URLError as ex:
            raise HttpError("网络错误: %s" % ex)


# ---------------------------------------------------------------------------
# 草原云客户端
# ---------------------------------------------------------------------------

class CaoyuanClient:
    def __init__(self, access_token="", user_id=0, device_token="",
                 access_api_dt="", app_user_token="", member_id=0, timeout=30,
                 proxy=""):
        self.http = Http(proxy=proxy)
        self.proxy = proxy
        self.timeout = timeout
        self.access_token = access_token
        self.user_id = user_id
        self._device_explicit = bool(device_token)
        self.device_token = device_token or str(int(time.time() * 1000)) + str(
            random.randint(10 ** 8, 10 ** 9 - 1))[:9]
        self.access_api_dt = access_api_dt or ""   # 设备令牌, 空则启动时自动获取
        self.app_user_token = app_user_token
        self.phone = ""
        self.member_id = member_id
        self.tenant = None            # {appid, appkey, t_id, t_id_in, ...}
        self.activity = None          # 活动配置
        self.optionp = None           # 今日任务活动
        self.captcha_token = ""       # 滑块验证码通过后的 token
        self.afs_tokenid = ""         # 智能验证 tokenid

    # ---------------- 租户初始化(拿 appid/appkey 签名密钥) ----------------

    def tenant_init(self):
        url = "%s/api/aosbase/_auth_h5init/%s.json" % (STATIC_BASE, APP_ID)
        r = self.http.get(url, headers={"Access-T-Id": "2433", "Access-T-Id-In": "2433"})
        j = r.json()
        if j.get("code") != "0":
            raise ApiError("租户初始化失败: %s" % j.get("msg"))
        raw = base64.b64decode(j["data"]).decode("utf-8")
        self.tenant = json.loads(raw)
        return self.tenant

    # ---------------- 签名与请求头 ----------------

    def make_signature(self):
        t = self.tenant
        aaskey = get_aas_key(t["appkey"])
        nonce = guid32()
        ts = int(time.time() * 1000)
        sig = md5(t["appid"] + nonce + str(ts) + aaskey)
        return "%s;%s;%d;%s" % (t["appid"], nonce, ts, sig)

    # ---------------- 设备令牌 (Access-Api-Dt) ----------------

    def _dt_cache_file(self):
        """按账号(手机号)隔离 dt 缓存, 存系统临时目录(不污染脚本目录)"""
        import tempfile
        cache_dir = os.path.join(tempfile.gettempdir(), "cyy_dt")
        try:
            os.makedirs(cache_dir, exist_ok=True)
        except Exception:
            cache_dir = os.path.dirname(os.path.abspath(__file__))
        name = "dt_%s.txt" % (self.phone or str(self.user_id) or "default")
        return os.path.join(cache_dir, name)

    def fetch_device_dt(self, force=False):
        """获取 Access-Api-Dt: GET /aosbase/_auth_dt -> token[32:68]
        结构: MMDD日期(4位) + 32位hex = 36位 (App端完整值, 网页版才用 substr(32,36))
        按账号(设备)缓存, 当天有效"""
        if not self.tenant:
            self.tenant_init()
        t = self.tenant
        device_id = self.device_token
        url = API_BASE + "/api/aosbase/_auth_dt"
        # 走 self.http(带代理), 保证设备令牌与后续请求同一出口 IP
        r = self.http.get(url, headers={
            "Access-T-Id": str(t.get("t_id", 2433)),
            "Access-T-Id-In": str(t.get("t_id_in", 2433)),
            "Access-Api-Unique-Token": "1",
            "Access-Api-Dt": device_id,
            "User-Agent": USER_AGENT,
        }, timeout=20)
        j = json.loads(r.text())
        if j.get("code") not in ("0", 0):
            raise ApiError("获取设备令牌失败: %s" % j.get("msg"))
        token = j.get("data") or ""
        if len(token) < 68:
            raise ApiError("设备令牌异常(长度%d)" % len(token))
        self.access_api_dt = token[32:68]
        # 按账号缓存到本地(当天有效, 跨天自动更新)
        try:
            cache_file = self._dt_cache_file()
            with open(cache_file, "w", encoding="utf-8") as f:
                f.write(self.access_api_dt)
        except Exception:
            pass
        return self.access_api_dt

    def api_headers(self):
        t = self.tenant
        return {
            "Access-Token": self.access_token,
            "Access-User-Id": str(self.user_id),
            "Access-T-Id": str(t.get("t_id", 2433)),
            "Access-T-Id-In": str(t.get("t_id_in", 2433)),
            "Access-Api-Unique-Token": "1",
            "Access-Wxclient-Type": "wx_app",
            "Access-Api-Signature": self.make_signature(),
            "Access-Api-Dt": self.access_api_dt,
            "Origin": H5_DOMAIN,
            "Referer": H5_DOMAIN + "/",
        }

    # ---------------- 通用请求 ----------------

    def api_get(self, path, params=None):
        url = API_BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        r = self.http.get(url, headers=self.api_headers(), timeout=self.timeout)
        return self._check(r)

    def api_post(self, path, body):
        r = self.http.post(API_BASE + path, body, headers=self.api_headers(),
                           timeout=self.timeout)
        return self._check(r)

    def _check(self, r):
        try:
            j = r.json()
        except Exception:
            raise HttpError("响应非JSON: HTTP %d, %s" % (r.status, r.text()[:200]))
        if j.get("code") not in ("0", 0):
            raise ApiError("%s: %s" % (j.get("code"), j.get("msg")))
        return j.get("data")

    # ---------------- 签到 ----------------

    def get_signin_detail(self, activity_id=None):
        """签到活动详情: static_3/aossignin/_ac_detail/{id}.json (含阶梯奖励/活动期)"""
        aid = activity_id or DEFAULT_SIGNIN_ACTIVITY
        url = "%s/api/static_3/aossignin/_ac_detail/%s.json?id=%s" % (STATIC_BASE, aid, aid)
        r = self.http.get(url, headers=self.api_headers() if self.tenant else None,
                          timeout=self.timeout)
        return self._check(r)

    def signin_awards(self, activity_id=None):
        """解析签到阶梯奖励 -> {连续次数: 金币数}"""
        try:
            d = self.get_signin_detail(activity_id)
        except Exception:
            return {}
        raw = d.get("rule") if isinstance(d, dict) else None
        if isinstance(raw, str) and raw:
            try:
                raw = json.loads(raw)
            except Exception:
                raw = {}
        if not isinstance(raw, dict):
            return {}
        out = {}
        for a in (raw.get("award") or []):
            try:
                gold = (a.get("award") or {}).get("gold") or {}
                if gold.get("open"):
                    out[int(a.get("times"))] = gold.get("value")
            except Exception:
                continue
        return out

    def get_signin_count(self, activity_id=None):
        """签到人数统计: static_3/aossignin/_ac_signin_num/{id}.json"""
        aid = activity_id or DEFAULT_SIGNIN_ACTIVITY
        url = API_BASE + "/api/static_3/aossignin/_ac_signin_num/%s.json?id=%s" % (aid, aid)
        r = self.http.get(url, headers=self.api_headers(), timeout=self.timeout)
        return self._check(r)

    def get_currency_total(self, content_id, module_id=SIGNIN_MODULE_ID, ctype=1):
        """金币总额: GET /aosbase/currency_total?module_id&content_id&type"""
        r = self.http.get(API_BASE + "/api/aosbase/currency_total?" + urllib.parse.urlencode(
            {"module_id": module_id, "content_id": content_id, "type": ctype}),
            headers=self.api_headers(), timeout=self.timeout)
        return self._check(r)

    def pick_signin_activity(self, candidates=None):
        """自动挑选一个仍在活动期内的签到活动ID(每期会换)"""
        now = int(time.time())
        for aid in (candidates or SIGNIN_ACTIVITY_IDS):
            try:
                d = self.get_signin_detail(aid)
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            end = int(d.get("end_time") or 0)
            start = int(d.get("start_time") or 0)
            if end and end < now:
                continue                      # 已结束
            if start and start > now:
                continue                      # 未开始
            return aid, d
        return None, None

    def signin(self, activity_id=None, afs_tokenid="", collect_info="",
               longitude=0, latitude=0):
        """每日签到: POST /aossignin/ac_sub
        body: {id, afs_tokenid, collect_info, longitude, latitude}
        返回: {success, gold, integral, times, coupons, lottery}"""
        activity_id = activity_id or DEFAULT_SIGNIN_ACTIVITY
        headers = self.api_headers()
        headers["X-Requested-With"] = "com.innermongoliadaily.activity"
        r = self.http.post(API_BASE + d(("bBgJWx9TWTwRDywLEC1WGFFvQUMt")), {
            "id": int(activity_id),
            "afs_tokenid": afs_tokenid or "",
            "collect_info": collect_info or "",
            "longitude": longitude or 0,
            "latitude": latitude or 0,
        }, headers=headers, timeout=self.timeout)
        try:
            j = r.json()
        except Exception:
            raise HttpError("签到响应非JSON: %s" % r.text()[:200])
        if j.get("code") not in ("0", 0):
            # 服务端 msg 常常就一句"签到失败"，把 code 一起带出来才能分辨
            # 是「今天已签过」还是「活动结束/需要滑块/被限流」
            raise ApiError("签到失败(code=%s): %s" % (j.get("code"), j.get("msg") or "-"))
        return j.get("data")

    def signin_times(self, activity_id=None):
        """查询签到次数: GET /aossignin/user_times -> {all_remain, day_remain}"""
        activity_id = activity_id or DEFAULT_SIGNIN_ACTIVITY
        headers = self.api_headers()
        headers["X-Requested-With"] = "com.innermongoliadaily.activity"
        url = API_BASE + "/api/aossignin/user_times?" + urllib.parse.urlencode(
            {"activity_id": activity_id})
        r = self.http.get(url, headers=headers, timeout=self.timeout)
        return self._check(r)

    # ---------------- 登录 ----------------

    def login_by_app_user_token(self, app_user_token, phone, user_id,
                                user_name="", portrait_url="/images/default/head.jpg"):
        """原生App登录后携带 app_user_token 换 access_token(与抓包一致)"""
        self.tenant_init()
        t = self.tenant
        params = {
            "app_user_token": app_user_token,
            "appid": t["appid"],
            "noncestr": guid32(),
            "phone": phone,
            "portrait_url": portrait_url,
            "timestamp": int(time.time()),
            "user_id": user_id,
            "user_name": user_name,
            "wx_openid": "",
            "wx_unionid": "",
        }
        params = ksort(params)
        sign_src = obj_to_query(params, leading_qmark=False) + "&appkey=" + t["appkey"]
        params["signature"] = md5(sign_src)
        data = self.api_post("/api/aosbase/_auth_appuserinit", params)
        self.access_token = data["access_token"]
        info = data.get("data") or {}
        self.user_id = info.get("user_id") or self.user_id
        return data

    # 账号密码登录: 原生App memberLogin 接口 (tm_encrypt_data AES 加密)
    def login_by_password(self, mobile, password):
        """直接用手机号+密码登录草原云会员, 返回 {token, member_info, access_token}
        token = app_user_token(打卡用), access_token = iyunxh 阅读体系令牌
        每个账号自动使用独立设备ID(未显式指定时), 保证 Access-Api-Dt 按号隔离"""
        if not HAS_CRYPTO:
            raise ApiError("缺少 pycryptodome, 无法账密登录(安装: pip install pycryptodome)")

        # 未指定设备时: 按账号 md5 派生固定设备ID(同号同设备, 异号异设备)
        if not self._device_explicit:
            h = md5(mobile)
            self.device_token = h[:16] + h[16:32]
        self.phone = mobile

        info = self._member_login(mobile, state=2, code="", password=password)
        return info

    # 验证码登录: 发送短信验证码 + 验证码登录 (state=1)
    def send_sms_code(self, mobile):
        """发送短信验证码: POST /member/member/sendMsg (tm_encrypt_data 加密)
        参数: {mobile, state:1, device_num, device_no, imei_no, mac_no}"""
        if not HAS_CRYPTO:
            raise ApiError("缺少 pycryptodome, 无法发送验证码(安装: pip install pycryptodome)")
        if not self._device_explicit:
            h = md5(mobile)
            self.device_token = h[:16] + h[16:32]
        self.phone = mobile

        ts = str(int(time.time() * 1000))
        rnd = tm_random_string()
        headers = tm_build_headers(ts, rnd)
        headers.update({
            "content-type": "application/json; charset=utf-8",
            "user-agent": "okhttp/3.12.13",
            "accept": "*/*",
        })
        payload = {
            "mobile": mobile,
            "state": 1,
            "device_num": self.device_token,
            "device_no": self.device_token,
            "imei_no": "",
            "mac_no": d(("cz9PAgcAAHskJX1WSHs4QAByC3N+USV9UD0BTjp2A3E=")),
        }
        plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        encrypted = tm_encrypt(plaintext, ts, rnd)
        body = json.dumps({"tm_encrypt_data": encrypted}, separators=(",", ":")).encode("utf-8")
        # 发短信也必须走本账号代理, 否则手机号与服务器真实 IP 绑定落库
        try:
            resp = self.http.post_raw(CYY_BASE + d(("bBQcX1JXRGAPAyYHHDFWCldeVns8BQ==")),
                                      body, headers=headers, timeout=20)
            raw = resp.body_bytes
        except HttpError as ex:
            raise ApiError("sendMsg 请求失败: %s" % ex)
        text = raw.decode("utf-8", errors="replace")
        try:
            j = json.loads(text)
        except Exception:
            raise ApiError("sendMsg 响应非JSON: %s" % text[:200])
        if j.get("code") != 200:
            raise ApiError("发送验证码失败: %s" % (j.get("msg") or j.get("code")))
        print("    [OK] 验证码已发送到 %s" % mobile)
        return j.get("data")

    def login_by_code(self, mobile, code):
        """短信验证码登录: 验证码登录 state=1, password 为空"""
        if not HAS_CRYPTO:
            raise ApiError("缺少 pycryptodome, 无法验证码登录(安装: pip install pycryptodome)")
        if not self._device_explicit:
            h = md5(mobile)
            self.device_token = h[:16] + h[16:32]
        self.phone = mobile
        return self._member_login(mobile, state=1, code=code, password="")

    def _member_login(self, mobile, state, code, password):
        """memberLogin 加密提交 + 换 access_token 的公共流程"""
        ts = str(int(time.time() * 1000))
        rnd = tm_random_string()
        headers = tm_build_headers(ts, rnd)
        headers.update({
            "content-type": "application/json; charset=utf-8",
            "user-agent": "okhttp/3.12.13",
            "accept": "*/*",
        })

        payload = {
            "mobile": mobile,
            "state": state,
            "site_code": "0" * 32,
            "code": code,
            "password": password,
            "channel_sources": "Default",
            "device_num": self.device_token,
            "device_no": self.device_token,
            "imei_no": "",
            "mac_no": d(("cz9PAgcAAHskJX1WSHs4QAByC3N+USV9UD0BTjp2A3E=")),
        }
        plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        encrypted = tm_encrypt(plaintext, ts, rnd)
        body = json.dumps({"tm_encrypt_data": encrypted}, separators=(",", ":")).encode("utf-8")

        # 账密登录走本账号代理: 登录 IP 与后续阅读 IP 必须一致, 否则反而是"登录在 A 地、阅读在 B 地"
        try:
            resp = self.http.post_raw(CYY_BASE + d(("bBQcX1JXRGAOCSwMF2wUHF9SV0QDDQEiCw==")),
                                      body, headers=headers, timeout=20)
            raw = resp.body_bytes
        except HttpError as ex:
            raise ApiError("memberLogin 请求失败: %s" % ex)
        text = raw.decode("utf-8", errors="replace")
        try:
            j = json.loads(text)
        except Exception:
            raise ApiError("memberLogin 响应非JSON: %s" % text[:200])

        code_ = j.get("code")
        if code_ != 200:
            raise ApiError("登录失败: %s" % (j.get("msg") or code_))
        data = j.get("data")
        try:
            dec = tm_decrypt(data, ts, rnd)
            info = json.loads(dec)
        except Exception:
            raise ApiError("memberLogin 响应解密失败: %s" % str(data)[:80])

        token = info.get("token") or ""
        member = info.get("member_info") or {}
        if not token:
            raise ApiError("登录响应缺少 token")
        self.app_user_token = token
        self.member_id = member.get("member_id") or self.member_id
        self.phone = mobile

        # 用 token 换 iyunxh access_token (阅读体系)
        try:
            self.tenant_init()
            self.login_by_app_user_token(
                token, mobile, member.get("member_id") or 0,
                user_name=member.get("member_nickname") or "")
            print("    access_token=%s..." % (self.access_token[:24] if self.access_token else "无"))
        except Exception as e:
            print("    [warn] app_user_token 换 access_token 失败: %s" % e)
        info["access_token"] = self.access_token
        return info

    # ---------------- 活动 / 任务 ----------------

    def get_activity_detail(self, activity_id=None):
        """static 配置: 活动详情(含 rule.time_limit 最短阅读时长等规则)"""
        url = "%s/api/static_3/aoslearnfoot/_ac_detail/%s.json" % (
            STATIC_BASE, activity_id or ACTIVITY_ID)
        r = self.http.get(url, headers=self.api_headers() if self.tenant else None)
        self.activity = self._check(r)
        return self.activity

    def activity_rule(self, activity_id=None):
        """解析活动规则 -> dict, 关键字段: time_limit(完成任务最短阅读秒数)"""
        try:
            d = self.get_activity_detail(activity_id)
        except Exception:
            return {}
        raw = d.get("rule") if isinstance(d, dict) else None
        if isinstance(raw, str) and raw:
            try:
                raw = json.loads(raw)
            except Exception:
                raw = {}
        if not isinstance(raw, dict):
            raw = {}
        self.activity_rule_cache = raw
        return raw

    def time_limit(self, activity_id=None):
        """活动要求的最短阅读秒数(默认60)"""
        rule = self.activity_rule(activity_id)
        try:
            return int(rule.get("time_limit") or 60)
        except Exception:
            return 60

    # ---------------- 阅读任务绑定的抽奖(第八期新增) ----------------

    def activity_lottery_id(self, activity_id=None):
        """阅读活动绑定的抽奖 UUID: 详情 other_set.lottery.id，读不到用兜底值"""
        try:
            d = self.get_activity_detail(activity_id)
        except Exception:
            d = {}
        other = (d or {}).get("other_set") or {}
        if isinstance(other, str):
            try:
                other = json.loads(other)
            except Exception:
                other = {}
        lottery = (other or {}).get("lottery") or {}
        lid = str(lottery.get("id") or "")
        return lid if lid and lid != "0" else LOTTERY_FALLBACK_ID

    def lottery_times(self, lottery_id):
        """剩余抽奖次数: GET /aoslottery/ac_lottery_times"""
        return self.api_get("/api/aoslottery/ac_lottery_times", {"id": lottery_id})

    def lottery_submit(self, lottery_id, afs_tokenid=""):
        """抽一次奖: POST /aoslottery/ac_sub
        code=1007 是「未中奖」的正常结果，不能当异常抛掉"""
        r = self.http.post(API_BASE + "/api/aoslottery/ac_sub", {
            "id": lottery_id,
            "verif_uuid": "",
            "verif_code": "",
            "afs_tokenid": afs_tokenid or "",
            "collect_info": "",
            "longitude": 0,
            "latitude": 0,
            "device_token": self.device_token,
        }, headers=self.api_headers(), timeout=self.timeout)
        try:
            return r.json()
        except Exception:
            return {"code": -1, "msg": (r.text() or "")[:120]}

    def lottery_event_sub(self, lottery_id, detail=None):
        """抽奖行为埋点 POST /api/aosstat/_event_sub
        官方 H5 每次抽奖前必发 lotteryTake；缺这条时服务端常回 1007/etl。"""
        d = detail or {}
        body = {
            "_need_stat": 0, "_need_task": 0, "_need_behavior": 1,
            "event": "lotteryTake", "action": "take", "brief": "抽奖提交",
            "client_type": 1, "module_id": str(d.get("m_id") or ""),
            "content_id": d.get("id") or lottery_id, "num": 1, "duration": 0,
            "column_id": 0, "column_title": "", "title": d.get("title") or "",
            "device_token": self.device_token,
            "user_id": self.user_id,
            "user_name": self.phone or "",
            "phone_num": _mask_phone(self.phone or ""),
            "page_path": "module-study/pass-detail/pass-detail",
            "version": "1.0.0", "network": "wifi",
            "client_model": "android", "system_version": "Android 12",
            "resolution": "", "baidu_longitude": "", "baidu_latitude": "",
            "longitude": 0, "latitude": 0, "province": "", "city": "",
            "area": "", "street": "", "address": "",
        }
        h = self.api_headers()
        h["X-Requested-With"] = X_REQUESTED_WITH
        h["Content-Type"] = "application/json"
        try:
            r = self.http.post(API_BASE + "/api/aosstat/_event_sub", body,
                               headers=h, timeout=self.timeout)
            return self._check(r)
        except Exception:
            return None

    def draw_lottery(self, activity_id=None, max_draws=None):
        """把阅读任务换来的抽奖次数抽完 -> (次数, 金币, 奖品列表)"""
        lid = self.activity_lottery_id(activity_id)
        if not lid:
            print("    [*] 抽奖: 本期活动未绑定抽奖")
            return 0, 0, []
        try:
            t = self.lottery_times(lid)
        except Exception as e:
            print("    [warn] 抽奖次数查询失败: %s" % e)
            return 0, 0, []
        if not isinstance(t, dict):
            return 0, 0, []
        remain = int(t.get("show_remain") or t.get("day_remain") or t.get("all_remain") or 0)
        if remain <= 0:
            print("    [*] 抽奖: 当前无剩余次数")
            return 0, 0, []
        limit = max_draws or LOTTERY_MAX_DRAWS
        n = min(remain, limit)
        draws, gold, prizes = 0, 0, []
        print("    [*] 抽奖: 剩余 %d 次，开始抽" % n)
        remain_before = remain
        # 抽奖活动详情（埋点用 m_id / title；取不到用本期默认 40602）
        _lot_detail = {}
        try:
            _u = "%s/api/static_3/aoslottery/_ac_detail/%s.json?id=%s" % (STATIC_BASE, lid, lid)
            _lr = self.http.get(_u, headers={"Access-T-Id": "2433", "Access-T-Id-In": "2433"})
            _lot_detail = (_lr.json() or {}).get("data") or {}
        except Exception:
            _lot_detail = {}
        for i in range(1, n + 1):
            # 抽奖前埋点：官方 H5 每次必发；缺了服务端回 1007/etl 但仍扣次数
            try:
                self.lottery_event_sub(lid, _lot_detail)
            except Exception:
                pass
            resp = self.lottery_submit(lid, self.afs_tokenid or "")
            if str(os.environ.get("CYY_DEBUG_LOTTERY", "0")).strip().lower() in ("1", "true", "on"):
                print("    [debug] 抽奖原始响应: %s" % json.dumps(resp, ensure_ascii=False)[:600])
            code = str(resp.get("code"))
            data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
            option = data.get("option") if isinstance(data.get("option"), dict) else {}
            if not option and data.get("goods_title"):
                option = data
            # 1007 + msg=etl 是「未中奖」，次数已消耗，不算失败
            if code == "1007":
                _m = str(resp.get("msg") or "")
                if "none times" in _m or "无次数" in _m:
                    print("    [!] 第 %d 次抽奖: 次数不足(%s)，停止本次抽奖" % (i, _m))
                    break
                draws += 1
                prizes.append("未中奖")
                print("    [*] 第 %d 次抽奖: 未中奖(%s)" % (i, _m))
                time.sleep(0.8)
                continue
            if code != "0":
                print("    [x] 第 %d 次抽奖失败: %s/%s" % (i, code, resp.get("msg") or ""))
                break
            title = str(option.get("goods_title") or option.get("title") or "")
            m = re.search(r"金币[:：]?\s*(\d+)", title)
            g = int(m.group(1)) if m else 0
            draws += 1
            gold += g
            prizes.append(title or "未中奖")
            print("    [OK] 第 %d 次抽奖: %s" % (i, title or "未中奖"))
            time.sleep(0.8)
        try:
            t2 = self.lottery_times(lid) or {}
            after = int(t2.get("show_remain") or t2.get("day_remain") or t2.get("all_remain") or -1)
            print("    [*] 抽奖次数: %d -> %s (本次抽 %d)" % (remain_before, after, draws))
            if after >= 0 and after == remain_before and draws > 0:
                print("    [!] 次数未变化: 抽奖请求没有真正消耗次数，结果不可信")
        except Exception:
            pass
        return draws, gold, prizes

    def get_optionp_list(self, activity_id=None):
        """获取进行中的任务活动(每日阅读任务列表)"""
        return self.api_get("/api/aoslearnfoot/_optionp_list",
                            {"activity_id": activity_id or ACTIVITY_ID})

    def get_module_point(self, module_id, activity_id):
        """查询活动积分余额: GET /aosbasemodule/module-point/self"""
        try:
            return self.api_get("/api/aosbasemodule/module-point/self",
                                {"module_id": module_id, "activity_id": activity_id})
        except Exception:
            return None

    def report_event(self, event, action, brief, module_id, content_id=0,
                     duration=0, title="", page_path="module-study/home/home",
                     need_stat=1, need_task=0):
        """行为埋点: POST /aosstat/_event_sub (上报阅读时长/签到等)
        need_task=1 表示该行为会触发任务统计(签到提交 signinTake 就是 1)"""
        body = {
            "_need_stat": need_stat, "_need_task": need_task, "_need_behavior": 1,
            "event": event, "action": action, "brief": brief,
            "client_type": 1, "module_id": str(module_id),
            "content_id": content_id, "num": 1, "duration": duration,
            "column_id": 0, "column_title": "", "title": title,
            "device_token": self.device_token,
            "user_id": self.user_id,
            "user_name": self.phone or "",
            "phone_num": self.phone or "",
            "page_path": page_path, "version": "1.0.0", "network": "wifi",
            "client_model": "android", "system_version": "Android 12",
            "resolution": "", "baidu_longitude": "", "baidu_latitude": "",
            "longitude": 0, "latitude": 0, "province": "", "city": "",
            "area": "", "street": "", "address": "",
        }
        h = self.api_headers()
        h["X-Requested-With"] = X_REQUESTED_WITH
        h["Content-Type"] = "application/json"
        try:
            r = self.http.post(API_BASE + "/api/aosstat/_event_sub", body,
                               headers=h, timeout=self.timeout)
            return self._check(r)
        except Exception:
            return None

    def get_optionp_detail(self, option_id):
        return self.api_get("/api/aoslearnfoot/optionp_detail", {"id": option_id})

    def get_task_list(self, module_id, activity_id, offset=0, count=30):
        return self.api_get("/api/aosbasemodule/_task_list", {
            "offset": offset, "count": count,
            "module_id": module_id, "activity_id": activity_id,
        })

    def task_create(self, task_id):
        return self.api_post("/api/aosbasemodule/task_create", {"task_id": task_id})

    def task_done(self, task_record_id, afs_tokenid="", collect_info=""):
        return self.api_post("/api/aosbasemodule/task_done", {
            "task_record_id": task_record_id,
            "collect_info": collect_info,
            "afs_tokenid": afs_tokenid,
            "device_token": self.device_token,
        })

    def get_user_info(self):
        return self.api_get("/api/aosbase/user_info")

    # ---------------- 阅读足迹打卡(cyy 草原云侧) ----------------

    # ---------------- 文章页真实上报链路(2026-10 第七期抓包还原) ----------------
    #  打开文章(WebView) -> informationInfoFront -> addfootprint -> incNum
    #  -> 停留满 rule.time_limit(60s) -> complateReading -> editPoint(加积分)
    # --------------------------------------------------------------------------

    def add_footprint(self, article_id, title, news_url="", article_type="1"):
        """阅读足迹打卡: POST /fcpublic/Memberfootprint/addfootprint
        真实App为 x-www-form-urlencoded + okhttp 4.7.6 + tm 头"""
        if not self.app_user_token:
            raise ApiError("缺少 app_user_token, 无法打卡(用 --app-user-token 传入)")
        param_str = json.dumps({"ext_url": 0, "information_id": 0, "pic_type": 0},
                               separators=(",", ":"), ensure_ascii=False)
        form = {
            "article_id": article_id,
            "member_id": self.member_id,
            "title": title or "",
            "intro": title or "",
            "app_id": "fcinformation",
            "native": 1,
            "paramStr": param_str,
            "article_type": article_type,
        }
        ts = str(int(time.time() * 1000))
        headers = {
            "token": self.app_user_token,
            "user-agent": OKHTTP_UA,
            "tmencrypt": "1",
            "tmencryptkey": secrets.token_hex(16),
            "tmrandomnum": tm_random_string(),
            "tmtimestamp": ts,
            "content-type": "application/x-www-form-urlencoded",
        }
        r = self.http.post_raw(CYY_BASE + "/fcpublic/Memberfootprint/addfootprint",
                               urllib.parse.urlencode(form, encoding="utf-8"),
                               headers=headers, timeout=self.timeout)
        try:
            j = r.json()
        except Exception:
            raise HttpError("打卡响应异常: HTTP %d" % r.status)
        if j.get("code") == 500 and "重复" in (j.get("msg") or ""):
            return {"footprint_id": "", "repeat": True}   # 已打过卡, 视为成功
        if j.get("code") != 200:
            raise ApiError("打卡失败: %s" % j.get("msg"))
        return j.get("data")

    def inc_num(self, article_id, words="scan_num", matrix_id=0):
        """文章浏览量+1: POST /fcinformation/information/incNum"""
        if not self.app_user_token:
            raise ApiError("缺少 app_user_token, 无法上报浏览量")
        body = {"words": words, "information_id": str(article_id),
                "matrix_id": matrix_id, "member_id": self.member_id}
        headers = {
            "token": self.app_user_token,
            "guid": str(uuid.uuid4()),
            "user-agent": WEBVIEW_UA,
            "content-type": "application/json; charset=utf-8",
            "x-requested-with": X_REQUESTED_WITH,
        }
        r = self.http.post(CYY_BASE + "/fcinformation/information/incNum", body,
                           headers=headers, timeout=self.timeout)
        try:
            j = r.json()
        except Exception:
            raise HttpError("incNum 响应异常: HTTP %d" % r.status)
        if j.get("code") != 200:
            raise ApiError("incNum 失败: %s" % j.get("msg"))
        return j.get("data")

    def information_info_front(self, article_id):
        """拉取文章详情(与真实文章页一致): GET informationInfoFront"""
        if not self.app_user_token:
            return None
        qs = urllib.parse.urlencode({"information_id": article_id,
                                     "member_id": self.member_id,
                                     "area_code": 0, "plate_id": 0})
        headers = {
            "token": self.app_user_token,
            "guid": str(uuid.uuid4()),
            "user-agent": WEBVIEW_UA,
            "content-type": "application/json; charset=utf-8",
            "x-requested-with": X_REQUESTED_WITH,
        }
        try:
            r = self.http.get(CYY_BASE + "/fcinformation/information/informationInfoFront?" + qs,
                              headers=headers, timeout=self.timeout)
            j = r.json()
            return (j.get("data") if j.get("code") == 200 else None)
        except Exception:
            return None

    def edit_point(self, article_id, read_time=0, activity=1):
        """阅读加积分(真正发金币的接口): POST /fcpublic/memberpoint/editPoint
        签名: Authorization = md5(时间戳ms + "sobey@2021" + member_id), 另带 Time 头
        返回: {"point":5, "datas":[{"point":5,"extend":"fcinformation_article_readscore"}]}
        """
        if not self.app_user_token:
            raise ApiError("缺少 app_user_token, 无法上报积分")
        ts = str(int(time.time() * 1000))
        sign = md5(ts + "sobey@2021" + str(self.member_id))
        body = {
            "from_component": "fcinformation",
            "article_id": str(article_id),
            "type": 1,
            "read_time": int(read_time),
        }
        if activity:
            body["activity"] = activity
        headers = {
            "token": self.app_user_token,
            "Authorization": sign,
            "Time": ts,
            "user-agent": WEBVIEW_UA,
            "content-type": "application/json; charset=utf-8",
            "x-requested-with": X_REQUESTED_WITH,
        }
        r = self.http.post(CYY_BASE + "/fcpublic/memberpoint/editPoint", body,
                           headers=headers, timeout=self.timeout)
        try:
            j = r.json()
        except Exception:
            raise HttpError("editPoint 响应异常: HTTP %d" % r.status)
        if j.get("code") == 500 and "已增加过积分" in (j.get("msg") or ""):
            return {"point": 0, "repeat": True}    # 已领过, 视为成功
        if j.get("code") != 200:
            raise ApiError("editPoint 失败: %s" % (j.get("msg") or j.get("code")))
        return j.get("data")

    def complete_reading(self, article_id):
        """上报阅读完成(60秒倒计时结束信号): POST /fcpublic/yundian/complateReading"""
        if not self.app_user_token:
            raise ApiError("缺少 app_user_token, 无法上报阅读完成")
        body = {"content_id": article_id, "member_id": self.member_id}
        headers = {
            "token": self.app_user_token,
            "guid": str(uuid.uuid4()),
            "User-Agent": "4.7.0 TMProject",
        }
        r = self.http.post(CYY_BASE + "/fcpublic/yundian/complateReading",
                           body, headers=headers)
        try:
            j = r.json()
        except Exception:
            raise HttpError("上报阅读完成响应异常: HTTP %d" % r.status)
        if j.get("code") != 200:
            raise ApiError("上报阅读完成失败: %s" % (j.get("msg") or j))
        return j.get("data")

    # ---------------- 阅读模拟 ----------------

    def parse_rule(self, rule):
        """解析任务规则, 提取文章信息"""
        try:
            rule = rule if isinstance(rule, dict) else json.loads(rule or "{}")
        except Exception:
            return {}
        import re
        news_url = (rule.get("news_id") or "").strip()
        m = re.search(r"ArticleDetail(\d+)", news_url)
        article_id = int(m.group(1)) if m else 0
        title = (rule.get("content_info") or {}).get("title") or ""
        return {"news_url": news_url, "article_id": article_id,
                "title": title, "action": rule.get("action") or ""}

    def build_article_url(self, news_id, second=60):
        """构造与真实App一致的文章页URL:
        .../mobile/?t=ArticleDetail<id>#/ArticleDetail/<id>/<member_id>?activity=1&second=60&fc_token=<token>
        文章页JS读到 activity 参数后启动倒计时(second), 归零才上报 completeReading"""
        import re
        news_id = (news_id or "").strip()
        if not news_id.startswith("http"):
            return ""
        base = news_id.split("#")[0]
        m = re.search(r"ArticleDetail(\d+)", news_id)
        art_id = m.group(1) if m else ""
        frag = "#/ArticleDetail/%s/%s?activity=1&second=%d" % (art_id, self.member_id, second)
        if self.app_user_token:
            frag += "&fc_token=%s" % self.app_user_token
        return base + frag

    def simulate_read(self, rule, read_seconds=0, deadline_ts=None):
        """访问任务文章并停留到 deadline(或 read_seconds 秒), 返回实际停留秒数
        deadline_ts: 由调用方给出的"最早可完成任务"时间戳(用于满足 rule.time_limit)"""
        import re
        if not rule:
            return 0
        try:
            rule = rule if isinstance(rule, dict) else json.loads(rule)
        except Exception:
            return 0
        news_id = (rule.get("news_id") or "").strip()
        action = rule.get("action") or ""
        m = re.search(r"second=(\d+)", news_id)
        url_second = int(m.group(1)) if m else 60
        need = read_seconds or url_second
        if news_id.startswith("http"):
            try:
                full_url = self.build_article_url(news_id, url_second)
                self.http.get(full_url, headers={
                    "User-Agent": WEBVIEW_UA,
                    "Accept-Language": "zh-Hans-CN;q=1",
                    "X-Requested-With": X_REQUESTED_WITH,
                }, timeout=15)
                print("  [*] 已打开文章页: %s" % full_url[:110])
            except Exception as e:
                print("  [warn] 文章页访问失败: %s" % e)
        print("  [*] 阅读文章 %d 秒 (action=%s)..." % (need, action))
        t0 = time.time()
        step = 10
        left = need
        while left > 0:
            time.sleep(min(step, left))
            left -= step
            print("  [*] 已阅读 %d 秒, 剩余约 %d 秒" % (int(time.time() - t0), max(left, 0)))
        # 若调用方指定了最早完成时间(活动 time_limit), 继续等到该时刻
        if deadline_ts:
            while time.time() < deadline_ts:
                gap = deadline_ts - time.time()
                time.sleep(min(5, gap))
            print("  [*] 已满足活动最短阅读时长要求(累计 %d 秒)" % int(time.time() - t0))
        return int(time.time() - t0)

    # ---------------- 滑块验证码(暂未自动识别) ----------------

    def get_captcha(self):
        """获取滑块验证码图片与token"""
        url = API_BASE + "/api/basemodule/_captcha_get?" + urllib.parse.urlencode({
            "once": guid32(),
            "referer": H5_DOMAIN + "/module-study/pass-detail/pass-detail",
            "timestamp": int(time.time()),
            "type": 1,
            "signature": "",   # 此处 signature 由其他SDK生成, 可抓包替换
        })
        r = self.http.get(url, headers=self.api_headers())
        return self._check(r)

    def solve_captcha_auto(self, rounds=3):
        """自动滑块验证码求解: 返回 afs_tokenid
        逆向自前端 yundian-slide-captcha 组件:
          _captcha_get -> 拼图缺口识别 -> _captcha_check -> intelverifcode_check
        单张图判位不准很常见（背景图缺口和拼图块颜色接近），所以换图重试 rounds 轮。
        """
        last = None
        for i in range(1, max(1, rounds) + 1):
            try:
                return self._solve_captcha_once()
            except ApiError as e:
                last = e
                print("    [warn] 滑块第 %d/%d 轮失败: %s" % (i, rounds, e))
                time.sleep(1)
        raise ApiError("滑块 %d 轮全部失败: %s" % (rounds, last))

    def _solve_captcha_once(self):
        """单张验证码图的完整求解流程（失败则抛 ApiError，由上层换图重试）"""
        if not HAS_PIL:
            raise ApiError("需要 pillow/numpy 才能自动求解滑块(安装: pip install pillow numpy)")

        def _aes_cbc_encrypt(plaintext):
            """AES-CBC-256(兼容前端 CryptoJS)"""
            if HAS_CRYPTO:
                cipher = AES.new(CAPTCHA_AES_KEY, AES.MODE_CBC, CAPTCHA_AES_IV)
                return cipher.encrypt(pad(plaintext, 16))
            # 纯python兜底
            return _pure_aes_cbc_encrypt(plaintext)

        def _aes_encrypt_b64(obj, url_quote=False):
            text = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            b = base64.b64encode(_aes_cbc_encrypt(text)).decode()
            return urllib.parse.quote(b) if url_quote else b

        def _http_get(url, headers=None, timeout=30):
            # 必须走 self.http（带代理），否则滑块图片会从服务器真实 IP 下载，
            # 同一账号出现两套出口 IP，反而更容易被判异常
            r = self.http.get(url, headers=headers, timeout=timeout)
            return r.body_bytes

        def _http_post_json(url, data, headers=None, timeout=30):
            h = {"Content-Type": "application/json",
                 "Origin": H5_DOMAIN, "Referer": H5_DOMAIN + "/",
                 "Accept": "*/*"}
            if headers:
                h.update(headers)
            # post_raw 直接发已序列化字符串, 避免 self.http.post 再 json.dumps 一次
            r = self.http.post_raw(url, json.dumps(data, ensure_ascii=False),
                                   headers=h, timeout=timeout)
            return json.loads(r.text())

        def _random_string(n):
            alphabet = "twxyz2345678"
            return "".join(random.choice(alphabet) for _ in range(n))

        def _find_gap(bg_img, block_img):
            """返回缺口左上角 x (自然像素坐标): NCC模板匹配 + 亮度低谷"""
            bg = np.asarray(bg_img.convert("RGB"), dtype=np.float64)
            rgba = np.asarray(block_img.convert("RGBA"), dtype=np.float64)
            alpha = rgba[:, :, 3:4] / 255.0
            piece = rgba[:, :, :3]
            bw = rgba.shape[1]
            h, W = bg.shape[0], bg.shape[1]
            scores = []
            for x in range(0, W - bw + 1):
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

        def _build_track(target_x, width):
            """生成类人手拖拽轨迹: 每100ms采样, 长度<=100"""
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

        referer = H5_DOMAIN + "/module-study/pass-detail/pass-detail"
        now = int(time.time())
        params = {"once": _random_string(10), "referer": referer,
                  "timestamp": now, "type": "1"}
        sig = _aes_encrypt_b64(params, url_quote=True)
        url = API_BASE + "/api/basemodule/_captcha_get?" + urllib.parse.urlencode({
            "once": params["once"], "referer": referer,
            "timestamp": now, "type": "1", "signature": sig})

        headers = self.api_headers()
        # 滑块接口与原版求解器完全一致: 仅保留 Access-* 头
        captcha_headers = {
            "Access-Token": headers["Access-Token"],
            "Access-User-Id": headers["Access-User-Id"],
            "Access-T-Id": headers["Access-T-Id"],
            "Access-T-Id-In": headers["Access-T-Id-In"],
            "Access-Api-Unique-Token": "1",
            "Access-Wxclient-Type": "wx_app",
            "Access-Api-Signature": headers["Access-Api-Signature"],
            "Access-Api-Dt": headers["Access-Api-Dt"],
        }
        headers = captcha_headers
        raw = _http_get(url, headers=headers)
        j = json.loads(raw.decode("utf-8"))
        if j.get("code") != "0":
            raise ApiError("获取验证码失败: %s" % j)
        data = j["data"]
        token = data["token"]
        bg_url = data["background"]
        blk_url = data["block"]

        bg = Image.open(BytesIO(_http_get(bg_url)))
        blk = Image.open(BytesIO(_http_get(blk_url)))

        x_max, x_bright, scores = _find_gap(bg, blk)
        bg_w = bg.width
        width = bg_w
        bw = blk.width

        # 候选位置：NCC 前几个峰 + 亮度低谷 + NCC 最低点（峰之间至少隔半个拼图宽）
        peaks = []
        for idx in np.argsort(scores)[::-1]:
            idx = int(idx)
            if idx + bw > bg_w:          # 拼图放不下的位置直接排除
                continue
            if all(abs(idx - p) > max(8, bw // 2) for p in peaks):
                peaks.append(idx)
            if len(peaks) >= 4:
                break
        candidates, seen = [], set()
        for name, x in ([("ncc_peak%d" % (i + 1), p) for i, p in enumerate(peaks)]
                        + [("bright_min", x_bright), ("ncc_min", int(np.argmin(scores)))]):
            if x in seen:
                continue
            seen.add(x)
            candidates.append((name, x))
        for name, x in candidates:
            if x < 0 or x + bw > bg_w:
                continue
            print("    [*] 尝试 %s: x=%d" % (name, x))
            track = _build_track(x, width)
            payload = {"x": x, "width": width, "track": track}
            enc = _aes_encrypt_b64(payload)
            check_body = {"token": token, "data": enc,
                          "referer": referer, "type": "1"}
            try:
                r = _http_post_json(API_BASE + "/api/basemodule/_captcha_check",
                                    check_body, headers=headers)
            except Exception as e:
                print("    [warn] check异常: %s" % e)
                continue
            if r.get("code") == "0" and r.get("data", {}).get("result"):
                validate = r["data"]["token"]
                print("    [OK] 滑块验证通过, validate=%s..." % validate[:24])
                iv = _http_post_json(API_BASE + "/api/aosbasemodule/intelverifcode_check",
                                     {"validate": validate, "verif_type": 3,
                                      "afs_uuid": "", "source": "yundian"},
                                     headers=headers)
                if iv.get("code") == "0":
                    tokenid = iv["data"]["tokenid"]
                    print("    [OK] 智能验证通过, afs_tokenid=%s" % tokenid)
                    return tokenid
                else:
                    print("    [warn] intelverifcode_check: %s" % iv)
            else:
                print("    [x] %s" % (r.get("msg") or r))
        raise ApiError("全部候选位置验证失败")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def parse_args():
    ap = argparse.ArgumentParser(description="草原云 每日阅读任务 自动完成")
    ap.add_argument("--token", default=os.environ.get("CAOYUAN_TOKEN", ""),
                    help="access_token (从 token.txt / 环境变量 CAOYUAN_TOKEN 读取)")
    ap.add_argument("--account", default="", help="手机号账号(配合 --password 直接账密登录)")
    ap.add_argument("--password", default=os.environ.get("CAOYUAN_PASSWORD", ""),
                    help="登录密码(配合 --account)")
    ap.add_argument("--code", default="", help="短信验证码(send=只发码, 否则验证码登录)")
    ap.add_argument("--app-user-token", default="", help="原生App登录令牌 app_user_token(打卡用)")
    ap.add_argument("--phone", default="", help="手机号(配合 --app-user-token)")
    ap.add_argument("--user-id", type=int, default=0, help="登录用户ID")
    ap.add_argument("--member-id", type=int, default=0, help="草原云会员ID(打卡用, 默认取 ori_user_id)")
    ap.add_argument("--user-name", default="", help="登录用户名")
    ap.add_argument("--activity", default=os.environ.get("CAOYUAN_ACTIVITY", ACTIVITY_ID),
                    help="活动ID(第七期=11106679)")
    ap.add_argument("--read-seconds", type=int, default=DEFAULT_READ_SECONDS,
                    help="单篇阅读时长(秒), 默认65; 低于活动time_limit会自动上调")
    ap.add_argument("--signin-activity", type=int, default=0,
                    help="每日签到活动ID, 默认0=自动探测(第七期=10609043)")
    ap.add_argument("--only-signin", action="store_true",
                    help="只做每日签到, 跳过阅读任务")
    ap.add_argument("--max-tasks", type=int, default=0, help="最多完成任务数(0=全部未完成)")
    ap.add_argument("--device-token", default="", help="设备token(抓包值, 可复用)")
    ap.add_argument("--api-dt", default="", help="Access-Api-Dt(抓包值, 可复用)")
    ap.add_argument("--afs-token", default="", help="智能验证tokenid(手动验证后传入)")
    ap.add_argument("--task-id", type=int, default=0, help="只做指定任务ID(调试用)")
    ap.add_argument("--only-undone", action="store_true", default=True,
                    help="只做未完成任务(默认)")
    ap.add_argument("--no-signin", action="store_true", default=False,
                    help="跳过每日签到")
    ap.add_argument("--proxy", default=os.environ.get("CAOYUAN_PROXY", ""),
                    help="代理 ip:port (默认每次运行自动获取)")
    ap.add_argument("--no-proxy", action="store_true", default=False,
                    help="不使用代理")
    return ap.parse_args()


def read_token_file():
    """读取 token.txt, 支持多账号格式:
    每行: access_token # 手机号 # 密码   (token和备注用 # 分隔, 可只写token)
    返回: 第一个有效账号的 dict 列表
    """
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "token.txt")
    accounts = []
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                parts = [x.strip() for x in line.split("#")]
                acc = {"token": parts[0].strip()}
                if len(parts) > 1:
                    acc["phone"] = parts[1]
                if len(parts) > 2:
                    acc["password"] = parts[2]
                accounts.append(acc)
    return accounts


def read_account_file():
    """从 账号.txt 读取账号列表:
    每行: 手机号 或 手机号#密码 或 token#手机号#密码
    """
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "账号.txt")
    accounts = []
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                parts = [x.strip() for x in line.split("#")]
                acc = {"token": "", "phone": parts[0], "password": ""}
                if len(parts) > 1:
                    # 若第一个字段像 token(长串非手机号), 则按 token#手机号#密码 解析
                    if len(parts[0]) > 20 and not (len(parts[0]) == 11 and parts[0].isdigit()):
                        acc["token"] = parts[0]
                        acc["phone"] = parts[1] if len(parts) > 1 else ""
                        if len(parts) > 2:
                            acc["password"] = parts[2]
                    else:
                        acc["password"] = parts[1]
                if acc["phone"]:
                    accounts.append(acc)
    return accounts


def save_token_line(access_token, phone="", password=""):
    """把账号追加保存到 token.txt (带备注 #手机号#密码)"""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "token.txt")
    lines = []
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            lines = [l for l in f.read().splitlines() if l.strip()]
    # 同手机号去重更新
    new_line = access_token
    if phone:
        new_line += " # %s" % phone
        if password:
            new_line += " # %s" % password
    kept = [l for l in lines if phone not in l] if phone else [l for l in lines
                                                               if access_token not in l]
    kept.append(new_line)
    with open(p, "w", encoding="utf-8") as f:
        f.write("\n".join(kept) + "\n")


def main():
    args = parse_args()

    # 账号列表: 优先 --account/--password; 否则从 账号.txt 读取; 最后回退 token.txt
    accounts = []
    if args.account and args.password:
        accounts.append({"phone": args.account, "password": args.password, "token": ""})
    elif args.account:
        # 指定手机号, 从 账号.txt / token.txt 找对应行的密码/token
        for acc in read_account_file() + read_token_file():
            if acc.get("phone") == args.account:
                accounts.append(acc)
        if not accounts:
            accounts.append({"phone": args.account, "password": args.password, "token": ""})
    else:
        accounts = read_account_file()
        if not accounts:
            accounts = read_token_file()

    if not accounts:
        print("[!] 没有可用账号: 用 --account/--password, 或在 账号.txt 填写")
        return 1

    print("[*] 共 %d 个账号" % len(accounts))

    # 代理: 默认直连; 仅当显式 --proxy 或环境变量 CAOYUAN_PROXY 时使用
    proxy = args.proxy
    if proxy:
        print("[*] 使用代理: %s" % proxy)

    for acc in accounts:
        print("[*] 开始账号: %s" % (acc.get("phone") or acc["token"][:20]))
        try:
            rc = run_one_account(acc, args, proxy)
        except SystemExit:
            raise
        except Exception as e:
            print("[!] 账号 %s 异常: %s" % (acc.get("phone"), e))
        print()
    return 0


def do_signin_flow(client, args):
    """每日签到完整流程(依据 2026-10 第七期抓包还原):
      活动详情 -> signinClick埋点 -> user_times -> ac_sub提交 -> signinTake埋点
      -> 复查 user_times / 签到人数 / 金币总额
    返回 dict: {"ok": bool, "gold": n, "times": n, "msg": str}
    """
    result = {"ok": False, "gold": 0, "times": 0, "msg": ""}

    # 1. 选定签到活动(自动探测仍在期内的那一期)
    forced = getattr(args, "signin_activity", 0)
    detail = None
    activity_id = None
    if forced:
        activity_id = str(forced)
        try:
            detail = client.get_signin_detail(activity_id)
        except Exception:
            detail = None
    def _expired(d):
        if not isinstance(d, dict):
            return False
        st, et = int(d.get("start_time") or 0), int(d.get("end_time") or 0)
        now = int(time.time())
        return bool((et and et < now) or (st and st > now))

    # 手动指定的活动若已过期/未开始, 自动回退到仍在期内的那一期
    if not detail or _expired(detail):
        if detail and _expired(detail):
            print("    [!] 指定签到活动 %s 已过期, 自动切换..." % activity_id)
        activity_id, detail = client.pick_signin_activity()
    if not activity_id:
        print("    [!] 未找到进行中的签到活动, 跳过签到")
        result["msg"] = "无可用签到活动"
        return result

    if isinstance(detail, dict):
        title = detail.get("title") or ""
        st = detail.get("start_time") or 0
        et = detail.get("end_time") or 0
        import datetime
        fmt = lambda ts: datetime.datetime.fromtimestamp(int(ts)).strftime("%m-%d %H:%M") if ts else "-"
        print("    [*] 签到活动: %s (id=%s, %s ~ %s)" % (title, activity_id, fmt(st), fmt(et)))
        if _expired(detail):
            print("    [!] 该签到活动不在活动期内, 跳过")
            result["msg"] = "活动已结束"
            return result

    # 2. 签到浏览埋点(signinClick)
    try:
        client.report_event("signinClick", "click", "签到浏览",
                            module_id=SIGNIN_MODULE_ID, content_id=int(activity_id),
                            title=(detail or {}).get("title") or "",
                            page_path="module-signin/home/home")
    except Exception:
        pass

    # 3. 查询当前签到次数
    try:
        times = client.signin_times(activity_id)
        if isinstance(times, dict):
            print("    [*] 签到状态: day_remain=%s all_remain=%s" % (
                times.get("day_remain"), times.get("all_remain")))
    except Exception as e:
        print("    [warn] 签到次数查询失败: %s" % e)

    # 4. 提交签到(该活动 verif_code=0, 无需滑块; 失败提示需要验证时再解)
    r = None
    try:
        r = client.signin(activity_id, afs_tokenid=client.afs_tokenid or "")
    except ApiError as e:
        msg = str(e)
        # 1007 = 今天已经签过了（每日限 1 次），不是故障，别记成签到失败
        if "1007" in msg or "已签到" in msg:
            print("    [*] 今日已签到(code=1007)，无需重复提交")
            result.update({"ok": True, "gold": 0, "times": 0, "already": True})
            # 已签到时也取一次金币余额(user_info.gold)，战报里能显示余额
            try:
                u = client.get_user_info()
                if isinstance(u, dict) and u.get("gold") is not None:
                    result["total"] = int(u.get("gold") or 0)
            except Exception:
                pass
            return result
        if ("验证" in msg or "4001" in msg) and not getattr(args, "afs_token", ""):
            print("    [*] 签到需滑块验证, 尝试自动破解...")
            try:
                tokenid = client.solve_captcha_auto()
                if tokenid:
                    client.afs_tokenid = tokenid
                    r = client.signin(activity_id, afs_tokenid=tokenid)
                else:
                    print("    [x] 自动验证失败")
            except Exception as e2:
                print("    [warn] 破解失败: %s" % e2)
        if r is None:
            print("    [*] 签到未成功: %s" % msg)
            result["msg"] = msg
            return result

    if not isinstance(r, dict):
        r = {}
    gold = r.get("gold") or 0
    integral = r.get("integral") or 0
    times_n = r.get("times") or 0
    print("    [OK] 签到成功! 金币+%s 积分+%s (第 %s 次)" % (gold, integral, times_n))
    result.update({"ok": True, "gold": gold, "times": times_n})

    # 5. 签到提交埋点(signinTake, 会触发任务统计)
    try:
        client.report_event("signinTake", "take", "签到提交",
                            module_id=SIGNIN_MODULE_ID, content_id=int(activity_id),
                            page_path="module-signin/home/home",
                            need_stat=0, need_task=1)
    except Exception:
        pass

    # 6. 复查 + 签到人数 + 金币总额
    try:
        t2 = client.signin_times(activity_id)
        if isinstance(t2, dict):
            print("    [*] 签到后: day_remain=%s all_remain=%s" % (
                t2.get("day_remain"), t2.get("all_remain")))
    except Exception:
        pass
    try:
        cnt = client.get_signin_count(activity_id)
        if isinstance(cnt, dict):
            print("    [*] 今日签到人数: %s" % cnt.get("today_take_people_num"))
    except Exception:
        pass
    try:
        u = client.get_user_info()
        if isinstance(u, dict) and u.get("gold") is not None:
            print("    [*] 金币余额: %s" % u.get("gold"))
            result["total"] = int(u.get("gold") or 0)
    except Exception:
        pass

    # 7. 提示下一次 / 阶段大奖(连续7/14/21/28天各100金币)
    try:
        awards = client.signin_awards(activity_id)
        if awards and times_n:
            nxt = int(times_n) + 1
            if nxt in awards:
                print("    [*] 明日连续第 %s 天, 可得金币 %s" % (nxt, awards[nxt]))
                result["next_gold"] = awards[nxt]
            for big in (7, 14, 21, 28):
                if big > int(times_n) and big in awards:
                    print("    [*] 距连续 %s 天大奖(%s金币)还差 %s 天" % (
                        big, awards[big], big - int(times_n)))
                    result["big_days"] = big
                    result["big_gold"] = awards[big]
                    result["big_left"] = big - int(times_n)
                    break
    except Exception:
        pass

    return result


def run_one_account(acc, args, proxy="", stats=None):
    """跑一个账号。stats 传入 dict 时会把统计写进去，供最后汇总推送用"""
    if stats is None:
        stats = {}
    token = acc.get("token") or args.token
    phone = acc.get("phone") or ""
    password = acc.get("password") or ""
    stats.update({"phone": phone, "note": acc.get("note") or "", "proxy": proxy,
                  "nick": "", "signin": {}, "read_done": 0, "read_total": 0,
                  "read_gold": 0, "done_before": None, "err": ""})

    client = CaoyuanClient(
        access_token=token,
        user_id=args.user_id,
        device_token=args.device_token,
        access_api_dt=args.api_dt,
        app_user_token=args.app_user_token,
        member_id=args.member_id,
        proxy=proxy,
    )

    # 账密登录: memberLogin -> app_user_token -> access_token
    if phone and password:
        print("[*] 账号密码登录: %s" % phone)
        client.login_by_password(phone, password)
        if client.access_token:
            save_token_line(client.access_token, phone, password)
        if not args.user_id:
            args.user_id = client.user_id

    # 验证码登录: 发送验证码 -> 输入验证码 -> memberLogin(state=1)
    if phone and args.code == "send":
        print("[*] 发送验证码到: %s" % phone)
        client.send_sms_code(phone)
        return 0
    if phone and args.code:
        print("[*] 验证码登录: %s" % phone)
        client.login_by_code(phone, args.code)
        if client.access_token:
            save_token_line(client.access_token, phone, password)
        if not args.user_id:
            args.user_id = client.user_id

    print("[*] 租户初始化...")
    client.tenant_init()
    t = client.tenant
    print("    appid=%s t_id=%s appkey=%s..." % (t["appid"], t["t_id"], t["appkey"][:8]))

    if args.app_user_token and not client.access_token:
        if not args.phone or not args.user_id:
            print("[!] 使用 --app-user-token 登录(无 token 时)需要 --phone 与 --user-id")
            return 1
        print("[*] 通过 app_user_token 登录...")
        client.login_by_app_user_token(args.app_user_token, args.phone,
                                       args.user_id, args.user_name)
        print("    access_token=%s" % client.access_token[:24] + "...")
        # 保存 token 供下次复用
        with open("token.txt", "w", encoding="utf-8") as f:
            f.write(client.access_token)

    if not client.access_token:
        print("[!] 缺少 access_token: 用 --token 传入, 或放入 token.txt, 或用 --app-user-token 登录")
        stats["err"] = "缺少 access_token"
        return 1

    # 获取 Access-Api-Dt 设备令牌 (格式 MMDD+32hex=36位, 当天有效, 按账号缓存)
    if not client.access_api_dt:
        import datetime
        today = datetime.date.today().strftime("%m%d")
        try:
            cache_file = client._dt_cache_file()
            if os.path.exists(cache_file):
                with open(cache_file, "r", encoding="utf-8") as f:
                    cached = f.read().strip()
                # 缓存必须是今天的日期前缀且长度正确
                if cached and cached.startswith(today) and len(cached) == 36:
                    client.access_api_dt = cached
                    print("[*] 使用缓存的 Access-Api-Dt: %s" % cached)
            if not client.access_api_dt:
                print("[*] 获取设备令牌 Access-Api-Dt...")
                dt = client.fetch_device_dt()
                print("    Access-Api-Dt: %s" % dt)
        except Exception as e:
            print("    [warn] 获取设备令牌失败: %s" % e)

    print("[*] 获取用户信息...")
    try:
        user = client.get_user_info()
        client.user_id = user.get("user_id") or client.user_id
        if not client.member_id:
            try:
                client.member_id = int(user.get("ori_user_id") or 0)
            except Exception:
                client.member_id = 0
        print("    用户: %s (id=%s, member_id=%s) 金币=%s" % (
            user.get("name"), client.user_id, client.member_id, user.get("gold")))
        stats["nick"] = str(user.get("name") or "")
        try:
            stats["gold_before"] = int(user.get("gold") or 0)
        except Exception:
            stats["gold_before"] = None
    except ApiError as e:
        print("[!] token 可能失效: %s" % e)
        stats["err"] = "登录态失效: %s" % e
        return 1

    # 每日签到: 活动ID自动探测(第七期 10609043), 含埋点与金币统计
    if not args.no_signin:
        try:
            sres = do_signin_flow(client, args)
            if isinstance(sres, dict):
                stats["signin"] = sres
        except ApiError as e:
            print("    [*] %s (已签到则忽略)" % e)
            stats["signin"] = {"ok": False, "msg": str(e)}
        except Exception as e:
            print("    [warn] 签到流程异常: %s" % e)
            stats["signin"] = {"ok": False, "msg": "签到异常: %s" % e}

    if getattr(args, "only_signin", False):
        print("[*] 仅签到模式, 跳过阅读任务")
        return 0

    print("[*] 获取任务活动...")
    # 依次探测候选活动ID(每期活动会换), 取第一个有进行中任务的
    activity_id = getattr(args, "activity", "") or ACTIVITY_ID
    candidates = [activity_id] + [x for x in ACTIVITY_IDS if x != activity_id]
    opts, opt, activity_id = None, None, None
    for aid in candidates:
        try:
            o = client.get_optionp_list(aid)
        except Exception as e:
            print("    [warn] 活动 %s 查询失败: %s" % (aid, e))
            continue
        if o:
            opts, activity_id = o, aid
            print("    [*] 命中活动 %s" % aid)
            break
    if not opts:
        print("[!] 当前没有进行中的任务活动")
        stats["err"] = "没有进行中的任务活动"
        return 1
    opt = opts[0]
    opt_id = opt["id"]
    module_id = opt["m_id"]
    print("    %s (option_id=%s, 任务数=%s)" % (opt["title"], opt_id, opt["task_num"]))

    detail = client.get_optionp_detail(opt_id)
    if not isinstance(detail, dict):
        detail = {}
    print("    今日已完成 %s/%s" % (detail.get("user_done_num"), detail.get("user_undone_num", 0) + (detail.get("user_done_num") or 0)))
    try:
        stats["done_before"] = int(detail.get("user_done_num") or 0)
    except Exception:
        stats["done_before"] = None

    # 活动规则: time_limit = 完成任务的最短阅读秒数(不足前端提示"阅读太快", 服务端也会拒)
    tl = client.time_limit(activity_id)
    print("    [*] 活动要求最短阅读时长: %d 秒" % tl)

    print("[*] 拉取任务列表...")
    tasks = client.get_task_list(module_id, opt_id)
    if not isinstance(tasks, list):
        tasks = []
    undone = [x for x in tasks if isinstance(x, dict) and not x.get("user_done")]
    if args.task_id:
        undone = [x for x in undone if x["id"] == args.task_id]
    print("    共 %d 个任务, 未完成 %d 个" % (len(tasks), len(undone)))
    stats["read_total"] = len(undone)
    if not undone:
        print("[*] 今日任务已全部完成, 无新任务可做")
        # 满勤不代表没次数: 手机上读过、或上次跑到一半中断, 抽奖次数会留在服务端
        if _qinglong_bool(_env_first("CAOYUAN_LOTTERY", "CYY_LOTTERY_ENABLE", default="1"), True):
            try:
                draws, gold, prizes = client.draw_lottery(activity_id)
                if draws:
                    wins = len([p for p in prizes if p and p != "未中奖"])
                    print("[*] 抽奖完成 %d 次，中奖 %d 次，金币 +%d" % (draws, wins, gold))
                    stats["lottery"] = {"draws": draws, "wins": wins, "gold": gold,
                                        "prizes": prizes[:5]}
            except Exception as e:
                print("[warn] 抽奖流程异常: %s" % e)
        print("[*] 收工")
        return 0

    limit = args.max_tasks or len(undone)
    # 单篇阅读时长: 取 max(配置值, 活动 time_limit+5), 保证一定过审
    read_seconds = args.read_seconds or DEFAULT_READ_SECONDS
    min_need = tl + 5
    if read_seconds < min_need:
        print("[*] 阅读时长 %ds 低于活动要求, 自动上调为 %ds" % (read_seconds, min_need))
        read_seconds = min_need
    ignore_limit = str(os.environ.get("CAOYUAN_IGNORE_TIMELIMIT", "0")).strip().lower() in (
        "1", "true", "yes", "on")
    if ignore_limit:
        read_seconds = args.read_seconds or 3
        print("[*] 已忽略活动最短时长限制(CAOYUAN_IGNORE_TIMELIMIT), 每篇 %ds" % read_seconds)

    done_count = 0
    captcha_streak = 0   # 连续多少篇卡在滑块
    skipped_claimed = 0  # 本设备/本号之前已领过，直接跳过（不是失败）
    for task in undone[:limit]:
        task_id = task["id"]
        title = task.get("title") or ""
        print("\n[+] 任务 #%s: %s" % (task_id, title))
        try:
            rule = task.get("rule") or {}
            if isinstance(rule, str):
                rule = json.loads(rule)
        except Exception:
            rule = {}

        # ---- 计时起点: 真实App在 task_create 后、跳文章页前记录 startTime ----
        t_start = time.time()

        # 1. 创建任务记录
        record_id = ""
        created = None
        try:
            created = client.task_create(task_id)
        except ApiError as e:
            if ("参数" in str(e) or "验证" in str(e)) and not client.afs_tokenid:
                print("    [*] 任务创建需滑块验证, 尝试自动破解...")
                tokenid = client.solve_captcha_auto()
                if tokenid:
                    client.afs_tokenid = tokenid
                    try:
                        created = client.task_create(task_id)
                    except ApiError as e2:
                        print("    [warn] 任务创建失败: %s" % e2)
                else:
                    print("    [x] 自动验证失败, 跳过该任务")
            else:
                print("    [warn] 任务创建失败: %s" % e)
        if isinstance(created, dict):
            record_id = created.get("task_record_id") or ""
            print("    任务记录: %s" % record_id)

        info = client.parse_rule(rule)
        article_id = info.get("article_id")

        # 2. 打开文章 + 拉取详情(与真实文章页一致)
        if article_id:
            client.information_info_front(article_id)

        # 3. 阅读足迹打卡 + 浏览量+1
        if article_id:
            try:
                r = client.add_footprint(article_id, info.get("title") or title,
                                         info.get("news_url", ""))
                print("    打卡成功 footprint_id=%s%s" % (
                    r.get("footprint_id"), "(重复)" if r.get("repeat") else ""))
            except ApiError as e:
                print("    [warn] 打卡失败: %s" % e)
            try:
                client.inc_num(article_id)
            except ApiError as e:
                print("    [warn] 浏览量上报失败: %s" % e)

        # 4. 停留阅读(必须 >= 活动 time_limit, 否则判"阅读太快"不给奖励)
        deadline = None if ignore_limit else t_start + read_seconds
        waited = client.simulate_read(rule, read_seconds, deadline_ts=deadline)

        # 5. 倒计时结束 -> 上报阅读完成
        if article_id:
            try:
                client.complete_reading(article_id)
                print("    阅读完成上报成功")
            except ApiError as e:
                print("    [warn] 阅读完成上报失败: %s" % e)

            # 6. 上报阅读时长埋点(newsReadTime)
            try:
                client.report_event("newsReadTime", "readtime", "资讯阅读时长",
                                    module_id=41602, content_id=article_id,
                                    duration=waited, title=info.get("title") or title)
            except Exception:
                pass

            # 7. 领取阅读积分(真正加金币的接口, 需停留满时长后再报)
            already_claimed = False
            try:
                ep = client.edit_point(article_id, read_time=waited)
                if ep.get("repeat"):
                    print("    该文章积分已领取过(跳过)")
                    already_claimed = True
                else:
                    print("    [OK] 阅读积分 +%s" % (ep.get("point") or 0))
                    try:
                        stats["read_gold"] = stats.get("read_gold", 0) + int(ep.get("point") or 0)
                    except Exception:
                        pass
            except ApiError as e:
                print("    [warn] 积分领取失败: %s" % e)

            # 积分都领过了，task_done 必然报「同一设备只能完成一次任务」，不用再打接口
            if already_claimed:
                print("    [*] 本篇本设备已完成过，跳过（不计失败）")
                skipped_claimed += 1
                continue

        # 8. 完成任务(需 task_record_id; 活动开启滑块验证时先解出 afs_tokenid)
        if not record_id:
            print("    [OK] 无任务记录, 阅读打卡完成视为任务完成")
            done_count += 1
            continue

        def _finish(afs="", retry_left=1):
            """完成任务, 返回 (成功, 结果)"""
            try:
                res = client.task_done(record_id, afs_tokenid=afs)
                return True, res
            except ApiError as ex:
                return False, ex

        afs = args.afs_token or client.afs_tokenid
        captcha_dead = False
        ok, result = _finish(afs)
        if not ok and not args.afs_token:
            # 先解滑块, 仍失败且疑似时长不足则补足时长再试一次
            print("    [FAIL] %s" % result)
            try:
                tokenid = client.solve_captcha_auto()
                if tokenid:
                    client.afs_tokenid = tokenid
                    ok, result = _finish(tokenid)
            except Exception as e:
                print("    [warn] 滑块破解失败: %s" % e)
                captcha_dead = True
            if not ok and not ignore_limit:
                gap = tl + 5 - (time.time() - t_start)
                if gap > 0:
                    print("    [*] 疑似阅读时长不足, 补足 %d 秒后重试..." % (int(gap) + 1))
                    time.sleep(int(gap) + 1)
                    ok, result = _finish(client.afs_tokenid)

        if ok:
            res = result if isinstance(result, dict) else {}
            option = res.get("option") if isinstance(res.get("option"), dict) else {}
            lottery = res.get("lottery") if isinstance(res.get("lottery"), dict) else {}
            print("    [OK] 完成任务! 奖励: %s %s%s" % (
                option.get("goods_title") or "", option.get("title") or "",
                (" | 抽奖 x%s" % lottery.get("num")) if lottery.get("id") else ""))
            done_count += 1
            captcha_streak = 0
        else:
            print("    [x] 任务未能完成: %s" % result)
            # 1007「同一设备只能完成一次任务」= 这篇本设备已经做过，换个任务继续，别整号放弃
            if "同一设备" in str(result) or "已领取" in str(result):
                print("    [*] 本设备已完成过该任务，跳过本篇继续")
                skipped_claimed += 1
                continue
            if captcha_dead:
                # 滑块没解出来 -> 只跳过这一篇, 别把后面 9 篇一起扔掉
                captcha_streak += 1
                if captcha_streak >= 3:
                    print("    [x] 连续 %d 篇卡在滑块, 放弃本账号剩余任务" % captcha_streak)
                    break
                print("    [*] 跳过本篇, 继续下一篇（滑块连续失败 %d/3）" % captcha_streak)
                continue
            break

    # 阅读任务换来的抽奖次数全部抽掉(第八期新增: 每完成 1 篇送 1 次)
    if _qinglong_bool(_env_first("CAOYUAN_LOTTERY", "CYY_LOTTERY_ENABLE", default="1"), True):
        try:
            draws, gold, prizes = client.draw_lottery(activity_id)
            if draws:
                wins = len([p for p in prizes if p and p != "未中奖"])
                print("[*] 抽奖完成 %d 次，中奖 %d 次，金币 +%d" % (draws, wins, gold))
                stats["lottery"] = {"draws": draws, "wins": wins, "gold": gold,
                                    "prizes": prizes[:5]}
        except Exception as e:
            print("[warn] 抽奖流程异常: %s" % e)

    # 汇总积分余额
    try:
        mp = client.get_module_point(41602, activity_id)
        if isinstance(mp, dict):
            print("\n[*] 活动积分余额: %s" % mp.get("point"))
    except Exception:
        pass
    print("\n[*] 完成 %d/%d 个任务%s" % (
        done_count, limit,
        ("，%d 篇本设备已领过" % skipped_claimed) if skipped_claimed else ""))
    # 真实金币余额(以账户 gold 为准, 不信接口回执里的加号)
    try:
        u2 = client.get_user_info() or {}
        g2 = int(u2.get("gold") or 0)
        g1 = stats.get("gold_before")
        if g1 is not None:
            print("[*] 金币余额: %s -> %s (%+d)" % (g1, g2, g2 - int(g1)))
            stats["gold_after"] = g2
            stats["gold_delta"] = g2 - int(g1)
    except Exception as e:
        print("    [warn] 金币余额查询失败: %s" % e)

    stats["read_done"] = done_count
    return 0




def _looks_phone(s):
    return str(s).isdigit() and len(str(s)) == 11


def _split_account_line(line):
    """一行 -> 若干账号。兼容 手机号#密码[#备注] 与 平铺 手机号#密码#手机号#密码"""
    parts = [p.strip() for p in line.split("#")]
    parts = [p for p in parts if p]
    if len(parts) < 2:
        return []
    # 平铺写法: 第 3 段仍然是手机号 -> 两两配对
    if len(parts) >= 4 and len(parts) % 2 == 0 and _looks_phone(parts[2]):
        return [{"phone": parts[i], "password": parts[i + 1], "token": "", "note": ""}
                for i in range(0, len(parts) - 1, 2)]
    # 常规写法: 手机号#密码，# 之后的内容全部当备注(面板 js 的备注位)
    return [{"phone": parts[0], "password": parts[1], "token": "",
             "note": "#".join(parts[2:])}]


def _parse_accounts_text(raw):
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("&", "\n")   # 面板 js 用 & 分隔多账号
    accounts = []
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        accounts.extend(_split_account_line(line))
    return accounts


def _qinglong_read_accounts():
    """读取面板变量，两种写法自动兼容:

    面板草原云.js 那套（推荐，直接复用、无需新增变量）:
      CYY_ACCOUNT   手机号#密码#备注，多账号用换行或 & 分隔
    原版青龙那套:
      CAOYUAN_ACCOUNTS  手机号#密码，多账号换行分隔，也支持平铺
    也可用 CAOYUAN_ACCOUNT + CAOYUAN_PASSWORD 单账号。
    """
    for name in ("CAOYUAN_ACCOUNTS", "CYY_ACCOUNT", "cyy"):
        raw = str(os.environ.get(name, "") or "18961849736#qwe123#金色故事&18013400651#qwe123#仙气飘飘&18914167267#qwe123#蓝壳note8双开&18452411602#qwe123#银壳note8pro&13814929369#qwe123#mi15").strip()
        if raw:
            accounts = _parse_accounts_text(raw)
            if accounts:
                print("[*] 从 %s 读取到 %d 个账号" % (name, len(accounts)))
                return accounts

    phone = str(os.environ.get("CAOYUAN_ACCOUNT", "") or "").strip()
    pwd = str(os.environ.get("CAOYUAN_PASSWORD", "") or "").strip()
    if phone and pwd:
        return [{"phone": phone, "password": pwd, "token": "", "note": ""}]

    # 兜底: 读取脚本同目录下的 账号.txt / accounts.txt(每行: 手机号#密码)
    return _read_account_file()


def _read_account_file():
    """从脚本同目录的 账号.txt / accounts.txt 读取账号(每行: 手机号#密码)
    本机直接双击运行时用这个, 青龙环境优先用环境变量"""
    base = os.path.dirname(os.path.abspath(__file__)) or os.getcwd()
    for name in ("账号.txt", "accounts.txt"):
        path = os.path.join(base, name)
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except Exception:
            continue
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "#")
        tokens = [x.strip() for x in text.split("#") if x.strip()]
        accounts = []
        i = 0
        while i + 1 < len(tokens):
            accounts.append({"phone": tokens[i], "password": tokens[i + 1], "token": ""})
            i += 2
        if accounts:
            print("[*] 从 %s 读取到 %d 个账号" % (name, len(accounts)))
            return accounts
    return []


def _qinglong_bool(value, default=True):
    if value is None:
        return default
    return str(value).strip().lower() not in ("0", "false", "no", "off", "否", "关闭")


def _env_first(*names, default=""):
    """按顺序取第一个非空变量: 原版 CAOYUAN_* 优先，回落到面板 CYY_*"""
    for n in names:
        v = os.environ.get(n)
        if v is not None and str(v).strip() != "":
            return str(v).strip()
    return default


def _cyy_net_err(msg):
    """判断一条错误信息是不是「这条出口 IP 烂了」而不是「账号/配置有问题」。
    只有前者值得换代理重跑，后者换 IP 也是白跑。"""
    m = str(msg or "").lower()
    if not m:
        return False
    keys = ("timed out", "timeout", "超时", "网络错误", "urlopen", "connection",
            "remote end closed", "remote disconnected", "connection reset",
            "connection aborted", "eof occurred", "ssl", "tls", "proxy",
            "代理", "getaddrinfo", "temporary failure", "bad gateway",
            "502", "503", "504", "handshake")
    return any(k in m for k in keys)


def _looks_proxy_addr(value):
    """只有 ip:port / http://ip:port / socks5://host:port 算真代理。
    带 path 的是「提取接口」(品赞 .../core-extract?...)，不能直接当代理用。"""
    v = str(value or "").strip()
    if not v:
        return False
    hostpart = v.split("://")[-1]
    if "/" in hostpart:      # 有 path -> 提取接口
        return False
    return ":" in hostpart


# 一个账号跑 10 篇 ≈ 11 分钟，提取接口的有效期抬到 15 分钟才够覆盖全程
PROXY_TTL_MINUTES = 15


def _bump_proxy_minutes(api_url, minutes=PROXY_TTL_MINUTES):
    """把提取接口 URL 里的 minute=N 抬到 minutes（品赞默认给 1 分钟，跑不完一个号）"""
    if "minute=" in api_url:
        head, _, tail = api_url.partition("minute=")
        i = 0
        while i < len(tail) and tail[i].isdigit():
            i += 1
        if i:
            return head + "minute=%d" % minutes + tail[i:]
    sep = "&" if "?" in api_url else "?"
    return api_url + sep + "minute=%d" % minutes


def _find_ip_port(text):
    """从提取接口返回里挖出 ip:port（txt / json / 混合都认）"""
    for tok in str(text).replace(",", " ").replace("\n", " ").replace('"', " ").split():
        host, sep, port = tok.partition(":")
        if not sep or not port.isdigit():
            continue
        if host.count(".") == 3 and all(x.isdigit() for x in host.split(".")):
            return tok
    return ""


def fetch_proxy_from_api(api_url, minutes=PROXY_TTL_MINUTES, timeout=20):
    """从面板的代理提取接口拉一个 ip:port"""
    url = _bump_proxy_minutes(api_url, minutes)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "replace")
    except Exception as e:
        print("    [warn] 代理提取失败: %s" % e)
        return ""
    px = _find_ip_port(body)
    if not px:
        print("    [warn] 代理提取无 ip:port: %s" % body.strip()[:80])
    return px


def check_proxy_alive(proxy, timeout=15):
    """用代理访问一次草原云静态资源，确认出口真的通（不通就换一个）"""
    if not proxy:
        return False
    try:
        handler = urllib.request.ProxyHandler({"http": "http://" + proxy,
                                              "https": "http://" + proxy})
        opener = urllib.request.build_opener(handler)
        url = "%s/api/static_3/aossignin/_ac_detail/%s.json?id=%s" % (
            STATIC_BASE, DEFAULT_SIGNIN_ACTIVITY, DEFAULT_SIGNIN_ACTIVITY)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with opener.open(req, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 推送：跑完一轮发一张「战报」（面板里已配好的推送通道直接用，不用另填密钥）
# ---------------------------------------------------------------------------

def _mask_phone(p):
    p = str(p or "")
    return "%s****%s" % (p[:3], p[-4:]) if (len(p) == 11 and p.isdigit()) else (p or "-")


def _display_name(st):
    name = (st.get("note") or "").strip() or (st.get("nick") or "").strip()
    name = name.replace("🤪", "").replace("🌾", "").strip()
    return name or _mask_phone(st.get("phone"))


def _panel_db_path():
    for p in (os.environ.get("CAOYUAN_PANEL_DB"), "/app/Dumb-Panel/daidai.db",
              "/root/daidai-panel/Dumb-Panel/daidai.db"):
        if p and os.path.exists(p):
            return p
    return ""


def _load_push_channels():
    """从面板 db 读启用的推送通道，返回 [(type, cfg)]"""
    mode = _env_first("CAOYUAN_PUSH", default="auto").strip().lower()
    if mode in ("0", "off", "false", "no", "none"):
        return []
    db = _panel_db_path()
    if not db:
        print("[warn] 找不到面板 db，跳过推送")
        return []
    try:
        import sqlite3
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
        rows = conn.execute(
            "select type, config from notify_channels where enabled=1").fetchall()
        conn.close()
    except Exception as e:
        print("[warn] 读取推送通道失败: %s" % e)
        return []
    targets = []
    for typ, cfg in rows:
        try:
            c = json.loads(cfg or "{}")
        except Exception:
            c = {}
        typ = str(typ or "").lower()
        if typ == "pushplus" and c.get("token"):
            targets.append(("pushplus", c))
        elif typ in ("dingtalk", "dingding") and c.get("webhook"):
            targets.append(("dingtalk", c))
        elif typ == "bark" and (c.get("url") or c.get("key")):
            targets.append(("bark", c))
        elif typ in ("wecom", "wechat_work", "qywx", "wecom_bot") and (c.get("webhook") or c.get("url")):
            targets.append(("wecom", c))
        elif typ == "pushdeer" and (c.get("url") or c.get("key")):
            targets.append(("pushdeer", c))
    return targets


def _acc_view(st):
    """把一个账号的统计压成展示用的字段"""
    s = st.get("signin") or {}
    gold_s = int(s.get("gold") or 0)
    rd = int(st.get("read_done") or 0)
    rt = int(st.get("read_total") or 0)
    rg = int(st.get("read_gold") or 0)
    lot = st.get("lottery") or {}
    lg = int(lot.get("gold") or 0)
    # 只有签到和抽奖真给金币；阅读给的是「活动积分」，不计入金币合计
    total = gold_s + lg
    db_ = int(st.get("done_before") or 0)
    err = str(st.get("err") or "").strip()
    if err:
        icon, state = "❌", "没跑起来"
    elif rt and rd >= rt:
        icon, state = "🏆", "满勤"
    elif not rt and db_:
        # 开跑前服务端就已经 X/X（本周期内被手机 App 或别的脚本读过），没有可补的任务
        icon, state = "🏅", "满勤"
    elif rt and rd == 0:
        icon, state = "⚠️", "阅读全挂"
    elif rt:
        icon, state = "✅", "部分完成"
    elif s.get("ok"):
        icon, state = "✅", "已签到"
    else:
        icon, state = "⚠️", "未签到"
    return {"icon": icon, "state": state, "sign": s, "gold_sign": gold_s,
            "read_done": rd, "read_total": rt, "read_gold": rg, "total": total,
            "lot_draws": int(lot.get("draws") or 0), "lot_wins": int(lot.get("wins") or 0),
            "lot_gold": lg,
            "done_before": db_,
            "wallet": int(s.get("total") or 0),
            "has_wallet": s.get("total") is not None,
            "err": err, "name": _display_name(st), "phone": _mask_phone(st.get("phone")),
            "proxy": st.get("proxy") or ""}


def _read_text(v):
    """阅读列文案：有任务就显示 完成/总数；开跑前就满勤显示 X/X；确实跳过才写跳过"""
    if v["read_total"]:
        return "%d/%d" % (v["read_done"], v["read_total"])
    if v.get("err"):
        return "—"
    if v.get("done_before"):
        return "%d/%d" % (v["done_before"], v["done_before"])
    return "跳过"


def _acc_note(v):
    """每号下面那行小字：连签进度 + 一句人话点评"""
    s = v["sign"]
    bits = []
    if s.get("ok") and not s.get("already") and s.get("times"):
        bits.append("连签第 %s 天" % s.get("times"))
    elif s.get("already"):
        bits.append("今天早签过了")
    if s.get("big_left"):
        bits.append("还差 %s 天拿 %s 金币大奖" % (s.get("big_left"), s.get("big_gold") or 100))
    if v.get("lot_draws"):
        bits.append("抽奖 %d 次中 %d 次 +%d 金币" % (
            v["lot_draws"], v.get("lot_wins") or 0, v.get("lot_gold") or 0))
    if v["err"]:
        low = v["err"]
        if "密码" in low:
            bits.append("账号密码不对，去面板改一下")
        elif "代理" in low:
            bits.append("代理没拿到，这次跳过了")
        else:
            bits.append(low[:42])
    elif s.get("msg") and not s.get("ok"):
        bits.append(str(s.get("msg"))[:42])
    elif v["read_total"] and v["read_done"] < v["read_total"]:
        bits.append("差 %d 篇，明天早点跑" % (v["read_total"] - v["read_done"]))
    elif not v["read_total"] and v.get("done_before"):
        bits.append("开跑前就已读完 %d 篇（手机或别处读的），本次无需补读" % v["done_before"])
    elif v["state"] == "满勤" and s.get("gold_sign"):
        bits.append("满勤，稳")
    return " · ".join(bits)


def _build_report(rows, meta):
    """rows=各账号统计, meta=整轮信息 -> (title, html, markdown, plain)"""
    views = [_acc_view(r) for r in rows]
    n = len(views)
    n_full = sum(1 for v in views if v["state"] == "满勤")
    n_fail = sum(1 for v in views if v["err"] or v["state"] in ("阅读全挂", "未签到"))
    gold_sum = sum(v["total"] for v in views)
    mins = (time.time() - meta.get("t0") or time.time()) / 60.0
    mins = int(round(mins)) if 0 < mins < 600 else 0
    lt = time.localtime()
    date_cn = "%d月%d日" % (lt.tm_mon, lt.tm_mday)

    if n_fail == 0 and n_full == n:
        head_emoji, head_word = "🌾", "全员满勤"
    elif n_fail == 0:
        head_emoji, head_word = "🌾", "%d 个号全部跑完" % n
    elif n_fail == n:
        head_emoji, head_word = "🚨", "全部没跑成"
    else:
        head_emoji, head_word = "🌤", "%d 个成功 / %d 个待处理" % (n - n_fail, n_fail)

    title = "%s 草原云 · %s" % (head_emoji, date_cn)
    if n_fail:
        title += "（%d 个号待处理）" % n_fail
    cost = ("用时 %d 分钟" % mins) if mins else ""

    # ---- HTML（微信/PushPlus） ----
    cards = []
    for v in views:
        sign_txt = ("+%d" % v["gold_sign"]) if v["gold_sign"] else ("已签" if v["sign"].get("already") else "-")
        read_txt = _read_text(v)
        total_txt = ("+%d" % v["total"]) if not v["err"] else "-"
        read_col = "#c0392b" if v["read_total"] and v["read_done"] >= v["read_total"] else "#4b5563"
        note = _acc_note(v)
        wallet_html = ('<span style="color:#9aa0a6;font-size:12px"> · 余额 %s</span>' % v["wallet"]) if v["has_wallet"] else ""
        cards.append(
            '<div style="background:#fff;border:1px solid #f0f0f3;border-radius:10px;'
            'padding:10px 12px;margin-bottom:8px">'
            '<div style="font-size:15px;font-weight:600;color:#111827">%s %s '
            '<span style="font-weight:400;color:#a0a0a8;font-size:12px">%s</span></div>'
            '<div style="font-size:13px;color:#4b5563;margin-top:5px">'
            '签到 <b style="color:#e67e22">%s</b>　阅读 <b style="color:%s">%s</b>　'
            '合计 <b style="color:#c0392b">%s</b>%s</div>'
            '%s</div>' % (
                v["icon"], v["name"], v["phone"], sign_txt, read_col, read_txt, total_txt,
                wallet_html,
                ('<div style="font-size:12px;color:#9aa0a6;margin-top:3px">%s</div>' % note) if note else ""))

    html = (
        '<div style="font-family:-apple-system,\'PingFang SC\',\'Microsoft YaHei\',sans-serif;'
        'background:#fbfbfd;padding:14px;border-radius:12px">'
        '<div style="font-size:18px;font-weight:700;color:#111827">%s 草原云 · %s</div>'
        '<div style="font-size:12px;color:#8b8b93;margin:6px 0 12px">%s · 金币 '
        '<b style="color:#c0392b">+%d</b>%s</div>%s'
        '<div style="margin-top:12px;font-size:11px;color:#a0a0a8;border-top:1px solid #eee;'
        'padding-top:8px">每号独立 IP · 下次 %s · 呆呆面板</div></div>' % (
            head_emoji, date_cn, head_word, gold_sum,
            (" · %s" % cost) if cost else "", "".join(cards),
            meta.get("next_run") or "明早 01:10"))

    # ---- Markdown（钉钉/企业微信） ----
    md_lines = ["### %s 草原云 · %s" % (head_emoji, date_cn),
                "> %s · 金币 **+%d**%s" % (head_word, gold_sum, (" · %s" % cost) if cost else ""), ""]
    for v in views:
        sign_txt = ("+%d" % v["gold_sign"]) if v["gold_sign"] else ("已签" if v["sign"].get("already") else "-")
        read_txt = _read_text(v)
        total_txt = ("+%d" % v["total"]) if not v["err"] else "-"
        note = _acc_note(v)
        md_lines.append("**%s %s** <font color=#a0a0a8>%s</font>　%s" % (
            v["icon"], v["name"], v["phone"], v["state"]))
        md_lines.append("签到 <font color=#e67e22>%s</font>　阅读 **%s**　合计 **%s**%s" % (
            sign_txt, read_txt, total_txt,
            ("　<font color=#9aa0a6>余额 %s</font>" % v["wallet"]) if v["has_wallet"] else ""))
        if note:
            md_lines.append("<font color=#9aa0a6>%s</font>" % note)
        md_lines.append("")
    md_lines.append("<font color=#a0a0a8>每号独立 IP · 下次 %s · 呆呆面板</font>" % (
        meta.get("next_run") or "明早 01:10"))
    md = "\n".join(md_lines)

    # ---- 纯文本（Bark/PushDeer） ----
    plain = ["%s · 金币 +%d%s" % (head_word, gold_sum, (" · %s" % cost) if cost else ""), ""]
    for v in views:
        s = v["sign"]
        sign_txt = ("+%d" % v["gold_sign"]) if v["gold_sign"] else ("已签" if s.get("already") else "-")
        read_txt = _read_text(v)
        total_txt = ("+%d" % v["total"]) if not v["err"] else "-"
        plain.append("%s %s %s  签到%s 阅读%s 合计%s%s  %s" % (
            v["icon"], v["name"], v["phone"], sign_txt, read_txt, total_txt,
            (" 余额%s" % v["wallet"]) if v["has_wallet"] else "", _acc_note(v)))
    plain.append("")
    plain.append("每号独立 IP · 下次 %s" % (meta.get("next_run") or "明早 01:10"))
    plain = "\n".join(plain)

    return title, html, md, plain


def _post_json_direct(url, payload, timeout=15):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    # 推送走直连，不套账号代理
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")[:160]


def _get_direct(url, timeout=15):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with opener.open(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")[:160]


def _push_one(typ, cfg, title, html, md, plain):
    if typ == "pushplus":
        return _post_json_direct("https://www.pushplus.plus/send", {
            "token": cfg["token"], "title": title, "content": html, "template": "html"})
    if typ == "dingtalk":
        url = cfg["webhook"]
        secret = (cfg.get("secret") or "").strip()
        if secret:
            ts = str(int(time.time() * 1000))
            sign = base64.b64encode(hmac.new(
                secret.encode("utf-8"), ("%s\n%s" % (ts, secret)).encode("utf-8"),
                hashlib.sha256).digest()).decode()
            sep = "&" if "?" in url else "?"
            url = "%s%stimestamp=%s&sign=%s" % (url, sep, ts, urllib.parse.quote_plus(sign))
        return _post_json_direct(url, {"msgtype": "markdown",
                                       "markdown": {"title": title, "text": md}})
    if typ in ("wecom",):
        url = cfg.get("webhook") or cfg.get("url")
        return _post_json_direct(url, {"msgtype": "markdown",
                                       "markdown": {"content": md}})
    if typ == "bark":
        base = (cfg.get("url") or "https://api.day.app").rstrip("/")
        if cfg.get("key"):
            base = "%s/%s" % (base, cfg["key"])
        q = urllib.parse.urlencode({"group": "草原云", "icon": "https://cyy.nmgcyy.com.cn/favicon.ico",
                                    "level": "passive", "isArchive": 1})
        return _get_direct("%s/%s/%s?%s" % (
            base, urllib.parse.quote(title), urllib.parse.quote(plain), q))
    if typ == "pushdeer":
        base = (cfg.get("url") or "https://api2.pushdeer.com").rstrip("/")
        if "pushdeer.com" in base:
            base += "/message/push"
        return _post_json_direct(base, {"pushkey": cfg.get("key") or cfg.get("pushkey"),
                                        "text": title, "desp": plain})
    return 0, "unsupported"


def push_report(rows, meta):
    """整轮结束发一张战报"""
    targets = _load_push_channels()
    if not targets:
        return
    title, html, md, plain = _build_report(rows, meta)
    if _qinglong_bool(_env_first("CYY_PUSH_DRY", default="0"), False):
        print("[*] 推送演练(未真发) 标题: %s" % title)
        print(html)
        return
    for typ, cfg in targets:
        try:
            st, body = _push_one(typ, cfg, title, html, md, plain)
            print("[*] 推送到 %s: HTTP %s %s" % (typ, st, (body or "").strip()[:80]))
        except Exception as e:
            print("[warn] 推送到 %s 失败: %s" % (typ, e))


def qinglong_main():
    accounts = _qinglong_read_accounts()
    if not accounts:
        print("[!] 未配置账号。请设置 CAOYUAN_ACCOUNTS，格式: 手机号#密码")
        return 1

    # 补跑指定账号: CAOYUAN_ONLY_PHONES=15366948685（多个用逗号/空格/换行分隔）
    # 其余账号当天已经跑过了就别再动 —— 只留指定号跑
    _only = str(_env_first("CAOYUAN_ONLY_PHONES", default="") or "").strip()
    if _only:
        _norm = _only.replace(",", " ").replace("\uff0c", " ").replace(";", " ") \
                      .replace("\uff1b", " ").replace("\n", " ").replace("\t", " ")
        _want = [x.strip() for x in _norm.split(" ") if x.strip()]
        _before = len(accounts)
        accounts = [a for a in accounts
                    if str(a.get("phone") or "").strip() in _want
                    or str(a.get("note") or "") in _want]
        print("[*] 仅跑指定账号: %s（%d -> %d 个）" % ("/".join(_want), _before, len(accounts)))
        if not accounts:
            print("[!] CAOYUAN_ONLY_PHONES=%s 未匹配到任何账号，退出" % _only)
            return 1

    # 默认 65 秒: 活动 rule.time_limit=60, 留 5 秒余量(低于该值前端提示"阅读太快"、服务端也会拒)
    read_seconds = int(_env_first("CAOYUAN_READ_SECONDS", "CYY_READ_SECONDS",
                                  default=str(DEFAULT_READ_SECONDS)) or DEFAULT_READ_SECONDS)
    if read_seconds < 60:
        print("[!] 阅读时长 %d 秒低于活动要求 60 秒，已上调为 %d 秒" % (read_seconds, DEFAULT_READ_SECONDS))
        read_seconds = DEFAULT_READ_SECONDS
    signin = _qinglong_bool(_env_first("CAOYUAN_SIGNIN", "CYY_SIGNIN_ENABLE", default="1"), True)
    max_tasks = int(_env_first("CAOYUAN_MAX_TASKS", "CYY_MAX_TASKS", default="0") or "0")
    activity = _env_first("CAOYUAN_ACTIVITY", "CYY_ACTIVITY_ID")
    # 0 = 自动探测仍在期内的签到活动
    signin_activity = int(_env_first("CAOYUAN_SIGNIN_ACTIVITY", "CYY_SIGNIN_ACTIVITY_ID",
                                     default="0") or "0")
    if signin_activity == 10609026:
        print("[*] 面板变量里的签到活动 10609026 已结束，改为自动探测在期活动")
        signin_activity = 0
    only_signin = _qinglong_bool(_env_first("CAOYUAN_ONLY_SIGNIN", default="0"), False)
    if _env_first("CYY_READ_ENABLE", default="1") == "0":
        only_signin = True   # 面板 js 的阅读开关，关掉就只做签到
    # 代理模式:
    #   account(默认) 每个账号开始前从提取接口拉一个新 IP（把 minute 抬到 15，够跑完 10 篇）
    #   fixed         用 CAOYUAN_PROXY 指定的固定 ip:port
    #   off           直连（多号连续直连容易被判同设备，不建议）
    proxy_mode = _env_first("CAOYUAN_PROXY_MODE", default="account").strip().lower()
    proxy_api = _env_first("CAOYUAN_PROXY_API", "PROXY_API", "PROXY_URL", "ltproxy_url")
    fixed_proxy = _env_first("CAOYUAN_PROXY")
    if fixed_proxy and not _looks_proxy_addr(fixed_proxy):
        print("[!] CAOYUAN_PROXY=%s 不是 ip:port，已忽略" % fixed_proxy[:60])
        fixed_proxy = ""
    if _qinglong_bool(_env_first("CAOYUAN_NO_PROXY", default="0"), False):
        proxy_mode = "off"
    if proxy_mode == "account" and not proxy_api:
        proxy_mode = "fixed" if fixed_proxy else "off"
    if proxy_mode == "fixed" and not fixed_proxy:
        proxy_mode = "off"
    no_proxy = proxy_mode == "off"

    print("[*] 共 %d 个账号" % len(accounts))
    print("[*] 阅读时长: %d 秒; 签到: %s; 最大任务数: %s%s" % (
        read_seconds, "开启" if signin else "关闭",
        ("跳过" if only_signin else (max_tasks or "全部")),
        " (仅签到模式)" if only_signin else ""))
    if proxy_mode == "account":
        print("[*] 代理模式: 每账号自动换 IP（提取接口，有效期抬到 %d 分钟）" % PROXY_TTL_MINUTES)
    elif proxy_mode == "fixed":
        print("[*] 代理模式: 固定代理 %s" % fixed_proxy)
    else:
        print("[!] 代理模式: 直连（多号同 IP 有风控风险，可用 CAOYUAN_PROXY_MODE 调整）")

    # 拿不到代理时：strict=1 跳过该账号（绝不暴露服务器真实 IP），strict=0 退化为直连
    proxy_strict = _qinglong_bool(_env_first("CAOYUAN_PROXY_STRICT", default="1"), True)
    proxy_retry = int(_env_first("CAOYUAN_PROXY_RETRY", default="5") or "5")
    ok_count = 0
    skip_count = 0
    rows = []          # 每号统计，最后汇总推送
    t0 = time.time()

    for idx, acc in enumerate(accounts, 1):
        phone = acc.get("phone") or acc.get("token", "")[:20]
        print("[*] 开始账号: %s (%d/%d)" % (phone, idx, len(accounts)))

        # 本账号专用出口：一个号一个 IP，跑完全程不换
        acc_proxy = ""
        if proxy_mode == "account":
            for attempt in range(1, proxy_retry + 1):
                cand = fetch_proxy_from_api(proxy_api)
                if cand and check_proxy_alive(cand):
                    acc_proxy = cand
                    print("    [*] 本账号代理: %s（第 %d 次提取）" % (cand, attempt))
                    break
                print("    [warn] 代理 %s 不可用，重试 %d/%d" % (
                    cand or "(提取失败)", attempt, proxy_retry))
                time.sleep(2)
            if not acc_proxy:
                if proxy_strict:
                    print("    [!] %d 次都没拿到可用代理 -> 跳过本账号，保持服务器 IP 不外露" % proxy_retry)
                    print("        （想允许直连兜底：设 CAOYUAN_PROXY_STRICT=0）")
                    skip_count += 1
                    rows.append({"phone": phone, "note": acc.get("note") or "",
                                 "err": "代理不可用，已跳过"})
                    print()
                    continue
                print("    [!] %d 次都没拿到可用代理，本账号退化为直连（CAOYUAN_PROXY_STRICT=0）" % proxy_retry)
        elif proxy_mode == "fixed":
            acc_proxy = fixed_proxy
            if not check_proxy_alive(acc_proxy):
                print("    [warn] 固定代理 %s 当前不可用，仍按配置使用（失败会体现在日志里）" % acc_proxy)
            else:
                print("    [*] 使用固定代理: %s" % acc_proxy)

        # 代理「探活通过」≠「业务请求不超时」: 实测 153 号提到 218.95.39.56:11754，
        # TCP 探活是通的，但 memberLogin 直接 urlopen timed out，整个账号就废了。
        # 所以业务阶段也要能换 IP 重来 —— 默认 3 次（CAOYUAN_BIZ_RETRY 可调）。
        biz_retry = int(_env_first("CAOYUAN_BIZ_RETRY", default="3") or "3")
        biz_try = 0
        while True:
            biz_try += 1
            try:
                args = type("QingLongArgs", (), {})()
                args.token = ""
                args.user_id = 0
                args.device_token = ""
                args.access_api_dt = ""
                args.api_dt = ""
                args.app_user_token = ""
                args.member_id = 0
                args.user_name = ""
                args.code = ""
                args.activity = activity
                args.signin_activity = signin_activity
                args.no_signin = not signin
                args.only_signin = only_signin
                args.read_seconds = read_seconds
                args.max_tasks = max_tasks
                args.task_id = 0
                args.afs_token = ""
                args.proxy = acc_proxy
                args.no_proxy = no_proxy
                args.phone = phone
                st = {}
                rc = run_one_account(acc, args, acc_proxy, stats=st)
                if rc in (None, 0):
                    ok_count += 1
                    rows.append(st)
                    break
                # rc 非 0 也可能只是「代理烂」, 同样给换 IP 的机会
                err_txt = str(st.get("err") or "")
                if proxy_mode == "account" and biz_try <= biz_retry and _cyy_net_err(err_txt):
                    print("[!] 账号 %s 第 %d 次执行未成功: %s" % (phone, biz_try, err_txt[:80]))
                    print("    [*] 判为代理/网络问题，换 IP 重跑（重试 %d/%d）" % (biz_try, biz_retry))
                    time.sleep(3)
                    new_proxy = ""
                    for a2 in range(1, proxy_retry + 1):
                        cand = fetch_proxy_from_api(proxy_api)
                        if cand and check_proxy_alive(cand):
                            new_proxy = cand
                            print("    [*] 换新代理: %s（第 %d 次提取）" % (cand, a2))
                            break
                        print("    [warn] 新代理 %s 不可用，重试 %d/%d" % (
                            cand or "(提取失败)", a2, proxy_retry))
                        time.sleep(2)
                    if new_proxy:
                        acc_proxy = new_proxy
                        continue
                    if not proxy_strict:
                        print("    [!] 换代理没拿到可用的，退化为直连重跑")
                        acc_proxy = ""
                        continue
                    print("    [!] 换代理也没拿到可用的，放弃本账号")
                    skip_count += 1
                    rows.append({"phone": phone, "note": acc.get("note") or "",
                                 "proxy": acc_proxy, "err": (err_txt or "代理不可用")[:60]})
                    break
                skip_count += 1
                if not st.get("err"):
                    st["err"] = "执行未成功(rc=%s)" % rc
                rows.append(st)
                break
            except SystemExit:
                raise
            except Exception as e:
                msg = str(e)
                if proxy_mode == "account" and biz_try <= biz_retry and _cyy_net_err(msg):
                    print("[!] 账号 %s 第 %d 次失败: %s" % (phone, biz_try, msg[:80]))
                    print("    [*] 判为代理/网络问题，换 IP 重跑（重试 %d/%d）" % (biz_try, biz_retry))
                    time.sleep(3)
                    new_proxy = ""
                    for a2 in range(1, proxy_retry + 1):
                        cand = fetch_proxy_from_api(proxy_api)
                        if cand and check_proxy_alive(cand):
                            new_proxy = cand
                            print("    [*] 换新代理: %s（第 %d 次提取）" % (cand, a2))
                            break
                        print("    [warn] 新代理 %s 不可用，重试 %d/%d" % (
                            cand or "(提取失败)", a2, proxy_retry))
                        time.sleep(2)
                    if new_proxy:
                        acc_proxy = new_proxy
                        continue
                    if not proxy_strict:
                        print("    [!] 换代理没拿到可用的，退化为直连重跑")
                        acc_proxy = ""
                        continue
                    print("    [!] 换代理也没拿到可用的，放弃本账号")
                    skip_count += 1
                    rows.append({"phone": phone, "note": acc.get("note") or "",
                                 "proxy": acc_proxy, "err": msg[:60]})
                    break
                print("[!] 账号 %s 异常: %s" % (phone, e))
                skip_count += 1
                rows.append({"phone": phone, "note": acc.get("note") or "",
                             "proxy": acc_proxy, "err": msg[:60]})
                break
        print()

    if proxy_mode != "off":
        print("[*] 账号统计: 成功 %d 个, 跳过/失败 %d 个" % (ok_count, skip_count))

    # 战报推送（面板已配的通道；CAOYUAN_PUSH=off 关掉）
    if not _qinglong_bool(_env_first("CAOYUAN_PUSH_SKIP", default="0"), False):
        try:
            push_report(rows, {"t0": t0, "ok": ok_count, "skip": skip_count,
                               "next_run": "明早 01:10"})
        except Exception as e:
            print("[warn] 战报推送异常: %s" % e)

    if skip_count and ok_count == 0:
        print("[!] 本次全部账号都未成功（代理不可用或执行失败），请检查上方日志")
        return 1
    return 0


if __name__ == "__main__":
    # 带命令行参数 -> 命令行模式(支持 --help); 无任何参数 -> 青龙环境变量模式
    if len(sys.argv) > 1:
        sys.exit(main())
    sys.exit(qinglong_main())
