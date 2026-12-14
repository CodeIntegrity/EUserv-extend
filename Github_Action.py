# SPDX-License-Identifier: GPL-3.0-or-later

"""
euserv 自动续期脚本
功能:
* 支持 TrueCaptcha API 和 LLM OCR 两种验证码识别方式
* 发送通知到 Telegram
* 增加登录失败重试机制
* 日志信息格式化
"""
import os
import re
import json
import time
import base64
import io
import ssl
import socket
import tempfile
import atexit
import urllib.request
import urllib.parse
import imaplib
import email
from email.header import decode_header
from email.utils import parsedate_to_datetime
import requests
from bs4 import BeautifulSoup

# 账户信息：用户名和密码
USERNAME = os.getenv('EUSERV_USERNAME')  # 填写用户名或邮箱
PASSWORD = os.getenv('EUSERV_PASSWORD')  # 填写密码

# 验证码识别方式配置
# 支持: 'truecaptcha' 或 'llm'
CAPTCHA_SOLVER_TYPE = (os.getenv('CAPTCHA_SOLVER_TYPE', '').strip() or 'llm').lower()

# TrueCaptcha API 配置
TRUECAPTCHA_USERID = os.getenv('TRUECAPTCHA_USERID')
TRUECAPTCHA_APIKEY = os.getenv('TRUECAPTCHA_APIKEY')

# OpenAI API 配置（用于 LLM OCR）
OPENAI_API_KEY = os.getenv('OPENAI_API_KEY')
_raw_openai_base_url = os.getenv('OPENAI_BASE_URL')
if _raw_openai_base_url is not None:
    OPENAI_BASE_URL = _raw_openai_base_url.strip() or None
    if OPENAI_BASE_URL is None:
        os.environ.pop('OPENAI_BASE_URL', None)
else:
    OPENAI_BASE_URL = None
OPENAI_MODEL = os.getenv('OPENAI_MODEL') or 'gpt-4o-mini'  # 默认使用 gpt-4o-mini

def get_int_env(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    try:
        return int(value.strip())
    except ValueError:
        print(f"[AutoEUServerless] 环境变量 {name}={value!r} 不是有效整数，使用默认值 {default}")
        return default

# IMAP 配置
IMAP_HOST = os.getenv('IMAP_HOST')
IMAP_PORT = get_int_env('IMAP_PORT', 993)
IMAP_USERNAME = os.getenv('IMAP_USERNAME')
IMAP_PASSWORD = os.getenv('IMAP_PASSWORD')
IMAP_MAILBOX = (os.getenv('IMAP_MAILBOX', '').strip() or 'INBOX')
IMAP_USE_SSL = (os.getenv('IMAP_USE_SSL', '').strip().lower() or 'true') not in ('false', '0', 'no')
IMAP_SEARCH_CRITERIA = (os.getenv('IMAP_SEARCH_CRITERIA', '').strip() or '(FROM "euserv")')
IMAP_PIN_MAX_RETRIES = get_int_env('IMAP_PIN_MAX_RETRIES', 6)
IMAP_PIN_RETRY_DELAY = get_int_env('IMAP_PIN_RETRY_DELAY', 30)
IMAP_LOOKBACK_LIMIT = get_int_env('IMAP_LOOKBACK_LIMIT', 20)

# 推送方式配置
# 支持: 'telegram' 或 'gotify'
PUSH_TYPE = (os.getenv('PUSH_TYPE', '').strip() or 'telegram').lower()

# Telegram Bot 推送配置
TG_BOT_TOKEN = os.getenv('TG_BOT_TOKEN')
TG_USER_ID = os.getenv('TG_USER_ID')
TG_API_HOST = "https://api.telegram.org"

# Gotify 推送配置
GOTIFY_URL = os.getenv('GOTIFY_URL')  # 例如: https://push.example.com
GOTIFY_TOKEN = os.getenv('GOTIFY_TOKEN')

# 代理设置（如果需要）
## PROXIES = {"http": "http://127.0.0.1:10808", "https": "http://127.0.0.1:10808"}

# EUserv TLS 证书链自动补全配置
EUSERV_HOST = "support.euserv.com"
EUSERV_PORT = 443
EUSERV_CA_BUNDLE = (os.getenv('EUSERV_CA_BUNDLE', '').strip() or None)
AIA_MAX_DEPTH = 5
AIA_FETCH_TIMEOUT = 15
AIA_MAX_CERT_BYTES = 65536
_EUSERV_RESOLVED_CA_BUNDLE = None
_TEMP_CA_BUNDLE_PATHS = []


def _cleanup_temp_ca_bundles():
    """清理运行期间生成的临时合并 CA bundle 文件。"""
    for path in _TEMP_CA_BUNDLE_PATHS:
        try:
            if path and os.path.exists(path):
                os.unlink(path)
        except OSError:
            pass


atexit.register(_cleanup_temp_ca_bundles)

# 最大登录重试次数
LOGIN_MAX_RETRY_COUNT = 10

# 接收 PIN 的等待时间，单位为秒
WAITING_TIME_OF_PIN = 60

# LLM OCR 配置
OCR_MAX_RETRIES = 10  # OCR API 调用最大重试次数
OCR_RETRY_DELAY = 5  # OCR 重试延迟（秒）
OCR_IMAGE_MAX_SIZE = (300, 100)  # OCR 图片缩放最大尺寸

# 是否检查 TrueCaptcha 使用情况
CHECK_CAPTCHA_SOLVER_USAGE = True

user_agent = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/95.0.4638.69 Safari/537.36"
)
desp = ""  # 日志信息

def log(info: str):
    emoji_map = {
        "正在续费": "🔄",
        "检测到": "🔍",
        "ServerID": "🔗",
        "无需更新": "✅",
        "续订错误": "⚠️",
        "已成功续订": "🎉",
        "所有工作完成": "🏁",
        "登陆失败": "❗",
        "验证通过": "✔️",
        "验证失败": "❌",
        "API 使用次数": "📊",
        "验证码是": "🔢",
        "登录尝试": "🔑",
        "[MailParser]": "📧",
        "[IMAP]": "📧",
        "[PIN Fetcher]": "📧",
        "[TrueCaptcha]": "🧩",
        "[LLM OCR]": "🧩",
        "[Captcha Solver]": "🧩",
        "[AutoEUServerless]": "🌐",
        "[TLS]": "🔒",
    }
    # 对每个关键字进行检查，并在找到时添加 emoji
    for key, emoji in emoji_map.items():
        if key in info:
            info = emoji + " " + info
            break

    print(info)
    global desp
    desp += info + "\n\n"


# 登录重试装饰器
def login_retry(*args, **kwargs):
    def wrapper(func):
        def inner(username, password):
            ret, ret_session = func(username, password)
            max_retry = kwargs.get("max_retry")
            # 默认重试 3 次
            if not max_retry:
                max_retry = 3
            number = 0
            if ret == "-1":
                while number < max_retry:
                    number += 1
                    if number > 1:
                        log("[AutoEUServerless] 登录尝试第 {} 次".format(number))
                    sess_id, session = func(username, password)
                    if sess_id != "-1":
                        return sess_id, session
                    else:
                        if number == max_retry:
                            return sess_id, session
            else:
                return ret, ret_session
        return inner
    return wrapper

# ========== TrueCaptcha 验证码解决器 ==========
def truecaptcha_solver(captcha_image_url: str, session: requests.session) -> dict:
    response = session.get(captcha_image_url)
    encoded_string = base64.b64encode(response.content)
    url = "https://api.apitruecaptcha.org/one/gettext"

    data = {
        "userid": TRUECAPTCHA_USERID,
        "apikey": TRUECAPTCHA_APIKEY,
        "case": "mixed",
        "mode": "human",
        "data": str(encoded_string)[2:-1],
    }
    r = requests.post(url=url, json=data)
    j = json.loads(r.text)
    return j

def get_captcha_solver_usage() -> dict:
    url = "https://api.apitruecaptcha.org/one/getusage"
    params = {
        "username": TRUECAPTCHA_USERID,
        "apikey": TRUECAPTCHA_APIKEY,
    }
    r = requests.get(url=url, params=params)
    j = json.loads(r.text)
    return j

def handle_truecaptcha_result(solved: dict) -> str:
    if "result" in solved:
        solved_text = solved["result"]
        if "RESULT  IS" in solved_text:
            log("[TrueCaptcha] 使用的是演示 apikey。")
            text = re.findall(r"RESULT  IS . (.*) .", solved_text)[0]
        else:
            log("[TrueCaptcha] 使用的是您自己的 apikey。")
            text = solved_text
        operators = ["X", "x", "+", "-"]
        if any(x in text for x in operators):
            for operator in operators:
                operator_pos = text.find(operator)
                if operator == "x" or operator == "X":
                    operator = "*"
                if operator_pos != -1:
                    left_part = text[:operator_pos]
                    right_part = text[operator_pos + 1:]
                    if left_part.isdigit() and right_part.isdigit():
                        return str(eval(f"{left_part} {operator} {right_part}"))
                    else:
                        return text
        else:
            return text
    else:
        print(solved)
        raise KeyError("未找到解析结果。")

# ========== LLM OCR 验证码解决器 ==========
def resize_image(image_data: bytes, max_size=OCR_IMAGE_MAX_SIZE) -> bytes:
    from PIL import Image
    with Image.open(io.BytesIO(image_data)) as img:
        img.thumbnail(max_size)
        buffered = io.BytesIO()
        img.save(buffered, format="PNG")
    return buffered.getvalue()

def encode_image_to_base64(image_data: bytes) -> str:
    return base64.b64encode(image_data).decode('utf-8')

def invoke_llm_ocr(encoded_image: str) -> str:
    if not OPENAI_API_KEY:
        raise ValueError("未设置 OPENAI_API_KEY 环境变量")
    
    from openai import OpenAI
    
    client_kwargs = {"api_key": OPENAI_API_KEY}
    if OPENAI_BASE_URL:
        base_url = OPENAI_BASE_URL
        if not base_url.lower().startswith(('http://', 'https://')):
            base_url = f"https://{base_url}"
            log(f"[LLM OCR] 自动为 base_url 添加 https:// 协议前缀")
        client_kwargs["base_url"] = base_url
        log(f"[LLM OCR] 使用自定义 base_url: {base_url}")
    
    client = OpenAI(**client_kwargs)
    
    for attempt in range(OCR_MAX_RETRIES):
        try:
            completion = client.chat.completions.create(
                model=OPENAI_MODEL,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text", 
                                "text": "请对这张验证码图片进行OCR识别。这是一个简单的数学算式验证码，可能包含加法(+)、减法(-)或乘法(X/x)运算。请直接输出算式结果的数字，不要输出其他内容。"
                            },
                            {
                                "type": "image_url", 
                                "image_url": {"url": f"data:image/png;base64,{encoded_image}"}
                            }
                        ]
                    }
                ],
                max_tokens=300,
            )
            result = completion.choices[0].message.content.strip()
            return result
        except Exception as e:
            log(f"[LLM OCR] 尝试 {attempt + 1} 失败: {e}")
            if attempt < OCR_MAX_RETRIES - 1:
                time.sleep(OCR_RETRY_DELAY)
            else:
                log("[LLM OCR] 达到最大重试次数，OCR 识别失败")
                raise

def llm_ocr_solver(captcha_image_url: str, session: requests.session) -> str:
    response = session.get(captcha_image_url)
    resized_image_data = resize_image(response.content)
    encoded_image = encode_image_to_base64(resized_image_data)
    result = invoke_llm_ocr(encoded_image)
    return result

def handle_llm_ocr_result(solved_text: str) -> str:
    cleaned_text = solved_text.replace("-", "").replace(" ", "").strip()
    
    operators = ["X", "x", "*", "+", "-"]
    for operator in operators:
        operator_pos = cleaned_text.find(operator)
        if operator_pos != -1:
            left_part = cleaned_text[:operator_pos]
            right_part = cleaned_text[operator_pos + 1:]
            
            if left_part.isdigit() and right_part.isdigit():
                actual_operator = "*" if operator in ["X", "x", "*"] else operator
                try:
                    result = eval(f"{left_part} {actual_operator} {right_part}")
                    return str(result)
                except:
                    pass
    
    if cleaned_text.isdigit():
        return cleaned_text
    
    return solved_text

# ========== 验证码解决器统一入口 ==========
def captcha_solver(captcha_image_url: str, session: requests.session):
    if CAPTCHA_SOLVER_TYPE == 'truecaptcha':
        log("[Captcha Solver] 使用 TrueCaptcha 进行验证码识别...")
        if not TRUECAPTCHA_USERID or not TRUECAPTCHA_APIKEY:
            raise ValueError("使用 TrueCaptcha 需要设置 TRUECAPTCHA_USERID 和 TRUECAPTCHA_APIKEY")
        solved_result = truecaptcha_solver(captcha_image_url, session)
        captcha_code = handle_truecaptcha_result(solved_result)
        log(f"[TrueCaptcha] 识别的验证码是: {captcha_code}")
        
        if CHECK_CAPTCHA_SOLVER_USAGE:
            try:
                usage = get_captcha_solver_usage()
                log(f"[TrueCaptcha] 当前日期 {usage[0]['date']} API 使用次数: {usage[0]['count']}")
            except:
                pass
        
        return captcha_code
    elif CAPTCHA_SOLVER_TYPE == 'llm':
        log("[Captcha Solver] 使用 LLM OCR 进行验证码识别...")
        if not OPENAI_API_KEY:
            raise ValueError("使用 LLM OCR 需要设置 OPENAI_API_KEY")
        solved_result = llm_ocr_solver(captcha_image_url, session)
        captcha_code = handle_llm_ocr_result(solved_result)
        log(f"[LLM OCR] 识别的验证码是: {captcha_code}")
        return captcha_code
    else:
        raise ValueError(f"不支持的验证码识别方式: {CAPTCHA_SOLVER_TYPE}，请设置为 'truecaptcha' 或 'llm'")

# ========== PIN 获取器 ==========
def extract_pin_from_text(text: str) -> str:
    """从 EUserv PIN 邮件正文中提取 6 位 PIN。"""
    if not text:
        return ""

    patterns = [
        r"(?is)\bPIN\s*:\s*\D*(\d{6})\b",
        r"(?is)requested\s+a\s+PIN.*?\b(\d{6})\b",
        r"(?is)security\s+check.*?\b(\d{6})\b",
    ]
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    return ""

def decode_mime_header(value: str) -> str:
    if not value:
        return ""
    decoded_parts = []
    for part, charset in decode_header(value):
        if isinstance(part, bytes):
            decoded_parts.append(part.decode(charset or 'utf-8', errors='replace'))
        else:
            decoded_parts.append(part)
    return "".join(decoded_parts)

def get_email_text(message: email.message.Message) -> str:
    parts = []
    if message.is_multipart():
        for part in message.walk():
            content_type = part.get_content_type()
            disposition = str(part.get('Content-Disposition', '')).lower()
            if content_type in ('text/plain', 'text/html') and 'attachment' not in disposition:
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or 'utf-8'
                    parts.append(payload.decode(charset, errors='replace'))
    else:
        payload = message.get_payload(decode=True)
        if payload:
            charset = message.get_content_charset() or 'utf-8'
            parts.append(payload.decode(charset, errors='replace'))
    return "\n".join(parts)

def get_latest_imap_uid(
    imap_host: str = None,
    imap_port: int = None,
    imap_username: str = None,
    imap_password: str = None,
    imap_mailbox: str = None,
) -> int:
    """获取当前符合搜索条件的最新邮件 UID，作为后续判断新邮件的基线。"""
    host = imap_host or IMAP_HOST
    port = imap_port or IMAP_PORT
    username = imap_username or IMAP_USERNAME
    password = imap_password or IMAP_PASSWORD
    mailbox = imap_mailbox or IMAP_MAILBOX
    mail = None
    try:
        mail = imaplib.IMAP4_SSL(host, port) if IMAP_USE_SSL else imaplib.IMAP4(host, port)
        mail.login(username, password)
        mail.select(mailbox)
        status, data = mail.uid('search', None, IMAP_SEARCH_CRITERIA)
        if status != 'OK':
            raise RuntimeError(f"IMAP UID 搜索失败: {status} {data}")
        message_uids = data[0].split() if data and data[0] else []
        return max((int(uid) for uid in message_uids), default=0)
    finally:
        if mail:
            try:
                mail.logout()
            except Exception:
                pass


def get_pin_from_imap(
    imap_host: str = None,
    imap_port: int = None,
    imap_username: str = None,
    imap_password: str = None,
    imap_mailbox: str = None,
    after_uid: int = None,
) -> str:
    """通过 IMAP 直连邮箱获取最新 EUserv PIN。"""
    last_error = None
    host = imap_host or IMAP_HOST
    port = imap_port or IMAP_PORT
    username = imap_username or IMAP_USERNAME
    password = imap_password or IMAP_PASSWORD
    mailbox = imap_mailbox or IMAP_MAILBOX

    for attempt in range(1, IMAP_PIN_MAX_RETRIES + 1):
        mail = None
        try:
            mail = imaplib.IMAP4_SSL(host, port) if IMAP_USE_SSL else imaplib.IMAP4(host, port)
            mail.login(username, password)
            mail.select(mailbox)

            status, data = mail.uid('search', None, IMAP_SEARCH_CRITERIA)
            if status != 'OK':
                raise RuntimeError(f"IMAP UID 搜索失败: {status} {data}")

            message_uids = data[0].split() if data and data[0] else []
            if after_uid is not None:
                message_uids = [uid for uid in message_uids if int(uid) > after_uid]
            else:
                message_uids = message_uids[-IMAP_LOOKBACK_LIMIT:]
            if not message_uids:
                last_error = "未搜索到本次请求后的新 PIN 邮件" if after_uid is not None else "未搜索到符合条件的邮件"
            for message_uid in reversed(message_uids[-IMAP_LOOKBACK_LIMIT:]):
                status, msg_data = mail.uid('fetch', message_uid, '(RFC822)')
                if status != 'OK' or not msg_data or not msg_data[0]:
                    continue
                raw_message = msg_data[0][1]
                message = email.message_from_bytes(raw_message)
                subject = decode_mime_header(message.get('Subject', ''))
                sender = decode_mime_header(message.get('From', ''))
                date_header = message.get('Date', '')
                try:
                    parsed_date = parsedate_to_datetime(date_header) if date_header else None
                except Exception:
                    parsed_date = None
                text = get_email_text(message)
                pin = extract_pin_from_text(text)
                if pin:
                    log(f"[IMAP] 已从新邮件中提取 PIN，UID: {message_uid.decode(errors='replace')}，主题: {subject or '无主题'}，发件人: {sender or '未知'}，日期: {parsed_date or date_header or '未知'}")
                    return pin
                last_error = "已找到本次请求后的邮件但未匹配到 PIN"
        except Exception as exc:
            last_error = str(exc)
        finally:
            if mail:
                try:
                    mail.logout()
                except Exception:
                    pass

        if attempt < IMAP_PIN_MAX_RETRIES:
            log(
                f"[IMAP] 第 {attempt}/{IMAP_PIN_MAX_RETRIES} 次获取 PIN 失败: "
                f"{last_error}，{IMAP_PIN_RETRY_DELAY} 秒后重试"
            )
            time.sleep(IMAP_PIN_RETRY_DELAY)

    raise RuntimeError(
        "IMAP 未获取到可用 PIN。请检查 IMAP_HOST/IMAP_USERNAME/IMAP_PASSWORD、"
        "邮箱是否允许 IMAP 登录、搜索条件是否能匹配 EUserv PIN 邮件。"
        f"最后一次错误: {last_error}"
    )

def get_pin(
    imap_host: str = None,
    imap_username: str = None,
    imap_password: str = None,
    imap_mailbox: str = None,
    after_uid: int = None,
) -> str:
    """通过 IMAP 获取 PIN。"""
    log("[PIN Fetcher] 使用 IMAP 直连邮箱获取 PIN")
    return get_pin_from_imap(
        imap_host=imap_host,
        imap_username=imap_username,
        imap_password=imap_password,
        imap_mailbox=imap_mailbox,
        after_uid=after_uid,
    )

# ========== EUserv TLS 证书链自动补全 ==========
def _decode_pem_cert(pem_text: str) -> dict:
    """使用标准库解析单个 PEM 证书元数据。"""
    fd, path = tempfile.mkstemp(suffix=".pem")
    try:
        os.write(fd, pem_text.encode("ascii"))
        os.close(fd)
        fd = None
        return ssl._ssl._test_decode_cert(path)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if os.path.exists(path):
            try:
                os.unlink(path)
            except OSError:
                pass


def _fetch_pem_from_url(url: str, timeout: int = AIA_FETCH_TIMEOUT) -> str:
    """从 AIA caIssuers HTTP(S) URL 下载证书并转换为 PEM 文本。"""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"不支持的 AIA 证书 URL: {url!r}")

    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(AIA_MAX_CERT_BYTES + 1)

    if len(data) > AIA_MAX_CERT_BYTES:
        raise ValueError(f"AIA 证书响应超过大小限制 ({AIA_MAX_CERT_BYTES} bytes): {url}")

    if b"-----BEGIN CERTIFICATE-----" in data:
        return data.decode("utf-8", errors="strict").strip()
    return ssl.DER_cert_to_PEM_cert(data).strip()


def _is_missing_issuer_ssl_error(exc: Exception) -> bool:
    """判断 SSL 校验失败是否源于缺失颁发者/中间证书。"""
    verify_code = getattr(exc, "verify_code", None)
    if verify_code in (2, 20):
        return True
    msg = str(exc).lower()
    return (
        "unable to get local issuer certificate" in msg
        or "unable to get issuer certificate" in msg
    )


def _fetch_aia_intermediates(host: str, port: int = EUSERV_PORT, max_depth: int = AIA_MAX_DEPTH) -> list:
    """读取服务端叶证书并沿 AIA caIssuers 逐级抓取非自签名中间证书。"""
    unverified_ctx = ssl._create_unverified_context()
    with socket.create_connection((host, port), timeout=AIA_FETCH_TIMEOUT) as raw_sock:
        with unverified_ctx.wrap_socket(raw_sock, server_hostname=host) as tls_sock:
            leaf_der = tls_sock.getpeercert(binary_form=True)

    leaf_pem = ssl.DER_cert_to_PEM_cert(leaf_der).strip()
    current_info = _decode_pem_cert(leaf_pem)

    intermediates = []
    seen_urls = set()
    seen_pems = set()

    for _ in range(max_depth):
        candidate_urls = [
            u for u in current_info.get("caIssuers", ())
            if isinstance(u, str)
            and u.lower().startswith(("http://", "https://"))
            and u not in seen_urls
        ]
        if not candidate_urls:
            break

        fetched_pem = None
        fetched_info = None
        for url in candidate_urls:
            seen_urls.add(url)
            try:
                pem = _fetch_pem_from_url(url)
                info = _decode_pem_cert(pem)
                fetched_pem = pem
                fetched_info = info
                break
            except Exception as exc:
                log(f"[TLS] 获取 AIA 证书 {url} 失败: {exc}")

        if not fetched_pem or not fetched_info:
            break

        # 安全约束：绝不将自签名根证书纳入动态补全集合，必须锚定到本地信任根证书
        if fetched_info.get("subject") == fetched_info.get("issuer"):
            break

        if fetched_pem not in seen_pems:
            seen_pems.add(fetched_pem)
            intermediates.append(fetched_pem)
        current_info = fetched_info

    return intermediates


def _verify_tls_with_bundle(host: str, port: int, cafile: str, extra_pems: list = None) -> None:
    """使用指定基础 CA bundle 和可选中间证书执行严格 TLS 握手校验。"""
    ctx = ssl.create_default_context(cafile=cafile)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
    if extra_pems:
        ctx.load_verify_locations(cadata="\n".join(extra_pems))

    with socket.create_connection((host, port), timeout=AIA_FETCH_TIMEOUT) as raw_sock:
        with ctx.wrap_socket(raw_sock, server_hostname=host):
            pass


def _build_combined_ca_bundle(base_cafile: str, extra_pems: list) -> str:
    """将基础 CA bundle 与补全的中间证书合并写入临时 PEM 文件。"""
    with open(base_cafile, "r", encoding="utf-8") as f:
        base_content = f.read()

    combined = base_content.rstrip() + "\n" + "\n".join(extra_pems) + "\n"
    fd, path = tempfile.mkstemp(prefix="euserv_ca_", suffix=".pem")
    try:
        os.write(fd, combined.encode("utf-8"))
        os.close(fd)
        fd = None
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if os.path.exists(path):
            try:
                os.unlink(path)
            except OSError:
                pass
        raise

    _TEMP_CA_BUNDLE_PATHS.append(path)
    return path


def resolve_euserv_ca_bundle(host: str = EUSERV_HOST, port: int = EUSERV_PORT) -> str:
    """解析并返回用于 EUserv 会话的 CA bundle 路径，缺链时通过 AIA 自动补全。"""
    global _EUSERV_RESOLVED_CA_BUNDLE

    if EUSERV_CA_BUNDLE:
        return EUSERV_CA_BUNDLE
    if _EUSERV_RESOLVED_CA_BUNDLE:
        return _EUSERV_RESOLVED_CA_BUNDLE

    base_cafile = requests.certs.where()
    try:
        _verify_tls_with_bundle(host, port, base_cafile)
        _EUSERV_RESOLVED_CA_BUNDLE = base_cafile
        return base_cafile
    except ssl.SSLCertVerificationError as exc:
        if not _is_missing_issuer_ssl_error(exc):
            raise

        log(f"[TLS] 检测到 {host} 服务端缺失中间证书，正在通过 AIA 自动补全中间证书链...")
        intermediates = _fetch_aia_intermediates(host, port)
        if not intermediates:
            raise

        _verify_tls_with_bundle(host, port, base_cafile, extra_pems=intermediates)
        combined_path = _build_combined_ca_bundle(base_cafile, intermediates)
        _EUSERV_RESOLVED_CA_BUNDLE = combined_path
        log(f"[TLS] 已通过 AIA 补全 {len(intermediates)} 张中间证书并通过严格根证书校验")
        return combined_path


def create_euserv_session() -> requests.Session:
    """创建仅针对 EUserv 会话配置了严格 CA 链校验的 requests.Session。"""
    session = requests.Session()
    session.verify = resolve_euserv_ca_bundle()
    return session


# 登录函数
@login_retry(max_retry=LOGIN_MAX_RETRY_COUNT)
def login(username: str, password: str) -> (str, requests.session):
    # 登录 EUserv 并获取 session# 
    headers = {"user-agent": user_agent, "origin": "https://www.euserv.com"}
    url = "https://support.euserv.com/index.iphp"
    captcha_image_url = "https://support.euserv.com/securimage_show.php"
    session = create_euserv_session()

    sess = session.get(url, headers=headers)
    sess_id = re.findall("PHPSESSID=(\\w{10,100});", str(sess.headers))[0]
    session.get("https://support.euserv.com/pic/logo_small.png", headers=headers)

    login_data = {
        "email": username,
        "password": password,
        "form_selected_language": "en",
        "Submit": "Login",
        "subaction": "login",
        "sess_id": sess_id,
    }
    f = session.post(url, headers=headers, data=login_data)
    f.raise_for_status()

    if "Hello" not in f.text and "Confirm or change your customer data here" not in f.text:
        if "To finish the login process please solve the following captcha." not in f.text:
            return "-1", session
        else:
            captcha_code = captcha_solver(captcha_image_url, session)

            f2 = session.post(
                url,
                headers=headers,
                data={
                    "subaction": "login",
                    "sess_id": sess_id,
                    "captcha_code": captcha_code,
                },
            )
            if "To finish the login process please solve the following captcha." not in f2.text:
                log("[Captcha Solver] 验证通过")
                return sess_id, session
            else:
                log("[Captcha Solver] 验证失败")
                return "-1", session
    else:
        return sess_id, session

# 获取服务器列表
def get_servers(sess_id: str, session: requests.session) -> {}:
    # 获取服务器列表# 
    d = {}
    url = "https://support.euserv.com/index.iphp?sess_id=" + sess_id
    headers = {"user-agent": user_agent, "origin": "https://www.euserv.com"}
    f = session.get(url=url, headers=headers)
    f.raise_for_status()
    soup = BeautifulSoup(f.text, "html.parser")
    for tr in soup.select(
        "#kc2_order_customer_orders_tab_content_1 .kc2_order_table.kc2_content_table tr"
    ):
        server_id = tr.select(".td-z1-sp1-kc")
        if not len(server_id) == 1:
            continue
        flag = (
            True
            if tr.select(".td-z1-sp2-kc .kc2_order_action_container")[0]
            .get_text()
            .find("Contract extension possible from")
            == -1
            else False
        )
        d[server_id[0].get_text()] = flag
    return d

# 续期操作
def renew(
    sess_id: str,
    session: requests.session,
    password: str,
    order_id: str,
    imap_host: str = None,
    imap_username: str = None,
    imap_password: str = None,
    imap_mailbox: str = None,
) -> bool:
    # 执行续期操作# 
    url = "https://support.euserv.com/index.iphp"
    headers = {
        "user-agent": user_agent,
        "Host": "support.euserv.com",
        "origin": "https://support.euserv.com",
        "Referer": "https://support.euserv.com/index.iphp",
    }
    data = {
        "Submit": "Extend contract",
        "sess_id": sess_id,
        "ord_no": order_id,
        "subaction": "choose_order",
        "choose_order_subaction": "show_contract_details",
    }
    session.post(url, headers=headers, data=data)

    # 记录触发 PIN 前的最新邮件 UID，后续只接受 UID 更大的新邮件，避免依赖邮件 Date 判断。
    last_seen_imap_uid = None
    try:
        last_seen_imap_uid = get_latest_imap_uid(
            imap_host=imap_host,
            imap_username=imap_username,
            imap_password=imap_password,
            imap_mailbox=imap_mailbox,
        )
        log(f"[IMAP] 触发 PIN 前最新邮件 UID: {last_seen_imap_uid}")
    except Exception as exc:
        log(f"[IMAP] 获取触发前邮件 UID 失败，将回退为最近邮件匹配: {exc}")

    # 弹出 'Security Check' 窗口，将自动触发 '发送 PIN'。
    session.post(
        url,
        headers=headers,
        data={
            "sess_id": sess_id,
            "subaction": "show_kc2_security_password_dialog",
            "prefix": "kc2_customer_contract_details_extend_contract_",
            "type": "1",
        },
    )

    # 等待 PIN 邮件送达
    time.sleep(WAITING_TIME_OF_PIN)
    try:
        pin = get_pin(
            imap_host=imap_host,
            imap_username=imap_username,
            imap_password=imap_password,
            imap_mailbox=imap_mailbox,
            after_uid=last_seen_imap_uid,
        )
    except Exception as exc:
        log(f"[PIN Fetcher] 获取 PIN 失败: {exc}")
        return False
    log(f"[PIN Fetcher] PIN: {pin}")

    # 使用 PIN 获取 token
    data = {
        "auth": pin,
        "sess_id": sess_id,
        "subaction": "kc2_security_password_get_token",
        "prefix": "kc2_customer_contract_details_extend_contract_",
        "type": 1,
        "ident": f"kc2_customer_contract_details_extend_contract_{order_id}",
    }
    f = session.post(url, headers=headers, data=data)
    f.raise_for_status()
    if not json.loads(f.text)["rs"] == "success":
        return False
    token = json.loads(f.text)["token"]["value"]
    data = {
        "sess_id": sess_id,
        "ord_id": order_id,
        "subaction": "kc2_customer_contract_details_extend_contract_term",
        "token": token,
    }
    session.post(url, headers=headers, data=data)
    time.sleep(5)
    return True

# 检查续期状态
def check(sess_id: str, session: requests.session):
    # 检查续期状态# 
    print("Checking.......")
    d = get_servers(sess_id, session)
    flag = True
    for key, val in d.items():
        if val:
            flag = False
            log("[AutoEUServerless] ServerID: %s 续期失败!" % key)

    if flag:
        log("[AutoEUServerless] 所有工作完成！尽情享受~")

# 发送 Telegram 通知
def telegram():
    message = (
        "<b>AutoEUServerless 日志</b>\n\n" + desp
    )

    # 请不要删除本段版权声明, 开发不易, 感谢! 感谢!
    # 请勿二次售卖,出售,开源不易,万分感谢!
    data = {
        "chat_id": TG_USER_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true"
    }
    response = requests.post(
        TG_API_HOST + "/bot" + TG_BOT_TOKEN + "/sendMessage", data=data
    )
    if response.status_code != 200:
        print("Telegram Bot 推送失败")
    else:
        print("Telegram Bot 推送成功")

# 发送 Gotify 通知
def gotify():
    message = (
        "**AutoEUServerless 日志**\n\n" + desp
    )

    url = f"{GOTIFY_URL}/message?token={GOTIFY_TOKEN}"
    payload = {
        "message": message,
        "priority": 5,
        "extras": {
            "client::display": {
                "contentType": "text/markdown"
            }
        }
    }
    response = requests.post(url, json=payload)
    if response.status_code != 200:
        print("Gotify 推送失败")
    else:
        print("Gotify 推送成功")



def expand_account_config(raw_value: str, account_count: int, name: str, required: bool = True) -> list:
    """展开支持单值共享或按账户空格分隔的配置。"""
    if not raw_value:
        if required:
            log(f"[AutoEUServerless] 缺少配置: {name}")
            exit(1)
        return [None] * account_count
    values = raw_value.strip().split()
    if len(values) == 1:
        return values * account_count
    if len(values) == account_count:
        return values
    log(f"[AutoEUServerless] {name} 的数量应为 1 或与账户数量一致，当前为 {len(values)}，账户数量为 {account_count}!")
    exit(1)


def main_handler(event, context):
    # 主函数，处理每个账户的续期#
    if not USERNAME or not PASSWORD:
        log("[AutoEUServerless] 你没有添加任何账户")
        exit(1)
    user_list = USERNAME.strip().split()
    passwd_list = PASSWORD.strip().split()
    imap_host_list = []
    imap_username_list = []
    imap_password_list = []
    imap_mailbox_list = []
    if len(user_list) != len(passwd_list):
        log("[AutoEUServerless] 用户名和密码数量不匹配!")
        exit(1)
    if not IMAP_HOST or not IMAP_USERNAME or not IMAP_PASSWORD:
        log("[AutoEUServerless] 需要设置 IMAP_HOST、IMAP_USERNAME、IMAP_PASSWORD!")
        exit(1)
    imap_host_list = expand_account_config(IMAP_HOST, len(user_list), 'IMAP_HOST')
    imap_username_list = expand_account_config(IMAP_USERNAME, len(user_list), 'IMAP_USERNAME')
    imap_password_list = expand_account_config(IMAP_PASSWORD, len(user_list), 'IMAP_PASSWORD')
    imap_mailbox_list = expand_account_config(IMAP_MAILBOX, len(user_list), 'IMAP_MAILBOX')
    for i in range(len(user_list)):
        print("*" * 30)
        log("[AutoEUServerless] 正在续费第 %d 个账号" % (i + 1))
        sessid, s = login(user_list[i], passwd_list[i])
        if sessid == "-1":
            log("[AutoEUServerless] 第 %d 个账号登陆失败，请检查登录信息" % (i + 1))
            continue
        SERVERS = get_servers(sessid, s)
        log("[AutoEUServerless] 检测到第 {} 个账号有 {} 台 VPS，正在尝试续期".format(i + 1, len(SERVERS)))
        for k, v in SERVERS.items():
            if v:
                imap_host = imap_host_list[i]
                imap_username = imap_username_list[i]
                imap_password = imap_password_list[i]
                imap_mailbox = imap_mailbox_list[i]
                if not renew(
                    sessid,
                    s,
                    passwd_list[i],
                    k,
                    imap_host=imap_host,
                    imap_username=imap_username,
                    imap_password=imap_password,
                    imap_mailbox=imap_mailbox,
                ):
                    log("[AutoEUServerless] ServerID: %s 续订错误!" % k)
                else:
                    log("[AutoEUServerless] ServerID: %s 已成功续订!" % k)
            else:
                log("[AutoEUServerless] ServerID: %s 无需更新" % k)
        time.sleep(15)
        check(sessid, s)
        time.sleep(5)

    # 发送推送通知
    if PUSH_TYPE == 'gotify':
        if GOTIFY_URL and GOTIFY_TOKEN:
            gotify()
        else:
            print("Gotify 推送配置不完整，跳过推送")
    else:  # 默认使用 telegram
        if TG_BOT_TOKEN and TG_USER_ID and TG_API_HOST:
            telegram()
        else:
            print("Telegram 推送配置不完整，跳过推送")

    print("*" * 30)

if __name__ == "__main__":
     main_handler(None, None)
